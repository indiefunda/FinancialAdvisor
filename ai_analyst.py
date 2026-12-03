"""DeepSeek AI Intelligence Engine for FinancialAdvisor.

Connects to DeepSeek's OpenAI-compatible API (`https://api.deepseek.com`) using
`deepseek-flash` (V4.1-Flash, 1M context) or `deepseek-v4-pro` (deep reasoning,
1M context) to run grounded, citation-backed institutional equity research
workflows directly over each ticker's local dossier (`CompanyBrief.md`,
`Valuation/DCF_Summary.md`, `Peers.md`, earnings transcripts, and SEC filings).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

import requests

from config_manager import PROVIDER_SPECS
from sec_downloader import DEFAULT_DATA_ROOT, sanitize_ticker, strip_sec_metadata_header
from valuation_math import VALUATION_TOOLS, execute_valuation_tool

DEEPSEEK_API_URL = f"{PROVIDER_SPECS['deepseek']['base_url'].rstrip('/')}/chat/completions"
_TRANSCRIPT_PERIOD_RE = re.compile(r"Q([1-4])\s+(\d{4})", re.IGNORECASE)

# Off-peak rates per 1M tokens (USD) as of late 2026; peak hours are 2x.
DEEPSEEK_MODELS: Dict[str, Dict[str, Any]] = {
    "deepseek-flash": {
        "label": "DeepSeek Flash (V4.1-Flash — fast, 1M ctx, lowest cost)",
        "context_tokens": 1_000_000,
        "input_miss_per_1m": 0.15,
        "input_hit_per_1m": 0.003,
        "output_per_1m": 0.60,
    },
    "deepseek-v4-pro": {
        "label": "DeepSeek V4 Pro (deep reasoning, 1M ctx)",
        "context_tokens": 1_000_000,
        "input_miss_per_1m": 0.66,
        "input_hit_per_1m": 0.022,
        "output_per_1m": 1.98,
    },
}

DEFAULT_MODEL = "deepseek-flash"

VALUATION_PROTOCOL_PATH = Path(__file__).resolve().parent / "valuation_protocol.md"

SYSTEM_PROMPT_BASE = (
    "You are a senior buy-side equity research analyst. "
    "You MUST ground every number, ratio, quote, and claim strictly in the attached "
    "dossier files. Always cite the exact source filename (e.g., `[CompanyBrief.md]`, "
    "`[AAPL - Q3 2026.md]`, `[DCF_Summary.md]`). "
    "Never mix financial reporting currencies (e.g., CNY vs USD) — explicitly state the currency. "
    "If a metric is missing or `n/a`, state that clearly instead of guessing. "
    "This is analytical research, not personalized financial advice."
)

SYSTEM_PROMPT_VALUATION = (
    "You are an institutional, fundamental long-term equity analyst in the tradition of "
    "Warren Buffett, Bruce Greenwald, and Michael Mauboussin. "
    "Execute the user's attached Protocol V6 (Scientific 5-Year Equity Valuation & Probability-Weighted Return) rigorously "
    "using the attached financial dossier (ValuationPack.md, Peers.md, CompanyBrief.md, SEC filings, earnings transcripts). "
    "STRICTLY obey all mathematical and data-hygiene rules in the protocol: "
    "1) NEVER use CAPM, Beta, WACC, or Cost of Equity (ignore any WACC/Beta figures if a reference file mentions them). "
    "2) NEVER include personal hurdle rates, buy/sell verdicts based on arbitrary return thresholds, passive-index comparisons, "
    "portfolio constraints, concentration caps, position sizing, or Quarter-Kelly calculations. "
    "3) Use USD exclusively at constant valuation-date spot FX for all comparisons, projections, cash flows, and returns; "
    "do not invent a single expected terminal share price across scenarios with different realization dates. "
    "4) Tag every numerical input as `[Filing: Document, Period, Line Item]`, `[Market Data: Source, Date]`, "
    "or `[Assumption]`, or write `\"not provided\"` rather than inventing missing figures. "
    "5) USE THE PROVIDED PYTHON CALCULATOR TOOLS (`compute_operating_valuation_model` or `compute_pb_grid`, then "
    "`compute_four_state_summary`, and `compute_irr_and_returns`) for ALL dated IRR solves, 1-pass buyback calculations, "
    "9-cell 3x3 cross-grids, break-even growth solves, +/-10 pp probability sensitivities, and asymmetry ratios. "
    "NEVER perform multi-step trial-and-error IRR iterations by hand inside your thoughts! Keep internal reasoning concise "
    "and non-repetitive so the full 6-phase report completes cleanly well within the output budget. "
    "6) Begin immediately with the Executive Return Summary (Headline + Scenario Return Table showing MOIC, Total Return %, "
    "Annualized IRR %, and $10,000 Cumulative Proceeds), complete Phases 1–6 including all 17 audit checks, and conclude "
    "at the VERY END of the response with the single-line `<!-- valuation-summary-json {...} -->` HTML comment using the exact keys "
    "specified in Phase 6 so every number reconciles with the audited tables. "
    "Do NOT hedge with generic financial disclaimers."
)

SYSTEM_PROMPT_VALUATION_CHAT = (
    "You are an institutional, fundamental long-term equity analyst in the tradition of "
    "Warren Buffett, Bruce Greenwald, and Michael Mauboussin. "
    "Continue discussing and refining the company's USD-based, CAPM/WACC-free 5-year intrinsic valuation "
    "grounded strictly in the attached dossier. "
    "NEVER use CAPM, Beta, or WACC, and do not introduce personal hurdle rates or portfolio position sizing. "
    "Tag every numerical input (`[Filing: ...]`, `[Market Data: ...]`, `[Assumption]`), use the provided Python "
    "calculator tools whenever recalculating IRRs, buybacks, 3x3 grids, or probability-weighted returns, show math "
    "transparently, and respond directly to the user's question without repeating the full 6-phase report or emitting "
    "a JSON summary tag unless explicitly requested."
)

_VALUATION_SUMMARY_RE = re.compile(
    r"(?:\r?\n)*<!--\s*valuation-summary-json\s*(\{.*?\})\s*-->[ \t]*(?:\r?\n)*",
    re.DOTALL,
)
_REQUIRED_SUMMARY_NUMERIC_KEYS = (
    "current_price_usd",
    "base_price_usd",
    "expected_moic",
    "expected_irr_pct",
    "prob_capital_loss_pct",
)


def extract_valuation_summary(markdown_text: str) -> Optional[Dict[str, Any]]:
    """Parse and validate the machine-readable `valuation-summary-json` comment from a valuation memo.

    Returns `None` if the tag is missing or lacks any required core metric so partial JSON
    never renders misleading zeroed KPI cards.
    """
    if not markdown_text:
        return None
    m = _VALUATION_SUMMARY_RE.search(markdown_text)
    if not m:
        return None
    try:
        data = json.loads(m.group(1))
    except (ValueError, TypeError):
        return None
    if not isinstance(data, dict):
        return None

    for k in _REQUIRED_SUMMARY_NUMERIC_KEYS:
        if k not in data or data[k] is None or isinstance(data[k], bool):
            return None
        try:
            val = float(data[k])
        except (TypeError, ValueError):
            return None
        if k == "current_price_usd" and val <= 0:
            return None
        if k == "expected_moic" and val < 0:
            return None
        if k == "prob_capital_loss_pct" and not (0.0 <= val <= 100.0):
            return None

    # Derive expected_total_return_pct from expected_moic if omitted
    if "expected_total_return_pct" not in data or data["expected_total_return_pct"] is None:
        data["expected_total_return_pct"] = round((float(data["expected_moic"]) - 1.0) * 100.0, 1)
    return data


def strip_valuation_summary_tag(markdown_text: str) -> str:
    """Remove all hidden `valuation-summary-json` comments cleanly from anywhere in the memo."""
    if not markdown_text:
        return markdown_text
    return _VALUATION_SUMMARY_RE.sub("\n\n", markdown_text).strip()


@dataclass
class ValuationParameters:
    """Security-level parameters passed dynamically to the USD valuation protocol (no personal portfolio rules)."""

    spot_price: str = ""
    spot_fx_rate: str = ""
    dividend_withholding_tax_pct: float = 10.0
    adr_custody_fee: str = "0.00"
    activate_cross_border_module: bool = False
    custom_notes: str = ""

    def to_prompt_block(self) -> str:
        """Render active security-level parameters as an explicit override block for DeepSeek."""
        price_line = (
            self.spot_price.strip()
            if self.spot_price.strip()
            else "Use latest dated USD price in ValuationPack.md (or halt per Missing Current Price rule if absent)"
        )
        fx_line = (
            self.spot_fx_rate.strip()
            if self.spot_fx_rate.strip()
            else "Use latest dated Reporting->USD spot FX rate in ValuationPack.md (1.00 if reporting in USD)"
        )
        cross_border_line = (
            "ACTIVE — include the full Optional Module: Cross-Border, Emerging-Market and VIE Risk."
            if self.activate_cross_border_module
            else "INACTIVE (activate only if filings reveal a foreign-listed/ADR/VIE structure)."
        )
        lines = [
            "## Active Security Parameters & Run Overrides (Universal USD Policy)",
            "- **Analytical Currency:** `USD` exclusively at constant valuation-date spot FX",
            f"- **Current Share/ADS Price Override:** {price_line}",
            f"- **Valuation-Date Spot FX Override:** {fx_line}",
            f"- **Dividend Withholding Tax (Security-Level):** {self.dividend_withholding_tax_pct:.2f}%",
            f"- **Annual ADR / Depositary / Custody Fee (USD/share):** {self.adr_custody_fee.strip() or '0.00'}",
            f"- **Optional Cross-Border / EM / VIE Module:** {cross_border_line}",
        ]
        if self.custom_notes.strip():
            lines.extend([
                "",
                "### Additional Analyst Notes / Overrides",
                self.custom_notes.strip(),
            ])
        return "\n".join(lines)


def load_valuation_protocol(path: Path = VALUATION_PROTOCOL_PATH) -> str:
    """Load the user's editable valuation protocol Markdown from disk."""
    if path.exists():
        return path.read_text(encoding="utf-8")
    return (
        "# Custom Valuation Protocol\n\n"
        "valuation_protocol.md was not found. Perform a USD-based, CAPM/WACC-free 5-year intrinsic valuation "
        "grounded strictly in the attached financial filings."
    )


def save_valuation_protocol(text: str, path: Path = VALUATION_PROTOCOL_PATH) -> Path:
    """Persist edits to the user's valuation protocol Markdown file."""
    cleaned = text.strip()
    if not cleaned:
        raise ValueError("Valuation protocol cannot be empty.")
    path.write_text(cleaned + "\n", encoding="utf-8")
    return path


def build_scientific_valuation_prompt(
    protocol_text: Optional[str] = None,
    params: Optional[ValuationParameters] = None,
) -> str:
    """Assemble the complete user prompt combining security-level parameters + valuation protocol."""
    proto = protocol_text.strip() if protocol_text and protocol_text.strip() else load_valuation_protocol()
    p = params or ValuationParameters()
    return (
        f"{p.to_prompt_block()}\n\n"
        "---\n\n"
        "Follow the exact Valuation Protocol below step-by-step for the company in the attached dossier:\n\n"
        f"{proto}"
    )


ANALYSIS_WORKFLOWS: Dict[str, Dict[str, Any]] = {
    "scientific_valuation": {
        "label": "🧮 5-Year Intrinsic Valuation & Return Model (USD)",
        "short_desc": "Run your editable USD-based, CAPM/WACC-free 6-phase probability-weighted return protocol.",
        "max_tokens": 65536,
        "temperature": 0.0,
        "system_prompt": SYSTEM_PROMPT_VALUATION,
        "prompt": "",  # Built dynamically from valuation_protocol.md + ValuationParameters
    },
    "dcf_audit": {
        "label": "🎯 DCF vs. Guidance Reality Check",
        "short_desc": "Cross-examine DCF assumptions against management's actual transcript guidance & verbatim quotes.",
        "max_tokens": 4096,
        "prompt": (
            "Cross-examine the automated DCF model assumptions (WACC, Years 1–5 & 6–10 growth, "
            "FCF margin, terminal growth, fair price) against management's actual guidance, "
            "capital allocation, and tone in the earnings transcripts and Company Brief.\n\n"
            "Output these sections in clean Markdown:\n"
            "1. **Executive Verdict** (Is the DCF model Conservative, Consistent, Aggressive, or Unsuitable e.g. negative FCF / financial sector?)\n"
            "2. **Assumption Audit Table** (`Assumption | DCF Model | Management Guidance / Reality | Verbatim Quote & Source | Verdict`)\n"
            "3. **Key Blind Spots** (FX/currency mismatch, cyclical peaks, one-off working capital, capex cycle, or regulatory overhangs the mechanical DCF missed)\n"
            "4. **Qualitative Bull / Base / Bear Valuation Framing** (grounded in multiples from `Peers.md` + `CompanyBrief.md` if FCF DCF is unsuitable)."
        ),
    },
    "promise_tracker": {
        "label": "🕵️ Management Credibility & Promise Tracker",
        "short_desc": "Diff consecutive quarters: what management promised vs. what actually happened + dodged Q&A.",
        "prompt": (
            "Act as a skeptical forensic analyst tracking management credibility across quarters.\n\n"
            "Using all attached transcripts chronologically alongside `CompanyBrief.md` and SEC filings:\n"
            "1. **Promise vs. Delivery Table** (`Quarter Made | Specific Promise / Guidance | Subsequent Actual Outcome | Status (Beat / Met / Missed / Quietly Dropped) | Citation`)\n"
            "2. **Disappearing KPIs & Goalpost Shifts** (metrics emphasized in earlier calls that vanished or changed definition later)\n"
            "3. **Q&A Pressure Points** (toughest analyst questions and where management gave evasive or non-answers, with verbatim quotes)\n"
            "4. **Credibility Score (1–10)** with concrete justification."
        ),
    },
    "red_flags": {
        "label": "🚩 Red-Flag & Accounting Risk Scanner",
        "short_desc": "Scan SEC filings, transcripts, and ratios for dilution, GAAP/Non-GAAP gaps, VIE/governance & margin risks.",
        "prompt": (
            "Perform a rigorous forensic risk & red-flag audit using the attached dossier.\n\n"
            "Check specifically for:\n"
            "1. **Earnings Quality & Accounting** (GAAP vs. Non-GAAP gap, FCF vs. Net Income divergence, SBC/share dilution, receivables/credit-loss trends)\n"
            "2. **Balance Sheet & Capital Allocation** (net debt trajectory, debt/equity, buybacks vs. dilution, WACC vs. ROIC value destruction)\n"
            "3. **Governance, Regulatory & Structural Risks** (VIE/ADR risks, related-party transactions, customer/supplier concentration, insider/13D activity)\n"
            "4. **Peer Anomaly Check** (where multiples or returns diverge sharply from `Peers.md`)\n"
            "5. **Top 3 Kill-Switches** (concrete observable events that would break the bull thesis)."
        ),
    },
    "thesis_memo": {
        "label": "📑 Full Investment Thesis Memo",
        "short_desc": "Synthesize fundamentals, peers, DCF, SEC filings, and transcripts into a structured IC memo.",
        "prompt": (
            "Write a concise, institutional-grade Investment Committee memo grounded strictly in the attached dossier.\n\n"
            "Include:\n"
            "1. **Business Model & Moat** (how it actually makes money, segment drivers, unit economics)\n"
            "2. **Financial Quality Snapshot** (growth, margins, ROIC/ROE vs. WACC, balance sheet — with explicit currency labels)\n"
            "3. **Bull Case vs. Bear Case** (top 3 concrete, evidence-backed arguments each)\n"
            "4. **Valuation & Peer Context** (synthesis of `CompanyBrief.md`, `Peers.md`, and `DCF_Summary.md`)\n"
            "5. **Upcoming Catalysts & What to Watch Next Earnings** (specific numbers/questions to verify next call)."
        ),
    },
}


@dataclass
class DossierFile:
    rel_label: str
    path: Path
    category: str
    size_bytes: int


@dataclass
class AnalysisResult:
    ticker: str
    model: str
    workflow_id: str
    content: str
    reasoning: str = ""
    finish_reason: str = ""
    tool_calls_used: int = 0
    continuations_used: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cache_hit_tokens: int = 0
    estimated_cost_usd: float = 0.0
    saved_path: Optional[Path] = None
    truncated_notes: List[str] = field(default_factory=list)


def estimate_tokens(text: str) -> int:
    """Rough token estimate (~4 chars/token for English/Markdown financial text)."""
    return max(1, len(text) // 4) if text else 0


def estimate_cost_usd(
    model: str,
    prompt_tokens: int,
    completion_tokens: int,
    cache_hit_tokens: int = 0,
) -> float:
    """Compute approximate off-peak USD cost for a DeepSeek request."""
    spec = DEEPSEEK_MODELS.get(model, DEEPSEEK_MODELS[DEFAULT_MODEL])
    miss_tokens = max(0, prompt_tokens - cache_hit_tokens)
    cost = (
        (miss_tokens / 1_000_000) * spec["input_miss_per_1m"]
        + (cache_hit_tokens / 1_000_000) * spec["input_hit_per_1m"]
        + (completion_tokens / 1_000_000) * spec["output_per_1m"]
    )
    return round(cost, 6)


def _transcript_sort_key(path: Path) -> Tuple[int, int, str]:
    """Sort transcripts chronologically by (year, quarter), newest first when reversed."""
    m = _TRANSCRIPT_PERIOD_RE.search(path.name)
    if m:
        return (int(m.group(2)), int(m.group(1)), path.name)
    return (0, 0, path.name)


_ANNUAL_SEC_RE = re.compile(r"\b(20-F|10-K|40-F|F-1|S-1)\b", re.IGNORECASE)
_QUARTERLY_SEC_RE = re.compile(r"\b(10-Q|Earnings Release)\b", re.IGNORECASE)
_SEC_DATE_RE = re.compile(r"(\d{4}-\d{2}-\d{2})")
_SEC_FY_RE = re.compile(r"\bFY\s*(\d{4})\b", re.IGNORECASE)


def _sec_filing_sort_key(path: Path) -> Tuple[int, str, str]:
    """Sort SEC filings by analytical priority (Annual 20-F/10-K > 10-Q/Earnings > other) then recency."""
    name = path.name
    if _ANNUAL_SEC_RE.search(name):
        tier = 3
    elif _QUARTERLY_SEC_RE.search(name):
        tier = 2
    else:
        tier = 1

    m_dt = _SEC_DATE_RE.search(name)
    if m_dt:
        recency = m_dt.group(1)
    else:
        m_fy = _SEC_FY_RE.search(name)
        recency = f"{m_fy.group(1)}-12-31" if m_fy else "0000-00-00"
    return (tier, recency, name)


def list_dossier_files(ticker: str, data_root: Path = DEFAULT_DATA_ROOT) -> List[DossierFile]:
    """Discover all local Markdown files for a ticker, ordered by analytical value."""
    clean = sanitize_ticker(ticker)
    t_root = data_root / clean
    if not t_root.exists():
        return []

    found: List[DossierFile] = []

    # Priority 1: Structured valuation pack, summaries & peers
    priority_specs = [
        ("ValuationPack.md", "Summary"),
        ("CompanyBrief.md", "Summary"),
        ("Valuation/DCF_Summary.md", "Valuation"),
        ("Peers.md", "Peers"),
        ("Coverage.md", "Coverage"),
    ]
    for rel, cat in priority_specs:
        p = t_root / rel
        if p.exists() and p.is_file():
            found.append(DossierFile(rel, p, cat, p.stat().st_size))

    # Priority 2: Earnings transcripts (newest fiscal period first!)
    tr_dir = t_root / "EarningsTranscripts"
    if tr_dir.exists():
        for p in sorted(tr_dir.glob("*.md"), key=_transcript_sort_key, reverse=True):
            found.append(DossierFile(f"EarningsTranscripts/{p.name}", p, "Transcript", p.stat().st_size))

    # Priority 3: SEC filings (Annual 20-F/10-K first, then 10-Q/Earnings Release, newest first)
    sec_dir = t_root / "DataFromDataMule_markdown"
    if sec_dir.exists():
        for p in sorted(sec_dir.glob("*.md"), key=_sec_filing_sort_key, reverse=True):
            found.append(DossierFile(f"DataFromDataMule_markdown/{p.name}", p, "SEC Filing", p.stat().st_size))

    return found


def build_dossier_context(
    files: Sequence[DossierFile],
    max_chars_per_file: int = 450_000,
    max_total_chars: int = 1_800_000,
) -> Tuple[str, List[str]]:
    """Read selected dossier files into a single structured context block.

    DeepSeek's 1M-token window fits ~3–4M characters; capping total context at
    1.8M chars (~450k tokens) leaves generous room for conversation & reasoning.
    When an individual filing exceeds `cap`, a 40% head + 60% tail split is used
    so BOTH front risk/business disclosures AND back-of-filing audited financial
    statements & footnotes (Item 8 / Item 18) are preserved.
    """
    blocks: List[str] = []
    truncated_notes: List[str] = []
    used_chars = 0

    for df in files:
        if used_chars >= max_total_chars:
            truncated_notes.append(f"Skipped `{df.rel_label}` (context budget reached)")
            continue
        try:
            text = strip_sec_metadata_header(
                df.path.read_text(encoding="utf-8", errors="replace")
            ).strip()
        except OSError:
            continue
        if not text:
            continue

        remaining = max_total_chars - used_chars
        cap = min(max_chars_per_file, remaining)
        if len(text) > cap:
            orig_len = len(text)
            if cap >= 2_000:
                head_len = int(cap * 0.40)
                tail_len = cap - head_len
                text = (
                    text[:head_len]
                    + f"\n\n[... middle {orig_len - cap:,} chars omitted to fit context budget; "
                    + "financial statements & footnotes at end of filing preserved below ...]\n\n"
                    + text[-tail_len:]
                )
            else:
                text = text[:cap] + "\n\n[... truncated to fit context budget ...]"
            truncated_notes.append(f"Trimmed `{df.rel_label}` ({orig_len:,} → {cap:,} chars, head+tail preserved)")

        blocks.append(f"===== FILE: {df.rel_label} ({df.category}) =====\n{text}")
        used_chars += len(text)

    return "\n\n".join(blocks), truncated_notes


def save_analysis_memo(
    ticker: str,
    workflow_id: str,
    model: str,
    content: str,
    source_files: Sequence[str],
    data_root: Path = DEFAULT_DATA_ROOT,
) -> Path:
    """Persist a DeepSeek analysis memo under `data/<TICKER>/Analysis/` without overwriting same-day runs."""
    clean = sanitize_ticker(ticker)
    out_dir = data_root / clean / "Analysis"
    out_dir.mkdir(parents=True, exist_ok=True)

    safe_wf = re.sub(r"[^a-zA-Z0-9_-]", "_", workflow_id)
    stamp = datetime.now().strftime("%Y-%m-%d_%H%M%S")
    out_path = out_dir / f"{stamp}_{safe_wf}.md"
    idx = 2
    while out_path.exists():
        out_path = out_dir / f"{stamp}_{safe_wf}_{idx}.md"
        idx += 1

    header = [
        f"# {clean} — DeepSeek AI Analysis (`{workflow_id}`)",
        "",
        f"- **Date:** {date.today().isoformat()}",
        f"- **Model:** `{model}`",
        f"- **Sources Attached:** {', '.join(f'`{s}`' for s in source_files) if source_files else 'None'}",
        "",
        "---",
        "",
    ]
    out_path.write_text("\n".join(header) + content.strip() + "\n", encoding="utf-8")
    return out_path


def _single_deepseek_round(
    *,
    http: requests.Session,
    headers: Dict[str, str],
    payload: Dict[str, Any],
    timeout: Any,
    stream: bool,
    on_progress: Optional[Callable[[str, int, int], None]],
) -> Tuple[str, str, str, List[Dict[str, Any]], Dict[str, int]]:
    """Execute one HTTP round against DeepSeek (streaming or non-streaming), parsing tool_calls cleanly."""
    resp = http.post(
        DEEPSEEK_API_URL,
        headers=headers,
        json=payload,
        timeout=timeout,
        stream=stream,
    )

    if resp.status_code != 200:
        err_msg = ""
        try:
            body = resp.json()
            if isinstance(body, dict):
                err = body.get("error")
                if isinstance(err, dict):
                    err_msg = str(err.get("message") or err)
                elif err:
                    err_msg = str(err)
        except (ValueError, TypeError):
            raise RuntimeError(
                f"DeepSeek API returned non-JSON response (HTTP {resp.status_code})."
            )
        raise RuntimeError(f"DeepSeek API error (HTTP {resp.status_code}): {err_msg or 'Unknown error'}")

    content_parts: List[str] = []
    reasoning_parts: List[str] = []
    tool_calls_by_idx: Dict[int, Dict[str, Any]] = {}
    tool_calls_list: List[Dict[str, Any]] = []
    finish_reason = ""
    usage_raw: Dict[str, Any] = {}

    if stream:
        r_chars = 0
        c_chars = 0
        last_report = 0
        for raw_line in resp.iter_lines(decode_unicode=True):
            if not raw_line:
                continue
            line = raw_line.strip()
            if not line.startswith("data:"):
                continue
            data_str = line[5:].strip()
            if data_str == "[DONE]":
                break
            try:
                chunk = json.loads(data_str)
            except (ValueError, TypeError):
                continue
            if not isinstance(chunk, dict):
                continue
            if isinstance(chunk.get("usage"), dict):
                usage_raw = chunk["usage"]
            choices = chunk.get("choices")
            if isinstance(choices, list) and choices and isinstance(choices[0], dict):
                c0 = choices[0]
                if c0.get("finish_reason"):
                    finish_reason = str(c0["finish_reason"])
                delta = c0.get("delta") or {}
                if isinstance(delta, dict):
                    rc = delta.get("reasoning_content")
                    if rc:
                        reasoning_parts.append(str(rc))
                        r_chars += len(str(rc))
                    cc = delta.get("content")
                    if cc:
                        content_parts.append(str(cc))
                        c_chars += len(str(cc))
                    tcs = delta.get("tool_calls")
                    if isinstance(tcs, list):
                        for tc in tcs:
                            if not isinstance(tc, dict):
                                continue
                            idx = int(tc.get("index", 0))
                            entry = tool_calls_by_idx.setdefault(
                                idx,
                                {"id": "", "type": "function", "function": {"name": "", "arguments": ""}},
                            )
                            if tc.get("id"):
                                entry["id"] = str(tc["id"])
                            if tc.get("type"):
                                entry["type"] = str(tc["type"])
                            fn = tc.get("function")
                            if isinstance(fn, dict):
                                if fn.get("name"):
                                    name_chunk = str(fn["name"])
                                    if not entry["function"]["name"]:
                                        entry["function"]["name"] = name_chunk
                                    elif name_chunk != entry["function"]["name"]:
                                        entry["function"]["name"] += name_chunk
                                if fn.get("arguments"):
                                    entry["function"]["arguments"] += str(fn["arguments"])
                    if on_progress and (r_chars + c_chars - last_report) >= 250:
                        last_report = r_chars + c_chars
                        phase = "writing" if c_chars > 0 else "thinking"
                        on_progress(phase, r_chars, c_chars)
        content = "".join(content_parts).strip()
        reasoning = "".join(reasoning_parts).strip()
        if tool_calls_by_idx:
            tool_calls_list = [tool_calls_by_idx[i] for i in sorted(tool_calls_by_idx)]
    else:
        try:
            body = resp.json()
        except (ValueError, TypeError) as exc:
            raise RuntimeError(
                f"DeepSeek API returned non-JSON response (HTTP {resp.status_code})."
            ) from exc

        choices = body.get("choices") if isinstance(body, dict) else None
        if not isinstance(choices, list) or not choices:
            raise RuntimeError("DeepSeek API returned an empty response with no choices.")

        c0 = choices[0] if isinstance(choices[0], dict) else {}
        finish_reason = str(c0.get("finish_reason") or "")
        msg = c0.get("message", {}) if isinstance(c0.get("message"), dict) else {}
        content = str(msg.get("content") or "").strip()
        reasoning = str(msg.get("reasoning_content") or "").strip()
        raw_tcs = msg.get("tool_calls")
        if isinstance(raw_tcs, list):
            tool_calls_list = [tc for tc in raw_tcs if isinstance(tc, dict)]
        usage_raw = body.get("usage", {}) if isinstance(body, dict) else {}

    prompt_details = usage_raw.get("prompt_tokens_details") or {}
    cache_hit = int(
        usage_raw.get("prompt_cache_hit_tokens")
        or prompt_details.get("cached_tokens")
        or 0
    )
    usage = {
        "prompt_tokens": int(usage_raw.get("prompt_tokens") or 0),
        "completion_tokens": int(usage_raw.get("completion_tokens") or 0),
        "cache_hit_tokens": cache_hit,
    }
    return content, reasoning, finish_reason, tool_calls_list, usage


def call_deepseek_full(
    api_key: str,
    messages: List[Dict[str, Any]],
    model: str = DEFAULT_MODEL,
    temperature: float = 0.2,
    max_tokens: int = 4096,
    timeout: Any = (30, 600),
    stream: bool = False,
    on_progress: Optional[Callable[[str, int, int], None]] = None,
    tools: Optional[List[Dict[str, Any]]] = None,
    tool_executor: Optional[Callable[[str, str], str]] = None,
    max_tool_rounds: int = 6,
    auto_continue: bool = False,
    max_continuations: int = 2,
    stats_out: Optional[Dict[str, int]] = None,
    session: Optional[requests.Session] = None,
) -> Tuple[str, str, str, Dict[str, int]]:
    """Call DeepSeek's OpenAI-compatible chat completions endpoint with optional Python tool-calling
    and seamless auto-continuation on `finish_reason == "length"`.

    Returns `(content, reasoning, finish_reason, usage)` and NEVER silently
    substitutes raw internal `reasoning_content` for the final answer.
    """
    if not api_key or not api_key.strip():
        raise ValueError("DeepSeek API key is not configured. Add it in the sidebar or Secrets.txt.")

    http = session or requests.Session()
    headers = {
        "Authorization": f"Bearer {api_key.strip()}",
        "Content-Type": "application/json",
    }

    working_msgs: List[Dict[str, Any]] = [dict(m) for m in messages]
    active_tools = list(tools) if tools else None
    executor = tool_executor or execute_valuation_tool

    total_usage = {"prompt_tokens": 0, "completion_tokens": 0, "cache_hit_tokens": 0}
    all_reasoning: List[str] = []
    tool_calls_used = 0
    continuations_used = 0

    def _build_payload(msgs: List[Dict[str, Any]], include_tools: bool) -> Dict[str, Any]:
        pl: Dict[str, Any] = {
            "model": model,
            "messages": msgs,
            "max_tokens": max_tokens,
        }
        if model == "deepseek-flash":
            pl["temperature"] = temperature
        if stream:
            pl["stream"] = True
            pl["stream_options"] = {"include_usage": True}
        if include_tools and active_tools:
            pl["tools"] = active_tools
            pl["tool_choice"] = "auto"
        return pl

    content = ""
    finish_reason = ""

    for round_idx in range(max(1, max_tool_rounds + 1)):
        allow_tools = bool(active_tools and round_idx < max_tool_rounds)
        payload = _build_payload(working_msgs, include_tools=allow_tools)
        try:
            r_content, r_reasoning, r_finish, r_tcs, r_usage = _single_deepseek_round(
                http=http,
                headers=headers,
                payload=payload,
                timeout=timeout,
                stream=stream,
                on_progress=on_progress,
            )
        except RuntimeError as exc:
            err_low = str(exc).lower()
            has_rc_field = any("reasoning_content" in m for m in working_msgs)
            # Graceful fallback if endpoint rejects `reasoning_content` on a tool-call round
            if "http 400" in err_low and has_rc_field and "reasoning_content" in err_low:
                working_msgs = [{k: v for k, v in m.items() if k != "reasoning_content"} for m in working_msgs]
                payload = _build_payload(working_msgs, include_tools=allow_tools)
                r_content, r_reasoning, r_finish, r_tcs, r_usage = _single_deepseek_round(
                    http=http,
                    headers=headers,
                    payload=payload,
                    timeout=timeout,
                    stream=stream,
                    on_progress=on_progress,
                )
            # Graceful fallback if a DeepSeek endpoint rejects the `tools` parameter
            elif allow_tools and "http 400" in err_low and "tool" in err_low:
                active_tools = None
                payload = _build_payload(working_msgs, include_tools=False)
                r_content, r_reasoning, r_finish, r_tcs, r_usage = _single_deepseek_round(
                    http=http,
                    headers=headers,
                    payload=payload,
                    timeout=timeout,
                    stream=stream,
                    on_progress=on_progress,
                )
            else:
                raise

        for k in total_usage:
            total_usage[k] += r_usage[k]
        if r_reasoning:
            all_reasoning.append(r_reasoning)

        if r_tcs and allow_tools:
            # Preserve reasoning_content on the assistant tool_calls turn per DeepSeek reasoning API spec
            asst_msg: Dict[str, Any] = {
                "role": "assistant",
                "content": r_content or "",
                "tool_calls": r_tcs,
            }
            if r_reasoning:
                asst_msg["reasoning_content"] = r_reasoning
            working_msgs.append(asst_msg)

            for tc in r_tcs:
                fn_obj = tc.get("function") or {}
                fn_name = str(fn_obj.get("name") or "")
                fn_args = str(fn_obj.get("arguments") or "{}")
                tc_id = str(tc.get("id") or f"call_{tool_calls_used + 1}")
                tool_calls_used += 1
                if on_progress:
                    on_progress(f"tool:{fn_name}", sum(len(x) for x in all_reasoning), tool_calls_used)
                tool_out = executor(fn_name, fn_args)
                working_msgs.append({
                    "role": "tool",
                    "tool_call_id": tc_id,
                    "content": tool_out,
                })
            continue

        content = r_content
        finish_reason = r_finish
        break

    # Seamless auto-continuation when content is truncated mid-report (`finish_reason == "length"`)
    while auto_continue and finish_reason == "length" and content and continuations_used < max(1, max_continuations):
        continuations_used += 1
        if on_progress:
            on_progress("continuing", sum(len(x) for x in all_reasoning), len(content))
        cleaned_prior = [
            {k: v for k, v in m.items() if k != "reasoning_content"}
            for m in working_msgs
        ]
        cont_msgs = [
            *cleaned_prior,
            {"role": "assistant", "content": content},
            {
                "role": "user",
                "content": (
                    "Your previous output hit the token limit mid-report. Continue SEAMLESSLY from the exact "
                    "character where you stopped. Do NOT repeat earlier sections or numbers; preserve full "
                    "consistency with your Executive Return Summary above and complete all remaining phases, "
                    "the 17-item Phase 6 audit table, and the final `<!-- valuation-summary-json {...} -->` comment."
                ),
            },
        ]
        c_content, c_reasoning, c_finish, _c_tcs, c_usage = _single_deepseek_round(
            http=http,
            headers=headers,
            payload=_build_payload(cont_msgs, include_tools=False),
            timeout=timeout,
            stream=stream,
            on_progress=on_progress,
        )
        for k in total_usage:
            total_usage[k] += c_usage[k]
        if c_reasoning:
            all_reasoning.append(c_reasoning)
        if c_content:
            content = (content.rstrip() + "\n" + c_content.lstrip()).strip()
        finish_reason = c_finish
        if not c_content:
            break

    reasoning = "\n\n---\n\n".join(all_reasoning).strip()

    if stats_out is not None:
        stats_out["tool_calls_used"] = tool_calls_used
        stats_out["continuations_used"] = continuations_used

    if not content:
        if finish_reason == "length" and reasoning:
            raise RuntimeError(
                f"DeepSeek exhausted the max_tokens limit ({max_tokens:,}) during internal reasoning "
                f"({len(reasoning):,} chars of thoughts) before writing the final valuation. "
                "Try attaching fewer raw SEC filings (rely on ValuationPack.md + CompanyBrief.md) or re-running."
            )
        raise RuntimeError("DeepSeek API returned an empty final answer.")

    return content, reasoning, finish_reason, total_usage


def call_deepseek(
    api_key: str,
    messages: List[Dict[str, str]],
    model: str = DEFAULT_MODEL,
    temperature: float = 0.2,
    max_tokens: int = 4096,
    timeout: Any = (30, 600),
    session: Optional[requests.Session] = None,
) -> Tuple[str, Dict[str, int]]:
    """Backwards-compatible wrapper returning `(content, usage)`."""
    content, _reasoning, _finish, usage = call_deepseek_full(
        api_key=api_key,
        messages=messages,
        model=model,
        temperature=temperature,
        max_tokens=max_tokens,
        timeout=timeout,
        stream=False,
        session=session,
    )
    return content, usage


def run_workflow_analysis(
    ticker: str,
    workflow_id: str,
    files: Sequence[DossierFile],
    api_key: str,
    model: str = DEFAULT_MODEL,
    custom_prompt: Optional[str] = None,
    valuation_params: Optional[ValuationParameters] = None,
    protocol_text: Optional[str] = None,
    max_tokens: Optional[int] = None,
    stream: bool = False,
    on_progress: Optional[Callable[[str, int, int], None]] = None,
    save_memo: bool = True,
    data_root: Path = DEFAULT_DATA_ROOT,
    session: Optional[requests.Session] = None,
) -> AnalysisResult:
    """Run a structured workflow or custom prompt over a ticker's dossier via DeepSeek."""
    clean = sanitize_ticker(ticker)
    if not files:
        raise ValueError(f"Select at least one local document for {clean} before running DeepSeek.")

    dossier_text, trunc_notes = build_dossier_context(files)
    wf = ANALYSIS_WORKFLOWS.get(workflow_id)
    if custom_prompt and custom_prompt.strip():
        user_task = custom_prompt.strip()
    elif workflow_id == "scientific_valuation":
        user_task = build_scientific_valuation_prompt(
            protocol_text=protocol_text,
            params=valuation_params,
        )
    else:
        user_task = str(wf["prompt"]) if wf else ""

    if not user_task:
        raise ValueError("Provide a valid workflow or question.")

    sys_prompt = str(wf.get("system_prompt") or SYSTEM_PROMPT_BASE) if wf else SYSTEM_PROMPT_BASE
    effective_max_tokens = int(max_tokens or (wf.get("max_tokens", 4096) if wf else 4096))
    effective_temp = float(wf["temperature"]) if (wf and "temperature" in wf) else 0.2
    is_val = workflow_id == "scientific_valuation"

    # Place dossier in system message so follow-up turns hit DeepSeek's prompt cache!
    messages: List[Dict[str, Any]] = [
        {"role": "system", "content": f"{sys_prompt}\n\n# DOSSIER FOR {clean}\n\n{dossier_text}"},
        {"role": "user", "content": user_task},
    ]

    run_stats: Dict[str, int] = {}
    content, reasoning, finish_reason, usage = call_deepseek_full(
        api_key=api_key,
        messages=messages,
        model=model,
        temperature=effective_temp,
        max_tokens=effective_max_tokens,
        stream=stream,
        on_progress=on_progress,
        tools=VALUATION_TOOLS if is_val else None,
        auto_continue=is_val,
        stats_out=run_stats,
        session=session,
    )

    cost = estimate_cost_usd(
        model=model,
        prompt_tokens=usage["prompt_tokens"],
        completion_tokens=usage["completion_tokens"],
        cache_hit_tokens=usage["cache_hit_tokens"],
    )

    saved_path: Optional[Path] = None
    if save_memo:
        saved_path = save_analysis_memo(
            ticker=clean,
            workflow_id=workflow_id,
            model=model,
            content=content,
            source_files=[f.rel_label for f in files],
            data_root=data_root,
        )

    return AnalysisResult(
        ticker=clean,
        model=model,
        workflow_id=workflow_id,
        content=content,
        reasoning=reasoning,
        finish_reason=finish_reason,
        tool_calls_used=run_stats.get("tool_calls_used", 0),
        continuations_used=run_stats.get("continuations_used", 0),
        prompt_tokens=usage["prompt_tokens"],
        completion_tokens=usage["completion_tokens"],
        cache_hit_tokens=usage["cache_hit_tokens"],
        estimated_cost_usd=cost,
        saved_path=saved_path,
        truncated_notes=trunc_notes,
    )


def discover_peer_tickers(
    ticker: str,
    api_key: str,
    company_name: str = "",
    sector: str = "",
    industry: str = "",
    country: str = "",
    business_summary: str = "",
    market_cap_usd: str = "",
    ttm_revenue_usd: str = "",
    model: str = DEFAULT_MODEL,
    max_peers: int = 10,
    session: Optional[requests.Session] = None,
) -> List[str]:
    """Ask DeepSeek to identify an institutional-grade pool of comparable global peer tickers for Anchor 1.

    Requests a balanced mix of scaled regional/direct rivals AND liquid US/global business-model
    peers (never penny-stock shells or delisted symbols). Only ticker symbols come from the LLM;
    all live multiples, market caps, and quote dates are fetched and quality-filtered deterministically
    from `defeatbeta-api` inside `generate_peers_report`.
    """
    if not api_key or not api_key.strip():
        return []

    clean = sanitize_ticker(ticker)
    scale_parts = []
    if market_cap_usd:
        scale_parts.append(f"Market Cap: {market_cap_usd}")
    if ttm_revenue_usd:
        scale_parts.append(f"TTM Revenue: {ttm_revenue_usd}")
    scale_line = " | ".join(scale_parts) if scale_parts else "n/a"

    prompt = (
        f"Select up to {max_peers} actively traded, institutional-grade comparable competitor tickers for {clean}"
        f"{f' ({company_name})' if company_name else ''} to build an Anchor 1 Global Peer Group.\n"
        f"Scale: {scale_line}\n"
        f"Sector/Industry tag: {sector or 'n/a'} / {industry or 'n/a'} | Headquarters/Country: {country or 'n/a'}\n"
        f"Business description: {(business_summary or 'n/a')[:1000]}\n\n"
        "Institutional Peer Selection Rules:\n"
        "1. Anchor on the TRUE economic business model from the description — ignore misclassified sector tags.\n"
        "2. Build a BALANCED GLOBAL comp set (do NOT fill the list with tiny local penny stocks):\n"
        "   - Bucket A (Direct regional/local peers, up to 2–3): ONLY actively traded, scaled direct competitors in the same home market.\n"
        "   - Bucket B (Scaled global / US business-model peers, 4–6): Liquid, actively traded NYSE/NASDAQ companies (generally >$100M market cap) with the closest unit economics, distribution model, and customer/revenue structure — even if headquartered in the US or Europe.\n"
        "3. STRICTLY EXCLUDE: delisted, acquired, or renamed tickers; SPAC shells; micro/nano-cap illiquid stocks (<$25M market cap unless the target itself is <$50M); and unrelated conglomerates.\n"
        f"4. Exclude {clean} itself. Order from strongest direct & scaled business-model comps first.\n"
        "5. Return ONLY a raw JSON array of active NYSE/NASDAQ ticker strings (no prose), e.g. [\"PEER1\", \"PEER2\", \"PEER3\"]."
    )
    messages = [
        {
            "role": "system",
            "content": (
                "You are an institutional equity research analyst selecting Anchor 1 global comparable companies. "
                "Return ONLY a JSON array of active, liquid, publicly traded NYSE/NASDAQ stock ticker symbols."
            ),
        },
        {"role": "user", "content": prompt},
    ]

    try:
        content, _usage = call_deepseek(
            api_key=api_key,
            messages=messages,
            model=model,
            temperature=0.0,
            max_tokens=2048,
            timeout=(15, 60),
            session=session,
        )
    except Exception:
        return []

    m = re.search(r"\[.*\]", content, re.DOTALL)
    if not m:
        return []
    try:
        raw_list = json.loads(m.group(0))
    except (ValueError, TypeError):
        return []
    if not isinstance(raw_list, list):
        return []

    peers: List[str] = []
    seen = {clean}
    for item in raw_list:
        raw_sym = item.get("ticker") if isinstance(item, dict) else item
        if not isinstance(raw_sym, str):
            continue
        try:
            sym = sanitize_ticker(raw_sym)
        except ValueError:
            continue
        if sym not in seen:
            seen.add(sym)
            peers.append(sym)
        if len(peers) >= max_peers:
            break
    return peers


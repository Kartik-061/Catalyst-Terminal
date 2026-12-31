# Interactive Bigdata.com Deep-Research Workflow

This runbook defines the strictly **offline-separated, operator/agent-driven** qualitative research layer for candidates flagged by `Catalyst-Terminal`'s deterministic `watchlist-overlay` (`RISK` / `WATCH` items in `triage_manifest.json` / Markdown queue).

> **Hard Firewall:** `Catalyst-Terminal`'s Python core (`src/`) and `pytest` CI never import MCP SDKs or call [Bigdata.com](https://bigdata.com). Manual qualitative findings produced via this runbook **must never** be fed back into Module 5's mechanical backtest (`ablation-audit`).

## When to Run

Run only on symbols emitted in `build_bigdata_triage_manifest(...)` (`INFO`-only and clean holdings are excluded automatically to stay focused and preserve token budget).

## Step-by-Step Sequence (Per Flagged Symbol)

1. **Resolve Security Identity (`find_securities`)**
   - Pass `query: "<NSE_SYMBOL>"`, `countries: ["IN"]`, `listing_type: "PUBLIC"`, `security_types: ["COMPANY"]`.
   - Confirm `rp_entity_id`, `listing_type`, and `isin_values` match `TriageItem.current_isin` (never assume listing status from memory).
2. **Check Supplementary Call Schedule (`bigdata_events_calendar`)**
   - Use `calendar_type: "corporate_calendar"` with `rp_entity_ids: ["<rp_entity_id>"]` and an explicit `start_date`/`end_date` window.
   - **Precedence rule:** NSE `board_meetings` remains primary for pre-earnings board-approval risk dates; Quartr dates supplement earnings-call timing (verified live `2026-12-31`: `COFORGE` NSE board meeting `2027-01-22` vs Quartr call `2027-01-23 03:30 UTC`).
3. **Run One-Aspect-Per-Call Evidence Retrieval (`bigdata_search`)**
   - Prefer `Quartr Transcripts` and `Quartr Reports` for Indian equities (SEC `10-Q` queries return 0 chunks for NSE names).
   - Split distinct questions into separate smart-mode calls (e.g., cash flow & receivables vs guidance vs litigation/auditor news).
   - Preserve exact returned document URLs and timestamps for inline attribution.
4. **Apply Mapped Job Skill (`suggested_skills` from `TriageItem`)**
   - Quality/accrual/CFO/revision flags → `bigdata-earnings-quality`
   - Upcoming board meeting / catalyst flags → `bigdata-catalysts`, `bigdata-earnings-preview`
   - Pledge, insider cluster selling, SAST, auditor, rating, or regulatory flags → `bigdata-risk`

## Verified Data-Quality Caveat (`2026-12-31` Live Probe)

- **`FMP` tearsheet Indian zero-fills:** On Indian Reg 33 issuers (e.g., `COFORGE`), `bigdata_company_tearsheet` (source: FMP) emits **`0.0000`** instead of `null` for unpopulated Q1/Q3 Balance Sheet and Cash Flow rows (7 of 8 recent quarters had `Operating Cash Flow = 0.0000`), and lists fiscal period end (`2026-09-30`) as `Reporting Date`.
- **Rule:** Treat FMP `0.0000` Indian BS/CF cells as **`MISSING`**, cross-checking raw figures against `Catalyst-Terminal`'s NSE XBRL `PitStore` and `Quartr Reports` transcripts/tables inside [Bigdata.com](https://bigdata.com).
- Note FactSet-gated sections (`C-Level Leadership`, `M&A Activity`) cleanly as unavailable when absent.

## Attribution Policy

Every research note produced from [Bigdata.com](https://bigdata.com) must keep inline `[Source name - MMM DD, YYYY](url)` citations, list all documents in a `Data sources` section, and end with the `Powered by Bigdata.com` line and disclaimer.

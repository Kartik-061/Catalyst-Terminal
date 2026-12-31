# Project CODEX — Workspace Rules & Institutional Memory (`Catalyst-Terminal`)

## Who We Are & Ecosystem Context (`<workspace-root>`)
This project belongs to **Project CODEX**, a quantitative research and personal portfolio engineering ecosystem in India.
You have sibling reference repos under the parent `<workspace-root>` workspace (strictly **READ-ONLY** unless explicitly told otherwise):

- **Completed Flagship (`Prism-V2`)**: Passive multi-asset ETF allocator, SQLite FIFO tax ledger (4 Indian regimes + Sec 112A March harvesting), manual CNC LIMIT CLI, and public zero-key NSE ETF iNAV/liquidity monitor (`121` tests, `88.9%` branch cov, `mypy --strict`, `ruff`, AST `floor_guard.py`, `4/6 PASS / 2/6 FAIL` honest audit). **Reuse its engineering discipline and quality architecture—never dilute its standards.**
- **Active Live Paper Benchmark (`Forge-Terminal`)**: NSE Nifty Midcap 150 top-30 EOM momentum (`27.08%` 4y net backtest CAGR, paper-incubating since `2026-10-06`). Frozen per `research/evaluation_protocol_2026-10-18.md` (`Catalyst-Terminal` may inspect its current holdings read-only as a test watchlist, **never** modify `Forge-Terminal` files or DBs).
- **Halted Testbed (`MCX-Terminal`)**: Crude/NG ORB (`B1.1` aligned live rules `+4.50%` CAGR `t=0.37`, `₹434.75`/trade cost on `₹9L` capital; halted `2026-12-26`). Archived—do not invest build time here.

### Documented Project CODEX Failures (DO NOT RE-INVENT THESE)
1. **`Alpha-Terminal` (Retired)**: Intraday EMA/RSI lost `-₹12.07`/trade (`p=0.0016`) to brokerage/STT; `23.72%` in-sample pairs spread collapsed to **`-5.76%` OOS**. *Rule: Never trust in-sample backtests without strict out-of-sample walk-forward + real delivery/tax friction.*
2. **`Bullion-Terminal` (Retired)**: Active commodity swing (`+7.10%` CAGR) lagged passive spot (`~15–16%`) with `58.15%` whipsaws and **`20.11%` weekend gaps >= 1%** bypassing stops. *Rule: Never assume tight stops hold across earnings/overnight/weekend event gaps.*
3. **`Omni-Terminal` / `Sector-Terminal` (Negative Results)**: Binary 200-SMA/dual-momentum timing underperformed passive buy-and-hold (`14.51% vs 15.16%`; `11.68% vs 14.75% = -307 bps/yr`) and leaned on synthetic `6.50%` idle cash yields. *Rule: Never invent synthetic cash returns or bolting-on unablated timing switches.*
4. **`QMOM-Terminal` (Rejected)**: Combined quality + momentum failed OOS (`37.06% IS vs -1.11% OOS`), **softened pre-registered hurdles post-hoc (HARKing)**, used `o = c.shift(1)` when `89.6%` of Open bars were missing, fabricated volume via `fillna(100000)`, failed Bonferroni (`p_adj=0.410`), and never isolated whether Quality actually helped or dragged (`-606 bps`). *Rule: ZERO HARKing, ZERO `fillna` fabrication, ZERO naive Quality overlays without isolated ablation.*
5. **`Atlas-Terminal` (Rejected)**: US momentum (`10.98%`) lost `-3.28%` selection alpha vs Equal-Weight (`14.39%`) on survivorship-biased Yahoo tickers (missing Shumway `-30%` to `-55%` delistings) and failed Bonferroni (`p_adj=1.00`). *Rule: Treat historical backtests lacking delistings or exact filing timestamps as UNVERIFIED / EXPLORATORY.*
6. **`Prism-V1` -> `Prism-V2` Forensic Lessons**: Caught `yfinance` 10x/100x ex-split double-division glitches, silent **199-day NSE index outages** (`Nifty 1D Rate Index` Feb–Aug 2020), legacy `/api/quote-equity` (`403`) -> `NextApi` (`200`), and `inav: 0` with `isINav: 'True'`. *Rule: Probe real upstream endpoints BEFORE writing parsers; fail closed on missing/zero fields; guard against data holes.*

---

## Macro, Tax & Execution Context (As of Dec 31, 2026)
- **Macro**: RBI Repo at `6.00%` (Dec 2026 tightening); India 10Y G-Sec `~7.20%–7.34%`; Fed Funds `4.00%–4.25%`.
- **Taxation**: Indian delivery equity holding `< 12 calendar months` pays **20% STCG + 4% cess (`20.8%`)**; `> 12 months` pays **12.5% LTCG** above ₹1.25L/FY exemption (`+4%` cess). Short-term event/PEAD strategies MUST model `20.8%` STCG + CDSL DP charges (`~₹15–₹20`/sell ISIN).
- **SEBI April 1, 2026 Automated Execution Framework**: Zero automated broker order dispatch (`placeOrder`/`modifyOrder`/`cancelOrder` prohibited). `Catalyst-Terminal` is **strictly ₹0-capital read-only research, earnings-quality forensics, and catalyst alerting**.

---

## Core Mission of `Catalyst-Terminal`
Price-only equity engines (`Forge-Terminal`, `Alpha`, `QMOM`, `Atlas`) cannot see *when* earnings drop, whether a company's cash conversion/receivables just deteriorated, or what regulatory/macro catalysts are imminent.
**`Catalyst-Terminal`** bridges deterministic Python quantitative forensics with attributed institutional intelligence (**Bigdata.com** MCP + public NSE disclosures):
1. **Strictly Deterministic & Offline-Testable Python Core (`₹0` / Zero Paid Keys Required):**
   - Public NSE corporate announcement, financial result filing, shareholding/pledge, and event-calendar ingestion (verified against live NSE endpoints first, `MockTransport` + `tmp_path` in tests).
   - **Strict Point-in-Time Filing Timestamp Discipline:** Every financial metric MUST store both `fiscal_period_end` AND `filing_or_announcement_timestamp` — **never** read `Mar 31` earnings before mid-May announcement timestamps.
   - Deterministic **Earnings Quality & Catalyst Risk Engine** (accruals / CFO-to-PAT divergence, DSO/working-capital bloat, debt/interest-coverage stress, binary pre-earnings `< N`-day event risk flags, post-earnings surprise / **PEAD** event measurement).
   - Read-only **Cross-Terminal Risk Overlay** capable of scanning `Forge-Terminal`'s live Top-30 holdings or any Nifty 500 watchlist cleanly without touching `Forge-Terminal` state.
2. **Attributed Deep-Research Layer (`Bigdata.com` MCP Workflow Integration):**
   - Leverages installed **Bigdata.com** (`find_securities`, `bigdata_company_tearsheet`, `bigdata_earnings_quality`, `bigdata_earnings_preview`, `bigdata_catalysts`, `bigdata_risk`) cleanly with strict source/URL attribution (`FMP`, `Quartr`, transcripts, filings) for flagged candidates — **never** fabricating figures and **never** tying offline `pytest` CI to live MCP calls.

---

## Non-Negotiable Engineering & Quant Boundaries
1. **Workflow Order**: Always follow `spec-driven-development` (Phase 0 Capability Map + `CONSTRAINTS.md` + Module `SPEC-*.md` BEFORE coding) -> `constraint-driven-development` (AST/regex `scripts/floor_guard.py` + `pyproject.toml` + `.gitignore` first) -> `test-driven-development` (RED -> GREEN) -> `doubt-driven-development` (fresh-context adversarial review) -> `security-and-hardening` (secret scrubbing, CSV formula injection protection, HTML `html.escape` XSS safety).
2. **Engineering Floor (Matches `Prism-V2`)**:
   - Python `3.13+` (`uv`), `from __future__ import annotations`, `mypy --strict`, `ruff` clean, `>= 80%` branch+line coverage (`pytest --cov-branch`), zero `# noqa` / `# type: ignore` / `# pragma` / stubs / empty `except`, offline tests `<= 30s` using `MockTransport` + `tmp_path` only.
3. **Never HARK or Cherry-Pick**: Pre-register hypotheses and ablations (e.g., *Does quality/accrual filtering improve forward outcomes vs unfiltered cohort?*) BEFORE viewing results; report every failed gate transparently.
4. **Zero Credential Leaks or Sibling Contamination**: Enforce strict `.gitignore` (`*.db`, `*.sqlite*`, `.env`, `*credentials*`, `data/live/`, `data/cache/`, `logs/`), sanitize untrusted exchange/company descriptions before CSV/HTML/JSON export (`allow_nan=False`), and keep `<workspace-root>/*` (sibling Project CODEX repos) strictly read-only.

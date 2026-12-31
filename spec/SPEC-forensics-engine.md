# Spec: forensics-engine — V1

**Capability Map Ref:** [capability-map.md](capability-map.md) (`forensics-engine`)  
**Depends On:** [SPEC-pit-store.md](SPEC-pit-store.md) (`pit-store`)  
**Status:** Approved (`2026-12-31`; Open Questions locked and 4 fixture-grounded refinements folded in below)

## Objective

Provide a pure, deterministic, offline-testable **Earnings Quality, Governance, Event-Risk, and `15:30 IST` Bar-Alignment Engine** consuming typed `pit_store.queries` snapshots (`AsOfSnapshot`, `StoredFiling`, `SecurityRecord`) with **zero** direct SQLite or HTTP calls. Because scoring is completely pure, both `watchlist-overlay` (Module 4) and `ablation-audit` (Module 5) invoke the exact same functions — guaranteeing 1:1 live-vs-backtest parity (matching `Prism-V2`'s parity discipline).

Key Indian-filing realities enforced directly from our `2026-12-31` live probes (`COFORGE`, `MARICO`, `FEDERALBNK`):
1. **Reg 33 semi-annual Cash Flow & Balance Sheet reality:** Q1/Q3 Ind-AS filings typically omit Cash Flow and Balance Sheet statements. Missing facts degrade cleanly to `None` with explicit `MetricAvailability` reasons (`UNAVAILABLE_Q1_Q3_OMITTED` / `UNAVAILABLE_MISSING_FACT`), **never** `0.0`, synthetic proxies, or `.fillna(...)`.
2. **Duration matching discipline:** Every flow ratio pairs numerator and denominator over the **exact same `(period_start, period_end, duration_days)`** span (`6M H1` with `6M H1`, `12M FY` with `12M FY`). Mixing `6M CFO / 3M PAT` is structurally impossible.
3. **Dual `SECTOR_EXEMPT_*` classification:** Banks, NBFCs, insurers, brokers, asset managers, exchanges, and fintech/financial-services entities (`FEDERALBNK`, `MAHABANK`, `MOTILALOFS`, `GROWW`, `MCX`, `PAYTM`, etc.) are classified using **both** `filing.taxonomy` (`BANKING`/`NBFC`/`INSURANCE`) **and** `security.industry` (plus explicit override hook in thresholds), emitting `SECTOR_EXEMPT_BANKING` / `SECTOR_EXEMPT_FINANCIALS` / `SECTOR_EXEMPT_INSURANCE` instead of misfiring Ind-AS CFO/DSO/D-E checks — while still evaluating bank/governance/event flags (`GNPA`, promoter pledge, `PIT` selling, `SAST`, overdue revision churn, board meetings, material announcements).
4. **Consolidation-scope discipline:** Scores `ConsolidationScope.CONSOLIDATED` as primary when present (`STANDALONE` fallback only if explicitly passed and tagged in the report), and optionally flags material **Consolidated vs Standalone CFO divergence** when both scopes exist at `as_of_utc` (e.g., `COFORGE` Q2 FY27 Consolidated H1 CFO `+₹1,081.1 Cr` vs Standalone H1 CFO `-₹300.6 Cr`!).
5. **Untrusted self-reported ratios excluded:** Leverage and interest coverage are computed strictly from raw INR line items (`BorrowingsCurrent + BorrowingsNoncurrent`, `Equity`, `ProfitBeforeTax`, `FinanceCosts`) — never reading `DebtEquityRatio` (`COFORGE` reported `0` on `0.25x` debt!).
6. **`15:30 IST` bar-alignment contract:** Exposes pure `align_filing_to_nse_bars(...)` separating **`event_reaction_bar`** from **`actionable_entry_bar`** (strictly first executable NSE `Open` after dissemination/broadcast `effective_available_at_utc`, zero same-bar close/open lookahead) plus Indian delivery equity cost/tax estimation (`20.8%` STCG `< 12m`, `₹17.70` CDSL DP/sell ISIN, delivery STT, stamp duty).

## Tech Stack

- **Language:** Python `3.13+` (`from __future__ import annotations`, `mypy --strict`, zero external runtime deps beyond stdlib).
- **Inputs:** Pure typed contracts from `catalyst_terminal.pit_store.queries` (`AsOfSnapshot`, `StoredFiling`, `SecurityRecord`) and `catalyst_terminal.nse_client.contracts` (`ConsolidationScope`, `FilingTaxonomy`, `FilingRevisionType`, `XbrlFactRecord`, `IST`).
- **Forbidden inside `forensics_engine/`:** `sqlite3`, `httpx`, filesystem I/O, `datetime.now()`, `.fillna(`.

## Commands

*(Executable once Module 3 is implemented.)*

```powershell
# Quality & static floor checks
uv run ruff check src tests scripts
uv run mypy --strict src scripts
python scripts/floor_guard.py

# Offline tests (pure functions, real COFORGE / FEDERALBNK fixture round-trip, <= 30s)
uv run pytest tests/test_forensics_engine.py --cov=src/catalyst_terminal --cov-branch --cov-report=term-missing
```

## Project Structure

```text
src/catalyst_terminal/
  forensics_engine/
    __init__.py      # Public boundary exports
    contracts.py     # SectorRegime, MetricAvailability, MetricResult, ForensicFlag, BarAlignment, ForensicsThresholds, CostModel, CompanyForensicReport
    sector.py        # Dual taxonomy + securities.industry (+ optional override set) classifier
    quality.py       # Duration-matched cash-flow accruals, CFO/PAT, DSO, computed D/E & ICR, Consol-vs-Standalone CFO divergence, Banking GNPA/ROA
    governance.py    # Promoter pledge (gated on tot_promoter_holding > 0), PIT cluster selling, SAST Reg 29 sales, revision churn
    events.py        # Board-meeting <N-day countdown, material announcement keyword classifier, 15:30 IST bar aligner, Indian tax/cost helper
    scorer.py        # Pure evaluate_company_snapshot(...) combining all axes deterministically
tests/
  test_forensics_engine.py  # Pure tests using real COFORGE & FEDERALBNK XBRLs via PitStore(":memory:") -> AsOfSnapshot
```

## Public Boundary Contracts

### 1. Thresholds & Cost Model (`contracts.py`)
- `ForensicsThresholds` (frozen validated dataclass; all finite positive):
  - `accrual_watch_ratio: float = 0.05` (`(PAT - CFO) / avg(Assets) > +5%`)
  - `accrual_risk_ratio: float = 0.10` (`> +10%`)
  - `cfo_pat_watch_min: float = 0.60` (`CFO / PAT < 0.60`)
  - `cfo_pat_risk_min: float = 0.30` (`< 0.30`)
  - `dso_watch_days: float = 120.0` (and `dso_spike_days: float = 20.0` vs prior matched period)
  - `de_watch_ratio: float = 1.0`, `de_risk_ratio: float = 2.0`
  - `icr_watch_min: float = 3.0`, `icr_risk_min: float = 1.5`
  - `consol_standalone_cfo_gap_ratio: float = 0.50` and `min_cfo_divergence_inr: float = 500_000_000.0` (`₹50 Cr`)
  - `gnpa_watch_ratio: float = 0.03`, `gnpa_risk_ratio: float = 0.05` (`3%` / `5%` for `BANKING`)
  - `promoter_pledge_watch_pct: float = 10.0`, `promoter_pledge_risk_pct: float = 25.0` (percent points matching NSE `perc_promoter_shares_pledged`)
  - `insider_sell_lookback_days: int = 90`, `insider_sell_min_txns: int = 2`, `insider_sell_min_inr: float = 50_000_000.0` (`₹5 Cr`)
  - `revision_churn_lookback_days: int = 180`
  - `pre_earnings_risk_days: int = 7`, `pre_earnings_watch_days: int = 14`
  - `announcement_lookback_days: int = 90`
  - `extra_financial_exempt_symbols: frozenset[str] = frozenset()` (optional explicit override for fintech/exchange edge cases whose NSE CSV `Industry` differs)
- `CostModel` (frozen validated dataclass, Indian delivery equity as of `2026-12-31`):
  - `stcg_tax_rate: float = 0.208` (`20% + 4% cess` for `< 12` calendar months)
  - `ltcg_tax_rate: float = 0.13` (`12.5% + 4% cess` above ₹1.25L FY exemption)
  - `cdsl_dp_per_sell_inr: float = 17.70` (`₹15 + 18% GST` per sell ISIN)
  - `stt_delivery_rate_per_leg: float = 0.001` (`0.1%` buy & sell delivery)
  - `stamp_duty_buy_rate: float = 0.00015` (`0.015%` buy leg)

### 2. Dual Sector Exemption (`sector.py`)
`classify_sector_regime(security: SecurityRecord | None, primary_filing: StoredFiling | None, thresholds: ForensicsThresholds) -> SectorRegime`:
1. Explicit symbol override in `thresholds.extra_financial_exempt_symbols` → `SECTOR_EXEMPT_FINANCIALS`.
2. Filing XBRL taxonomy: `BANKING` → `SECTOR_EXEMPT_BANKING`, `INSURANCE` → `SECTOR_EXEMPT_INSURANCE`, `NBFC` → `SECTOR_EXEMPT_FINANCIALS`.
3. `security.industry` (lowercased substring check):
   - `"bank"` → `SECTOR_EXEMPT_BANKING`
   - `"insurance"` → `SECTOR_EXEMPT_INSURANCE`
   - `"financial services"`, `"nbfc"`, `"capital market"`, `"stockbrok"`, `"asset management"`, `"exchange"`, `"depository"`, `"housing finance"`, `"fintech"`, `"payment"` → `SECTOR_EXEMPT_FINANCIALS`
4. Otherwise if `primary_filing` is `INDAS` (or absent with non-financial industry) → `INDAS_CORPORATE`.

*(Exact CSV `Industry` labels for `MAHABANK`, `MOTILALOFS`, `GROWW`, `MCX`, and `PAYTM` will be verified when Module 4 reads live `ind_niftymidcap150list.csv`; any non-matching label can be passed cleanly via `extra_financial_exempt_symbols`.)*

### 3. Earnings-Quality Metrics & Exact Degradation (`quality.py`)
- **Non-exempt (`INDAS_CORPORATE`) metrics:**
  - `cfo_to_pat`: picks cumulative span **matching `CFO`** (`CashFlowsFromUsedInOperatingActivities / ProfitLossForPeriod` with identical `(period_start, period_end, duration_days)`, requiring `ProfitLossForPeriod > 0`). When `CFO` is absent, classifies `UNAVAILABLE_Q1_Q3_OMITTED` by checking normalized `filing.reporting_quarter` first (`"first"`, `"q1"`, `"1st"`, `"third"`, `"q3"`, `"3rd"` — because NSE Q3 filings carry `~275d` 9M YTD spans!), falling back to `duration_days <= 95` **only** when `reporting_quarter` is missing/blank; otherwise `UNAVAILABLE_MISSING_FACT`.
  - `cash_flow_accrual_ratio`: annualized cash-flow accrual ratio `((ProfitLossForPeriod - CFO) / avg(Assets_open, Assets_close)) * (365.0 / duration_days)` over the exact cumulative span matching `CFO` (recording raw unannualized accrual in `detail` so `6M H1` and `12M FY` share the single `+0.05` / `+0.10` annual benchmark). `Assets_close` matches `period_end` instant; **`Assets_open` strictly requires an instant inside `[period_start - 3d, period_start]`** (matching prior FY closing Assets, never picking a mid-period Q1 instant!). Note: `coforge_q2fy27.xml` alone contains only `2026-09-30` `Assets`, so single-filing snapshots properly return `UNAVAILABLE_MISSING_FACT`, while a two-filing history (`FY26` + `Q2 FY27`) computes exact `avg(Assets)`. *(Cash-flow form only — never balance-sheet accruals distorted by M&A!)*
  - `dso_days`: prefers **standalone quarter (`<= 95d`)** `RevenueFromOperations` when present, else cumulative span, computing `(TradeReceivablesCurrent / RevenueFromOperations) * duration_days` (recording `duration_days` on `MetricResult`). Prior-period delta flags require comparable duration spans (`abs(curr.duration_days - prev.duration_days) <= 5`).
  - `inventory_days`: cleanly returns `MetricResult(value=None, availability=UNAVAILABLE_MISSING_FACT, detail="Inventories tag not yet in nse-client v1 curated XBRL list")` so downstream reports never misread absence as `0.0` (zero touch to `nse-client` in V1).
  - `debt_to_equity`: `(BorrowingsCurrent + BorrowingsNoncurrent) / Equity` at `period_end` instant (requires both borrowing lines; falls back `Equity` → `EquityAttributableToOwnersOfParent` **only** if `Equity` is absent, noting the tag in `detail`; requires denominator `> 0`; never reads XBRL `DebtEquityRatio`).
  - `interest_coverage`: prefers **standalone quarter (`<= 95d`)** when present, else cumulative span, computing `(ProfitBeforeTax + FinanceCosts) / FinanceCosts` over the **exact same** duration span (requires `FinanceCosts > 0`).
  - `consol_standalone_cfo_gap`: when optional `standalone_snapshot` is passed and both scopes carry CFO over the **identical** `(period_start, period_end)`, flags `CONSOL_STANDALONE_CFO_DIVERGENCE` (`RISK` if opposite signs with gap `>= ₹50 Cr`; `WATCH` if `|consol - standalone| / max(|consol|, |standalone|) >= 0.50` and gap `>= ₹50 Cr`).
- **Exempt (`SECTOR_EXEMPT_*`) handling:**
  - `cfo_to_pat`, `cash_flow_accrual_ratio`, `dso_days`, `inventory_days`, `debt_to_equity`, and `interest_coverage` return `MetricResult(value=None, availability=EXEMPT_SECTOR, ...)`.
  - `SECTOR_EXEMPT_BANKING` extracts `PercentageOfGrossNpa` (preferring standalone quarter `<= 95d` span when present, else cumulative; flags `GNPA_HIGH` / `GNPA_RISING` vs comparable-duration prior filing) and `ReturnOnAssets` (preferring standalone quarter `<= 95d`, e.g. `FEDERALBNK` `0.0033` `92d` over `0.0064` `183d`, recording `duration_days`).

### 4. Governance, Positioning & Event Flags (`governance.py`, `events.py`)
- **Promoter Pledge:** `tot_promoter_holding > 0` and `perc_promoter_shares_pledged is not None` gates `PROMOTER_PLEDGE_HIGH` (`>= 25%`, `RISK`) / `PROMOTER_PLEDGE_WATCH` (`>= 10%`, `WATCH`) and `PROMOTER_PLEDGE_SPIKE` (`+5 pp` vs prior pledge snapshot). When `tot_promoter_holding == 0` and `perc_total_shares_pledged > 0` (e.g. `COFORGE` `3.54%`), emits `INFO` flag `NON_PROMOTER_ENCUMBRANCE_PRESENT` — never a promoter-pledge alert!
- **PIT Insider Cluster Selling:** filters `pit_insiders` in `[as_of_utc - lookback_days, as_of_utc]` with `normalized_side == "SELL"` and finite positive `normalized_value_inr`; flags `INSIDER_CLUSTER_SELLING` when `count >= 2` and `total_inr >= ₹5 Cr`.
- **SAST Reg 29 Sale:** flags `SAST_SUBSTANTIAL_SALE` for trailing `90` days where `acq_sale_type` contains `"sale"`/`"disposal"`.
- **Revision Churn:** flags `FILING_REVISION_PRESENT` (`WATCH`) if the latest filing has `revision_type == REVISION`; `REVISION_CHURN_HIGH` (`RISK`) if `>= 2` revisions occurred in trailing `180` days across `filing_history`.
- **Board-Meeting Event Risk:** strictly reads `snapshot.board_meetings` (`announced_ts_utc <= as_of_utc`) for the earliest `meeting_date >= as_of_ist_date`: `days_to_event < 7` → `PRE_EARNINGS_BINARY_RISK` (`RISK`), `7 <= days_to_event <= 14` → `PRE_EARNINGS_UPCOMING` (`WATCH`).
- **Material Announcements:** deterministic regex checks on `desc + " " + text` over trailing `90` days (`COALESCE(exchange_diss_ts_utc, announcement_ts_utc) <= as_of_utc`): `AUDITOR_RESIGNATION` (`RISK`), `CREDIT_RATING_DOWNGRADE` (`RISK`), `REGULATORY_OR_TAX_NOTICE` (`WATCH`), `RESTATEMENT_OR_REVISION` (`WATCH`), `DEFAULT_OR_DEBT_STRESS` (`RISK`).
- **`15:30 IST` Bar Aligner (`align_filing_to_nse_bars`):**
  - Input: `effective_available_at_utc: datetime`, `trading_calendar: Sequence[date]` (sorted unique NSE session dates; rejects naive datetimes and raises `ForensicsValidationError` if no trading day strictly follows).
  - Converts to `IST`; market-close cutoff is `time(15, 30, 0)`.
  - If `ist_date in trading_calendar` **and** `ist_time < 15:30:00`: `event_reaction_date = ist_date`, `actionable_entry_date = next_session_after(ist_date)`, `is_after_market_close = False`.
  - Otherwise (`ist_time >= 15:30:00` **or** weekend/holiday): `event_reaction_date = first_session_after_or_on_next(ist_date)`, `actionable_entry_date = event_reaction_date`, `is_after_market_close = True`.
  - `actionable_entry_bar_type` is always `"NEXT_OPEN"` (never same-bar close or pre-release open!).
- **Cost & Tax Helper (`estimate_net_equity_pnl`):** computes `gross_pnl = sell_notional - buy_notional`, `charges = buy_stt + sell_stt + stamp_duty + cdsl_dp` (`₹17.70`/sell ISIN), conservative **`tax_inr = max(0.0, gross_pnl) * tax_rate`** (`20.8%` STCG when `holding_days < 365` / `is_ltcg=False`, `13.0%` LTCG above exemption — never emits negative-tax rebates on losing trades!), and `net_pnl = gross_pnl - charges - tax_inr` (zero synthetic cash yield).

### 5. Pure Entrypoint (`scorer.py`)
```python
def evaluate_company_snapshot(
    snapshot: AsOfSnapshot,
    *,
    standalone_snapshot: AsOfSnapshot | None = None,
    prior_pledge: PledgeRecord | None = None,
    revision_count_180d: int = 0,
    thresholds: ForensicsThresholds = ForensicsThresholds(),
) -> CompanyForensicReport:
    """Deterministically score an AsOfSnapshot with zero SQLite or HTTP side effects."""
```
- Flags sorted deterministically by `(severity_rank[RISK=0, WATCH=1, INFO=2], code, period_end)`.
- `consolidation_scope_used` records `CONSOLIDATED` or explicitly flagged `STANDALONE_FALLBACK` when `snapshot.consolidation_scope == STANDALONE`.

## Code Style

- Pure functions, frozen `slots=True` dataclasses, `from __future__ import annotations`, full `mypy --strict`, zero `sqlite3` / `httpx` / `fillna(` / suppressions.

## Testing Strategy

- **Framework:** `pytest` + `pytest-cov` (`--cov-branch`), 100% offline (`tmp_path` / `:memory:` via `PitStore`, real `tests/fixtures/nse/coforge_q2fy27.xml` & `federalbnk_latest.xml`).
- **Key Test Cases (`tests/test_forensics_engine.py`):**
  - `COFORGE` real Q2/H1 FY27 XBRL round-trip verifying exact `CFO/PAT` (`~95.1%`), computed `D/E` (`~0.25x`, ignoring XBRL `0`), `DSO`, `NON_PROMOTER_ENCUMBRANCE_PRESENT` (zero false promoter-pledge alert), and `CONSOL_STANDALONE_CFO_DIVERGENCE` (`+₹1,081.1 Cr` vs `-₹300.6 Cr`).
  - `FEDERALBNK` real `BANKING` XBRL round-trip verifying `SECTOR_EXEMPT_BANKING`, Ind-AS metrics marked `EXEMPT_SECTOR`, `PercentageOfGrossNpa = 0.0132` parsed cleanly, and `ReturnOnAssets` preserved.
  - Industry-only exemption (`MAHABANK`/`MOTILALOFS`/`GROWW`/`MCX`/`PAYTM` via `Financial Services` industry or `extra_financial_exempt_symbols`).
  - Q1/Q3 filing omitting CFO/BS degrades cleanly to `UNAVAILABLE_Q1_Q3_OMITTED` (`None`, never `0.0`); mismatched `6M CFO / 3M PAT` rejected as `UNAVAILABLE_DURATION_MISMATCH`.
  - `15:30 IST` boundary tests: `15:29:59 IST` (trading day), `15:30:00 IST` (exact cutoff), `21:31:28 IST`, Saturday/Sunday/holiday, and missing calendar coverage error.
  - `estimate_net_equity_pnl` verifying `20.8%` STCG + `₹17.70` DP + delivery STT + stamp duty.
  - AST/import hygiene sanity check ensuring `forensics_engine` never imports `sqlite3` or `httpx`.
- **Coverage Target:** `>= 80%` branch+line coverage on changed lines, keeping project baseline (`>= 89.35%` within `0.5%` tolerance) and runtime `<= 30s`.

## Boundaries

- **Always:** Require matched `(period_start, period_end, duration_days)` for every flow ratio; degrade missing facts to `None` with explicit `MetricAvailability`; exempt financial entities via both taxonomy and industry; align bars strictly past `15:30 IST`; keep scorer 100% pure.
- **Ask first:** Adding `Inventories` / extra XBRL tags to `nse-client` (requires a small delta spec), changing tax/STT rates, or introducing composite ML/weighted scores (`bigdata-earnings-quality` forbids fitted manipulation scores).
- **Never:** Import `sqlite3` or `httpx` in `forensics_engine`; read `DebtEquityRatio`; mix Consolidated and Standalone facts in one ratio; call `.fillna(`; fabricate `0.0` for missing Q1/Q3 CF/BS; accuse a company of "fraud" in flag text.

## Success Criteria

1. Pure `evaluate_company_snapshot(...)` scores real `COFORGE` (`INDAS_CORPORATE`) and `FEDERALBNK` (`SECTOR_EXEMPT_BANKING`) snapshots with zero DB/HTTP imports.
2. Q1/Q3 missing CF/BS and `Inventories` return `None` with exact `MetricAvailability` reasons; mismatched durations are refused; `DebtEquityRatio` is never consulted.
3. Dual `SECTOR_EXEMPT_*` classification prevents Ind-AS false alarms on financial entities while preserving governance/event/NPA flags.
4. `align_filing_to_nse_bars` separates `event_reaction_date` vs `actionable_entry_date` cleanly across `15:30 IST` and non-trading days with zero lookahead.
5. `ruff`, `mypy --strict`, `floor_guard.py`, and `pytest --cov-branch` (`>= 80%` diff, baseline preserved, `<= 30s`) all pass cleanly.

## Out of Scope (Deferred)

- Adding `Inventories` tag to `nse-client/xbrl.py` (clean delta if needed after Module 3).
- Loading `Forge-Terminal/records/` or running cohort ranking (`watchlist-overlay` — Module 4).
- Historical OHLCV ingestion, `validate_split_continuity`, and Bonferroni ablation (`ablation-audit` — Module 5).
- Terminal/CSV/HTML/JSON rendering & CLI (`reporter-cli` — Module 6).

## Open Questions

*(None remaining — thresholds, `inventory_days` V1 status, and all 4 refinements locked 2026-12-31.)*

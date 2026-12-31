# Spec: ablation-audit — V1

**Capability Map Ref:** [capability-map.md](capability-map.md) (`ablation-audit`)  
**Depends On:** [SPEC-pit-store.md](SPEC-pit-store.md), [SPEC-forensics-engine.md](SPEC-forensics-engine.md)  
**Status:** Approved (`2026-12-31`; Open Questions confirmed and 4 clarifying details folded in below)

## Assumptions

1. **Zero paid historical data vendors:** Daily OHLCV bars and benchmark series enter as user-supplied local CSV files or typed in-memory tuples (zero live network/HTTP downloads inside `ablation-audit`; `pytest` runs 100% offline with synthetic `tmp_path` CSVs and `PitStore(":memory:")`).
2. **Current NSE Integrated Filing XBRL window is `< 3` years:** SEBI's Integrated Filing - Financials feed starts around `Q4 FY25`, giving roughly `~1.5` years of clean XBRL coverage through `2026-12-31`. Any real-data run under `1095` calendar days or built on current `2026` index constituents (without delistings / Shumway `-30%` to `-55%` terminal returns) MUST self-tag as `UNVERIFIED_EXPLORATORY` with `[SHORT_WINDOW_EXPLORATORY]` and `survivorship_caveat=True`.
3. **Zero automated order dispatch & zero qualitative bleed:** Strictly read-only offline evaluation (`₹0` capital). Interactive `Bigdata.com` MCP outputs from `docs/bigdata-workflow.md` NEVER enter `ablation-audit`.
4. **Macro / tax constants match `GEMINI.md` (`2026-12-31`):** Reuses `forensics_engine.contracts.DEFAULT_COST_MODEL` (`20.8%` STCG `< 12` calendar months, `13.0%` LTCG `>= 12` calendar months, `0.1%` STT per leg, `0.015%` buy stamp duty, `₹17.70` CDSL DP per sell ISIN) plus explicit one-way slippage (`15 bps` baseline; `2x` = `30 bps` and `3x` = `45 bps` stress scenarios). Uninvested cash earns **`0.0%`**. Risk-free rate for `Sharpe`/`Sortino` defaults to **`0.0%`** (disclosed explicitly; never invents a synthetic RBI cash-yield curve inside offline fixtures).

## Objective

Provide a strictly deterministic, zero-lookahead, anti-HARKing **Pre-Registered Ablation & Event-Study Audit Harness** that empirically tests whether `forensics-engine`'s deterministic flags add after-cost, after-tax risk-adjusted value over an unfiltered equal-weight cohort baseline (`B0`) — or whether they fail statistical significance and must be honestly reported as `HYPOTHESIS_REJECTED`.

Directly encodes every Project CODEX failure guard:
- **`Alpha-Terminal`:** Strict out-of-sample / cost-and-tax-adjusted net outcomes (never raw gross spreads).
- **`Bullion-Terminal`:** Overnight/earnings-gap realism — never assumes tight stop-losses fill cleanly across result gaps.
- **`Omni-Terminal` / `Sector-Terminal`:** Zero synthetic idle cash yield (`0.0%`) and zero unablated timing overlays.
- **`QMOM-Terminal`:** Zero HARKing (`DEFAULT_THRESHOLDS` locked; no parameter sweeping), zero `.fillna(` fabrication, zero synthetic `Open = Close.shift(1)`, isolated `H1..H5` ablation vs `B0`, Bonferroni multiple-testing adjustment (`N_hypotheses = 5`).
- **`Atlas-Terminal`:** Explicit survivorship & short-window honesty tags (`UNVERIFIED_EXPLORATORY`, `[SHORT_WINDOW_EXPLORATORY]`, `survivorship_caveat=True`).
- **`Prism-V1` -> `Prism-V2`:** `validate_split_continuity` catches `> 5x` unadjusted overnight ex-split jumps, inverted OHLC bars, duplicates, and missing `Open`/`Close` holes.

## Tech Stack

- **Language:** Python `3.13+` (`from __future__ import annotations`, `mypy --strict`).
- **Dependencies:** Internal (`pit_store`, `forensics_engine`, `nse_client.contracts`) + stdlib (`csv`, `dataclasses`, `datetime`, `hashlib`, `json`, `math`, `pathlib`, `random`, `statistics`). **Zero** new third-party runtime packages (`numpy`/`scipy`/`pandas` not required; pure stdlib keeps installs lightweight, deterministic, and `.fillna(`-free).

## Commands

*(Executable once Module 5 is implemented; CLI `catalyst ablation` wiring ships in Module 6 `reporter-cli`.)*

```powershell
# Quality & static floor checks
uv run ruff check src tests scripts
uv run mypy --strict src scripts
python scripts/floor_guard.py

# Offline tests (100% synthetic tmp_path OHLCV CSVs + PitStore :memory:; zero HTTP / zero MCP)
uv run pytest tests/test_ablation_audit.py --cov=src/catalyst_terminal --cov-branch --cov-report=term-missing
```

## Project Structure

```text
src/catalyst_terminal/
  ablation_audit/
    __init__.py      # Public boundary exports
    contracts.py     # BenchmarkSeriesType, HypothesisId, VerdictTag, OhlcvBar, DataIntegrityReport, StressScenarioResult, HypothesisResult, EventStudyResult, AblationAuditReport
    ohlcv.py         # Strict CSV loader (symlink-safe, zero .fillna, real Open+Close required) + validate_split_continuity (>5x jump quarantine)
    portfolio.py     # Deterministic FIFO delivery-lot simulator (T+1 Open execution, 0.0% cash yield, slippage + STT + stamp + CDSL DP + 20.8% STCG / 13.0% LTCG, Pre-Tax & After-Tax metrics)
    statistics.py    # Seeded circular block bootstrap (block_size=5, n_resamples>=1000) on centered excess daily returns + Bonferroni p_adj (N_hypotheses=5)
    runner.py        # Pre-registered H0/B0 + H1..H5 ablation matrix (DEFAULT_THRESHOLDS locked), Event Study (event_reaction_date & actionable_entry_date), and exploratory/survivorship honesty tagging
tests/
  test_ablation_audit.py  # 100% synthetic tmp_path OHLCV/benchmark CSVs + PitStore :memory: + AST check banning Bigdata/MCP/HTTP imports
```

## Public Boundary Contracts

### 1. Real `Open` + `Close` OHLCV Loader & Split Continuity Guard (`ohlcv.py`)
- `OhlcvBar` (frozen dataclass): `symbol: str`, `session_date: date`, `open: float`, `high: float | None`, `low: float | None`, `close: float`, `volume: float | None`.
  - Rejects `bool`, `NaN`, `Inf`, `open <= 0`, `close <= 0`, or missing `open`/`close` (`AblationValidationError`). Never substitutes `Open = Close.shift(1)` or fills gaps.
  - When `high`/`low` are provided, validates `low <= min(open, close)` and `high >= max(open, close)`.
- `BenchmarkSeriesType(StrEnum)`: `TRI = "TRI"`, `PRICE_RETURN_ONLY = "PRICE_RETURN_ONLY"`.
  - `load_benchmark_csv(path, *, series_type: BenchmarkSeriesType, benchmark_name: str = "NIFTY MIDCAP 150")` refuses symlinks, requires explicit `series_type` (never silently assumes `TRI`!), and requires strictly increasing unique trading dates with positive finite `close` (and optional `open`).
- `validate_split_continuity(bars: Sequence[OhlcvBar], *, max_overnight_jump_ratio: float = 5.0) -> SplitCheckResult`:
  - Checks strictly sorted unique `session_date`s (duplicates raise/quarantine).
  - Checks consecutive-session ratios `open_t / close_{t-1}` and `close_t / close_{t-1}`; any jump `> max_overnight_jump_ratio` or `< 1.0 / max_overnight_jump_ratio` quarantines the **entire symbol** (`quarantined_symbols`, reason `"UNADJUSTED_SPLIT_OR_GLITCH"` with exact dates and ratio) rather than silently patching or emitting phantom returns.
  - `load_ohlcv_directory(dir_path)` / `load_ohlcv_csv(path)` reads split-adjusted daily CSVs (`date,open,high,low,close,volume` or `symbol,date,open,close,...`), runs `validate_split_continuity` per symbol, and tracks every quarantined symbol and missing-date hole cleanly in `DataIntegrityReport`.

### 2. Zero-Synthetic-Cash Delivery Portfolio Simulator (`portfolio.py`)
- **Execution timing (zero lookahead):**
  - Monthly rebalance signal evaluated at the **last trading session Close** of each month (`signal_date`, `as_of_utc` = `signal_date` `15:30:00 IST` converted to UTC — strictly using filings disseminated `<= as_of_utc`).
  - **Eligibility:** A symbol is eligible on `signal_date` only if it has a valid, non-quarantined `OhlcvBar` **on `signal_date`** (prevents pre-IPO lookahead / stale phantom holdings).
  - Trades execute strictly at the **first subsequent trading session `Open`** (`T+1 Open`). If a symbol has no valid bar on `T+1 Open`, execution fails closed (blocked trade; stays in cash/existing position; never fills at `Close` or stale bar).
  - **Sparse MTM halt handling:** `ohlcv.py` remains strictly sparse (zero `.fillna(`). If an already-held symbol has no bar on a mid-month session, daily mark-to-market carries its last traded `Close` while incrementing `stale_valuation_days` on `PortfolioDayPoint` / `PerformanceMetrics.max_stale_valuation_days`.
  - **Integer share sizing:** Defaults to `allow_fractional_shares: bool = False` (floors shares cleanly so `qty * (open * (1 + slippage) + open * stt + open * stamp_duty) <= available_cash`).
- **Zero synthetic cash yield:** `cash_yield_annual = 0.0` (hard-coded invariant in `ExecutionFrictionConfig`; any non-zero attempt raises `AblationValidationError`).
- **Friction & Tax (`ExecutionFrictionConfig`):**
  - Reuses `CostModel = DEFAULT_COST_MODEL` (`stt_delivery_rate_per_leg=0.001`, `stamp_duty_buy_rate=0.00015`, `cdsl_dp_per_sell_inr=17.70`, `stcg_tax_rate=0.208`, `ltcg_tax_rate=0.13`).
  - One-way slippage: `15.0 bps` baseline (`0.0015`). Stress scenarios run automatically at `1x` (`15 bps`), `2x` (`30 bps`), and `3x` (`45 bps`).
  - Effective buy price = `open * (1 + slippage)`; effective sell price = `open * (1 - slippage)`.
  - **FIFO Lot Tax Accounting:** Tracks `(symbol, buy_date, qty, buy_unit_cost_ex_charges)`. Holding duration `>= 12` calendar months (exact anniversary date via `add_12_months(buy_date)`) taxes realized gain at `ltcg_tax_rate` (`13.0%`), else `stcg_tax_rate` (`20.8%`). Conservative loss-trade floor: `tax_inr = max(0.0, gross_pnl_inr) * tax_rate` (no phantom negative-tax rebates; STT + stamp duty + `₹17.70` DP per sold ISIN still apply). Note: `₹1.25L/FY` Sec 112A LTCG exemption is intentionally omitted (conservative floor, zero capital-scale distortion) and documented explicitly.
  - Marks portfolio daily at `Close` (`pre_tax_equity` excluding statutory taxes, `after_tax_equity` deducting cumulative taxes paid and accrued unrealized exit-free cash balance — realized FIFO tax deducted on sell date).
- **Performance Metrics (`PerformanceMetrics`, reported for BOTH `pre_tax` and `after_tax`):**
  - `total_return`, `twr_cagr` (`(end / start) ** (365.25 / span_days) - 1` when `span_days > 0`), `xirr` (Newton/bisection on initial/terminal cashflows — equals `twr_cagr` when zero external flows), `max_drawdown` (peak-to-trough `<= 0.0`), `annualized_vol` (`stdev * sqrt(252)`), `sharpe` (`mean * 252 / (stdev * sqrt(252))` at `rf = 0.0%`, `None` when `vol == 0`), `sortino` (downside deviation over negative daily returns against `0.0%`, `None` when zero downside days), `calmar` (`twr_cagr / abs(max_drawdown)`, `None` when `max_drawdown == 0`), `turnover_annualized`, `total_charges_inr`, `total_tax_inr`, `trade_count`, `avg_cash_weight`.

### 3. Fixed Pre-Registered Hypothesis Matrix (`runner.py`)
- **Anti-HARKing Lock:** `run_preregistered_ablation(...)` hard-locks `thresholds = DEFAULT_THRESHOLDS` and records `thresholds_sha256` (SHA-256 of canonical `json.dumps(asdict(DEFAULT_THRESHOLDS), sort_keys=True)`) and `hypothesis_spec_version = "v1.0"`. Rejects non-default `ForensicsThresholds` inside `run_preregistered_ablation` (prevents post-hoc threshold tuning/grid search).
- **Fixed `N_hypotheses = 5`** compared identically against baseline **`H0` (`B0` — Unfiltered equal-weight cohort over valid non-quarantined symbols)**:
  - **`H1` (`QUALITY_SCREEN`):** Excludes symbols with `ForensicFlagSeverity.RISK` in `{LOW_CFO_TO_PAT, HIGH_ACCRUALS, HIGH_DEBT_TO_EQUITY}` (`SECTOR_EXEMPT_*` pass untouched!). Equal-weights surviving non-excluded eligible stocks (`100%` cash at `0.0%` yield if 0 survive).
  - **`H2` (`GOVERNANCE_DISTRESS_SCREEN`):** Excludes symbols with `{PROMOTER_PLEDGE_HIGH, AUDITOR_RESIGNATION, CREDIT_RATING_DOWNGRADE, DEFAULT_OR_DEBT_STRESS, REVISION_CHURN_HIGH}` at `RISK` severity, **plus** `INSIDER_CLUSTER_SELLING` (emitted at `WATCH` severity by `governance.py`). Equal-weights surviving non-excluded eligible stocks (`100%` cash if 0 survive).
  - **`H3` (`EVENT_WINDOW_DEFERRAL`):** Reserves `1 / len(post_exclusion_targets)` slots across all eligible symbols (`post_exclusion_targets` = all eligible stocks for `H3`). For symbols **not already held** carrying `PRE_EARNINGS_BINARY_RISK` (`< 7` calendar days to board meeting) at `signal_date`, holds that slot in `0.0%` cash until the post-result filing's `actionable_entry_date` **`Open`** (via `forensics_engine.events.align_filing_to_nse_bars`; if no filing appears before the next monthly rebalance, stays deferred in cash). Existing held positions remain held (zero forced churn before earnings).
  - **`H4` (`QUALITY_PLUS_GOVERNANCE`):** Combined exclusion union `H1 | H2`, equal-weighted across surviving eligible stocks (`100%` cash if 0 survive).
  - **`H5` (`FULL_FORENSIC_EVENT_OVERLAY`):** Combined `H1 | H2 | H3` — excludes `H1 | H2` names, reserves `1 / len(post_exclusion_targets)` slots across surviving eligible stocks, and holds `PRE_EARNINGS_BINARY_RISK`-deferred unheld slots in `0.0%` cash until post-result `actionable_entry_date` `Open`.
- **Honest Per-Hypothesis Verdict (`HypothesisVerdict`):**
  - `HYPOTHESIS_SUPPORTED` **only if ALL hold:**
    1. `bootstrap.p_adj < 0.05` (Bonferroni over `N_hypotheses = 5`, i.e., raw `p_value < 0.01`),
    2. `after_tax.sharpe > baseline.after_tax.sharpe` (both non-`None`) **or** (`after_tax.max_drawdown > baseline.after_tax.max_drawdown` and `after_tax.twr_cagr >= baseline.after_tax.twr_cagr`),
    3. `is_exploratory` is `False` (`>= 1095` calendar days AND `delistings_included=True` AND `pit_constituents_supplied=True`).
  - `EXPLORATORY_SIGNAL_UNVERIFIED` if statistical + Sharpe/DD criteria pass on an exploratory/short-window/survivorship-biased run (`verdict_tag = "UNVERIFIED_EXPLORATORY"`, never promoted as proven alpha!).
  - **`HYPOTHESIS_REJECTED`** (default!) whenever `p_adj >= 0.05` OR after-tax Sharpe/DD does not improve vs `B0` OR insufficient observations (`< 20` paired trading days).

### 4. Paired Event Study Audit (`runner.py`)
- Scans only `filing_category == "financials"` filings stored in `PitStore` (via public `PitStore.list_financial_filings(...)`) with `effective_available_at_utc` inside `[start_date, end_date]` (IST session bounds).
- De-duplicates same-release filings by `(symbol, period_end, release_date_ist, revision_type)` preferring `CONSOLIDATED` over `STANDALONE`.
- Scores each selected release strictly via `store.query_as_of(sym, filing.effective_available_at_utc, ...)` (plus `standalone_snapshot` when `CONSOLIDATED` is primary, `prior_pledge`, and `revision_count_180d`).
- Aligns `filing.effective_available_at_utc` via `forensics_engine.events.align_filing_to_nse_bars` against the benchmark trading calendar -> `(event_reaction_date, actionable_entry_date)`.
- Computes benchmark-adjusted abnormal returns (using supplied `BenchmarkSeries`):
  - **Reaction window (`event_reaction_date`):** `T+0..T+5` Close abnormal returns relative to the **trading session strictly preceding `event_reaction_date`** (`D-1` Close if released pre-close `< 15:30 IST` on a trading day, `D` Close if released `>= 15:30 IST` or on a holiday/weekend).
  - **Tradable post-filing drift (`actionable_entry_date`):** `actionable_entry_date` **`Open`** -> `T+5` `Close` and `T+20` `Close` abnormal returns (zero lookahead; requires real positive `Open` on `actionable_entry_date` and real `Close` on target session — missing horizons emit `None`, never filled!).
- Aggregates `n_events`, `mean`, `median`, `hit_rate_negative`, and `min`/`max` per `(severity_bucket, horizon)` so we see honestly whether `RISK`/`WATCH` flags precede negative reaction/PEAD drift.

### 5. Circular Block Bootstrap & Bonferroni Correction (`statistics.py`)
- `circular_block_bootstrap_test(excess_daily_returns: Sequence[float], *, n_hypotheses: int = 5, block_size: int = 5, n_resamples: int = 2000, seed: int = 20261231) -> BootstrapTestResult`:
  - Rejects `n_resamples < 1000`, `block_size <= 0`, `n_hypotheses <= 0`, or non-finite values (`AblationValidationError`).
  - Uses isolated `random.Random(seed)` (never mutates global RNG state!).
  - Receives aligned **after-tax daily returns** `d_t = r_Hi,t - r_B0,t` starting post-inception (`t >= 1`).
  - Centers paired excess series `d_t` around its sample mean: `c_t = d_t - mean(d)`.
  - Draws `ceil(T / block_size)` circular wrap-around blocks of length `block_size` (trimmed to exact length `T`) per resample; computes `boot_mean`.
  - One-sided `H_a: E[d_t] > 0`:
    - `raw_p_value = (1 + count(boot_mean >= obs_mean)) / (n_resamples + 1)`
    - `p_adj_bonferroni = min(1.0, raw_p_value * n_hypotheses)`
  - Also reports stationary 95% CI bounds `(ci_low_95, ci_high_95)` from uncentered block-bootstrap means (`2.5th` / `97.5th` percentiles) and `n_days = len(excess_daily_returns)`.
  - If `len(excess_daily_returns) < 20` or zero-variance (`all(d == 0.0)` or `all(d == d[0])`): returns `raw_p_value = 1.0`, `p_adj_bonferroni = 1.0`, `detail = "INSUFFICIENT_OBSERVATIONS"` (or `"ZERO_VARIANCE_EXCESS_RETURN"`).

### 6. Honesty & Exploratory Tagging (`contracts.py` / `runner.py`)
- `is_short_window = (end_date - start_date).days < 1095`
- `survivorship_caveat = (not delistings_included) or (not pit_constituents_supplied)`
- If `is_short_window` OR `survivorship_caveat`:
  - `verdict_tag = "UNVERIFIED_EXPLORATORY"`
  - `exploratory_markers` includes `"[SHORT_WINDOW_EXPLORATORY]"` when `is_short_window` and `"[SURVIVORSHIP_BIAS_CAVEAT]"` when `survivorship_caveat`.
- Else: `verdict_tag = "FULL_SAMPLE_AUDIT"`.
- Report also preserves `benchmark_name`, `benchmark_series_type` (`TRI` vs `PRICE_RETURN_ONLY`), `cost_model`, `stress_multipliers = (1.0, 2.0, 3.0)`, `quarantined_symbols`, `thresholds_sha256`, `hypothesis_spec_version`, and serializes cleanly via `format_ablation_json(report)` with `json.dumps(..., allow_nan=False)`.

## Code Style

- Frozen `slots=True` dataclasses, `from __future__ import annotations`, full `mypy --strict`, zero `# noqa` / `# type: ignore` / `# pragma`, zero `.fillna(`, zero `Bigdata.com` / MCP / HTTP imports, explicit validation errors (`AblationValidationError`), deterministic RNG (`random.Random(seed)`).

```python
@dataclass(frozen=True, slots=True)
class BootstrapTestResult:
    """Seeded circular block-bootstrap test on paired excess daily returns (r_Hi - r_B0)."""

    n_days: int
    obs_mean_daily_excess: float
    block_size: int
    n_resamples: int
    n_hypotheses: int
    seed: int
    raw_p_value: float
    p_adj_bonferroni: float
    ci_low_95: float
    ci_high_95: float
    detail: str = ""
```

## Testing Strategy

- **Framework:** `pytest` + `pytest-cov` (`--cov-branch`), 100% offline (`tmp_path` + `PitStore(":memory:")` + autouse socket blocker).
- **Key Tests (`tests/test_ablation_audit.py`):**
  - `ohlcv.py`: rejects missing `Open`, `NaN`/`Inf`/`<= 0`, duplicate dates, inverted `High`/`Low`, symlinks; `validate_split_continuity` quarantines `6x` overnight ex-split jump (both `close->open` and `close->close`) without crashing valid symbols.
  - `portfolio.py`: exact hand-calculated FIFO STCG (`20.8%`) vs LTCG (`13.0%` after `>= 12` calendar months), loss-trade tax floor (`tax=0.0`, charges still deducted!), `0.0%` cash yield assertion (rejecting non-zero cash yield), `1x`/`2x`/`3x` slippage monotonicity (`net_1x >= net_2x >= net_3x`), `T+1 Open` execution (never same-bar Close!), missing `T+1 Open` stays in cash.
  - `statistics.py`: deterministic repeatability with fixed `seed`, zero excess return yields `p_value == 1.0`, strong positive synthetic excess series yields low `raw_p_value` and `p_adj == min(1.0, raw_p_value * 5)`, rejects `n_resamples < 1000` / `block_size <= 0`.
  - `runner.py`: end-to-end synthetic multi-month cohort verifying `H0/B0` + all `H1..H5` hypotheses (`SECTOR_EXEMPT_*` passes `H1` untouched; `INSIDER_CLUSTER_SELLING` triggers `H2`; `PRE_EARNINGS_BINARY_RISK` defers new entry to post-result `actionable_entry_date` **`Open`** in `H3`), non-default `ForensicsThresholds` rejected, `< 3y` / non-delisting run emits `UNVERIFIED_EXPLORATORY` + `[SHORT_WINDOW_EXPLORATORY]` + `survivorship_caveat=True`, Event Study `event_reaction_date` `T+1..T+5` & `actionable_entry_date` `Open -> T+5/T+20` hand-verified, `PRICE_RETURN_ONLY` vs `TRI` preserved, `format_ablation_json` validates `allow_nan=False`.
  - AST check confirming zero `mcp`, `bigdata`, `httpx`, `requests`, `urllib`, `openai`, or `anthropic` imports in `src/catalyst_terminal/ablation_audit/`.
- **Coverage Target:** `>= 80%` branch+line coverage on changed lines, keeping project baseline (`>= 90.25%` within `0.5%` tolerance) and runtime `<= 30s`.

## Boundaries

- **Always:** Lock `DEFAULT_THRESHOLDS` in pre-registered runs; enforce `0.0%` cash yield; require real `Open` + `Close` bars guarded by `validate_split_continuity`; report Pre-Tax & After-Tax metrics across `1x`/`2x`/`3x` slippage stress; report `HYPOTHESIS_REJECTED` honestly when `p_adj >= 0.05` or net risk-adjusted metrics fail; tag `< 3y` or non-delisting/non-PIT runs `UNVERIFIED_EXPLORATORY`.
- **Ask first:** Changing `N_hypotheses`, changing `DEFAULT_THRESHOLDS`, adding `numpy`/`scipy`/`pandas` dependencies, or modeling a non-zero cash yield / `Sec 112A` ₹1.25L exemption.
- **Never:** Sweep/optimize thresholds to pass `p_adj < 0.05` (HARKing); use `.fillna(` or `Open = Close.shift(1)`; fetch live HTTP or `Bigdata.com` MCP inside `ablation-audit`; claim exploratory `< 3y` results as proven alpha.

## Success Criteria

1. `ohlcv.py` rejects missing/bad `Open`/`Close` and quarantines `> 5x` overnight split glitches cleanly while preserving clean symbols.
2. `portfolio.py` computes exact FIFO Indian delivery costs & taxes (`20.8%` STCG / `13.0%` LTCG, `0.0%` cash yield, conservative loss-trade tax floor) at strict `T+1 Open` across `1x`/`2x`/`3x` slippage stress.
3. `statistics.py` runs seeded circular block bootstrap (`block_size=5`, `n_resamples>=1000`) with Bonferroni `p_adj = min(1.0, raw_p * 5)`.
4. `runner.py` evaluates locked `H0/B0` + `H1..H5` + Event Study (`event_reaction_date` `T+1..T+5`, `actionable_entry_date` `Open -> T+5/T+20`), enforces `UNVERIFIED_EXPLORATORY` / `[SHORT_WINDOW_EXPLORATORY]` / `survivorship_caveat=True`, preserves `TRI` vs `PRICE_RETURN_ONLY`, and defaults to `HYPOTHESIS_REJECTED`.
5. `ruff`, `mypy --strict`, `floor_guard.py`, and `pytest --cov-branch` (`>= 80%` diff, baseline preserved, `<= 30s`) all pass cleanly.

## Out of Scope (Deferred)

- Live NSE bhavcopy downloader or split-adjustment corporate-action engine (V2 delta; V1 consumes user-supplied split-adjusted daily OHLCV CSVs).
- CLI command `catalyst ablation` and HTML/CSV/terminal rendering (`reporter-cli` — Module 6).
- Multi-factor alpha weighting / continuous scoring / position-sizing optimizers (rejected per `QMOM-Terminal` anti-overfitting discipline).
- `Inventories` XBRL tag addition for `inventory_days` (deferred pending Module 5 real-cohort evidence).

## Open Questions

*(None remaining — `INSIDER_CLUSTER_SELLING` native `WATCH` severity in `H2`, `rf = 0.0%`, omission of `₹1.25L/FY` Sec 112A exemption, and all 4 execution/weighting/event-study/bootstrap clarifications locked 2026-12-31.)*

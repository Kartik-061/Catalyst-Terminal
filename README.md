# Catalyst-Terminal

**Zero-capital, strictly read-only Indian equity Point-in-Time (PIT) filing forensics, earnings-quality analytics, and catalyst alerting.**

Built as part of **Project CODEX** under SEBI's automated execution framework (`zero` broker keys, `zero` order-dispatch functions). The Python core and test suite run **100% offline-deterministic** with minimal runtime dependencies (`defusedxml`, `httpx`) and zero paid API keys. Optional qualitative deep-research workflows for flagged names live separately in [docs/bigdata-workflow.md](docs/bigdata-workflow.md) ([Bigdata.com](https://bigdata.com)) with zero runtime or CI coupling.

> **CI Status:** GitHub Actions workflow included at [`.github/workflows/ci.yml`](.github/workflows/ci.yml) (`ubuntu-latest`, Python `3.13`, `uv sync --locked --extra dev`, `ruff`, `mypy --strict`, `floor_guard.py`, zero-warning `runpy` check, `pytest --cov-branch`).

---

## Architecture (Strict Acyclic DAG)

```text
nse-client ──► pit-store ──► forensics-engine ──┬──► watchlist-overlay ──┐
                                                └──► ablation-audit ─────┴──► reporter-cli
```

| Module | Responsibility |
|---|---|
| `nse_client` | Zero-key cookie-warmed NSE HTTP adapter (`/get-quotes/equity` & `/companies-listing/...` warmups), pooled `httpx.Client` with `reset_session()` rotation, `>= 0.35s` pacing, `defusedxml` XBRL parser (`INDAS`/`BANKING`/`NBFC`/`INSURANCE`/`GOVERNANCE`), unit-measure resolution (`INR`, `INRPerShare`, `pure`), per-filing corrupt/timeout XBRL isolation, parse-before-cache, locale-independent IST→UTC timestamps, TTL + immutable archive cache. |
| `pit_store` | Bitemporal stdlib `sqlite3` (WAL) store (`isolation_level=None`, explicit `BEGIN IMMEDIATE` writes & `BEGIN DEFERRED` snapshot reads). Keeps immutable `Original` and `Revision` rows side-by-side (`REVISION > ORIGINAL > NEW > LEGACY`), ISIN alias history, order-independent pledge linking, 6 composite read indexes (including `COALESCE` covering index on `announcements`), and strict `query_as_of(symbol, as_of_utc)`. |
| `forensics_engine` | Pure scorer (zero SQLite/HTTP imports): earnings quality (`CFO/PAT`, annualized cash-flow accrual ratio, `DSO`, raw `Borrowings/Equity`, `ICR`, banking `GNPA`/`ROA`), directional Consolidated-vs-Standalone CFO divergence, promoter pledge / PIT / SAST / revision churn flags, tightened authority+enforcement regulatory/tax notice matching, board-meeting countdowns, `15:30 IST` bar alignment, and Indian delivery cost/tax helper. |
| `watchlist_overlay` | Strictly read-only `.csv`-only `Forge-Terminal` records loader, polite sequential cohort sync (`session_rotate_every=20`, single bulk `pledge:all`, non-fatal optional feeds), ranked cohort overlay, and `RISK`/`WATCH`-only offline triage manifest builder for interactive [Bigdata.com](https://bigdata.com) review. |
| `ablation_audit` | Anti-HARKing offline evaluation harness locking `DEFAULT_THRESHOLDS` (SHA-256 recorded), real split-adjusted `Open`+`Close` CSVs guarded by `validate_split_continuity` (`> 5x` jump quarantine, zero `.fillna(`), `0.0%` idle cash yield, integer FIFO Indian delivery lots (`15/30/45 bps` slippage stress, `0.1%` STT/leg, `0.015%` stamp, `₹17.70` CDSL DP/sell, `20.8%` STCG / `13.0%` LTCG conservative floor), seeded circular block bootstrap (`block_size=5`, `n_resamples>=1000`, Bonferroni `p_adj`), and de-duplicated Event Study. |
| `reporter_cli` | Zero-daemon `catalyst` CLI (`sync`, `overlay`, `triage`, `ablation`), docstring-only `__init__.py` + minimal `__main__.py` (zero `runpy` warnings), pre-`mkdir` symlink-free path checks, atomic temp+`os.replace` writes, formula-safe CSV, strict JSON (`allow_nan=False`), ANSI CSI/OSC/C1-sanitized terminal tables, and self-contained XSS-safe HTML dashboards (zero CDN, zero `innerHTML`). |

---

## Real Indian Filing Safeguards

- **Point-in-time `15:30 IST` cutoff:** Every filing stores `fiscal_period_end` separately from `effective_available_at_utc` (`broadcast_Date` → `revised_Date` → `creation_Date`), distinguishing `event_reaction_date` from tradable `actionable_entry_date` (`NEXT_OPEN`).
- **SEBI Reg 33 semi-annual omission honesty:** Q1/Q3 filings omitting Cash Flow / Balance Sheet statements degrade cleanly to `None` (`UNAVAILABLE_Q1_Q3_OMITTED`), never `0.0` or `.fillna(`.
- **Dual `SECTOR_EXEMPT_*` classification:** Banking, NBFC, Insurance, and Capital-Markets companies are exempted using **both** XBRL taxonomy and NSE index `Industry` metadata (`--metadata-index midcap150` default on `--universe forge`).
- **Untrusted self-reported ratios excluded:** Computes leverage strictly from raw `BorrowingsCurrent` + `BorrowingsNoncurrent` over `Equity` (ignoring broken XBRL `DebtEquityRatio: 0`).
- **Bitemporal revision cutovers:** `Original` and `Revision` filings persist side-by-side (`filing_category = 'financials'` isolated from governance filings; `NO_NSE_FILINGS_AVAILABLE` tags BSE-primary / `0`-filing tickers cleanly).

---

## Empirical Findings — NIFTY Midcap 150 (`2025-04-01` .. `2026-12-31`)

> **Honesty Banner:** `UNVERIFIED_EXPLORATORY` · `[SHORT_WINDOW_EXPLORATORY]` (`639` calendar days `< 3y`) · `[SURVIVORSHIP_BIAS_CAVEAT]` (current index constituents, no delistings) · Benchmark: **`PRICE_RETURN_ONLY`** (`NIFTYMIDCAP150.NS`: `+17.78%` price return, dividends excluded).  
> Dataset: **`147/150`** Midcap 150 stocks synced with financials (**`2,128`** financial filings, **`2,119`** parsed XBRLs, **`141,457`** announcements, `150/150` valid OHLCV, `0` quarantined), **`1,157`** de-duplicated Event Study releases (`971` deduped).

### 1. Clean Event Study (Same-Day `PRE_EARNINGS_*` Excluded from Bucketing)

Buckets: **`CLEAN_INFO = 699`** · **`WATCH = 306`** · **`RISK = 152`**.

| Horizon | `CLEAN_INFO` Mean / Med (Neg %) | `WATCH` Mean / Med (Neg %) | `RISK` Mean / Med (Neg %) | `RISK − CLEAN` (Mean / Med) |
|---|---:|---:|---:|---:|
| `T+0` | `-0.05%` / `-0.31%` (`52.8%`) | `-0.03%` / `-0.32%` (`55.6%`) | **`-0.95%` / `-1.10%`** (`64.5%`) | **`-90 bps` / `-79 bps`** |
| `T+1` | `-0.29%` / `-0.54%` (`56.8%`) | `-0.28%` / `-0.25%` (`53.6%`) | **`-1.43%` / `-1.60%`** (`63.8%`) | **`-114 bps` / `-106 bps`** |
| `T+5` | `-0.52%` / `-0.78%` (`58.1%`) | `-0.24%` / `-0.59%` (`55.2%`) | **`-1.90%` / `-2.29%`** (`64.5%`) | **`-138 bps` / `-151 bps`** |
| `OPEN_TO_T+5` | `-0.80%` / `-1.26%` (`60.8%`) | `-0.42%` / `-0.84%` (`58.8%`) | **`-1.54%` / `-2.14%`** (`62.5%`) | **`-74 bps` / `-88 bps`** |
| `OPEN_TO_T+20` | `-0.62%` / `-1.00%` (`54.8%`) | `-1.41%` / `-2.33%` (`61.3%`) | **`-1.60%` / `-2.70%`** (`61.2%`) | **`-98 bps` / `-170 bps`** |

### 2. Pre-Registered `H0..H5` Ablation (`₹1 Cr`, `15 bps` 1x Slippage, `0.0%` Cash Yield, `n_days = 412`)

| Hypothesis | Pre-Tax Ret | After-Tax Ret (CAGR) | Max DD | Sharpe | Turn | Charges / Tax | `p_adj` | Verdict |
|---|---:|---:|---:|---:|---:|---:|---:|---|
| `H0_BASELINE` | `+12.31%` | **`+10.08%`** (`+5.64%`) | `-13.32%` | **`0.46`** | `0.60x` | `₹46.4k` / `₹220.9k` | — | Reference |
| `H1_QUALITY` | **`+12.98%`** | `+10.04%` (`+5.62%`) | `-12.90%` | `0.46` | `0.89x` | `₹57.9k` / `₹289.6k` | `1.0000` | **`HYPOTHESIS_REJECTED`** |
| `H2_GOVERNANCE` | `+11.66%` | `+9.26%` (`+5.19%`) | `-13.05%` | `0.43` | `0.71x` | `₹50.4k` / `₹248.1k` | `1.0000` | **`HYPOTHESIS_REJECTED`** |
| `H3_EVENT_DEFERRAL` | `+12.17%` | `+10.00%` (`+5.60%`) | `-13.32%` | `0.46` | `0.58x` | `₹43.9k` / `₹214.3k` | `1.0000` | **`HYPOTHESIS_REJECTED`** |
| `H4_QUALITY_GOVERNANCE` | `+12.11%` | `+8.85%` (`+4.97%`) | `-12.80%` | `0.42` | `1.00x` | `₹61.9k` / `₹319.0k` | `1.0000` | **`HYPOTHESIS_REJECTED`** |
| `H5_FULL_OVERLAY` | `+11.82%` | `+8.60%` (`+4.83%`) | `-12.80%` | `0.41` | `0.99x` | `₹59.4k` / `₹314.5k` | `1.0000` | **`HYPOTHESIS_REJECTED`** |

**Takeaway:** Although `RISK` flags show negative post-release abnormal drift (`-90` to `-170 bps` median vs `CLEAN_INFO`) and `H1_QUALITY` adds **`+67 bps` Pre-Tax** (`+12.98%` vs `+12.31%`), higher monthly turnover (`0.89x` vs `0.60x`) adds **`+₹68.7k` STCG tax** and **`+₹11.4k` charges**, flipping After-Tax returns negative (`+10.04%` vs `+10.08%`, `p_adj = 1.0000`). **Catalyst-Terminal is therefore intentionally deployed as a human-in-the-loop forensic radar paired with [Bigdata.com](https://bigdata.com), never as an automated sell overlay.**

*(V1.2 SQLite covering/composite indexes reduced full `150`-stock ablation runtime from `5m 33s` → `41.2s`, an `8.1×` speedup.)*

---

## Quickstart

Requires **Python 3.13+** and [`uv`](https://docs.astral.sh/uv/). All live databases, caches, and generated reports write strictly into gitignored `data/live/` and `data/cache/`.

```bash
# Install locked environment
uv sync --locked --extra dev

# 1) Sync NIFTY Midcap 150 (or --universe forge --forge-dir /path/to/records)
uv run catalyst sync \
  --db data/live/catalyst_pit.db \
  --cache-dir data/cache/nse \
  --universe midcap150 \
  --out-dir data/live/reports

# 2) Rank forensic risks offline (writes overlay.csv, overlay.json, overlay.html)
uv run catalyst overlay \
  --db data/live/catalyst_pit.db \
  --universe index-csv \
  --index-csv /path/to/ind_niftymidcap150list.csv \
  --as-of 2026-12-31T15:30:00+05:30 \
  --out-dir data/live/reports

# 3) Emit RISK/WATCH triage queue for manual Bigdata.com review (zero MCP calls)
uv run catalyst triage \
  --db data/live/catalyst_pit.db \
  --universe symbols \
  --symbols COFORGE,FEDERALBNK,MARICO \
  --out-dir data/live/reports

# 4) Run locked pre-registered offline ablation audit
uv run catalyst ablation \
  --db data/live/catalyst_pit.db \
  --ohlcv-dir data/cache/ohlcv \
  --benchmark-csv data/cache/benchmark_midcap150.csv \
  --benchmark-type price_return_only \
  --start 2025-04-01 \
  --end 2026-12-31 \
  --initial-capital 10000000 \
  --out-dir data/live/reports_1cr
```

---

## Quality Verification

```bash
uv run ruff check src tests scripts
uv run mypy --strict src scripts
uv run python scripts/floor_guard.py
uv run python -W error::RuntimeWarning -m catalyst_terminal.reporter_cli --help
uv run pytest --cov=src/catalyst_terminal --cov-branch --cov-report=term-missing
```

All tests are 100% offline (`MockTransport` + `tmp_path` + autouse socket blocker in `tests/conftest.py`). Latest verified suite: **`140 passed`**, **`90.53%`** branch+line coverage.

---

## Disclaimer

This software is strictly for educational, archival, and read-only quantitative research purposes. It does not execute orders, connect to broker accounts, or constitute investment advice.

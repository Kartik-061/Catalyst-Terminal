# Tasks: Module 1 — `nse-client`

## Task 1: Set up `uv` env, package skeleton, fixtures & offline socket blocker
- **Acceptance:** `uv sync --extra dev` installs `defusedxml`, `httpx`, `mypy`, `pytest`, `pytest-cov`, `ruff`, `types-defusedxml`; `tests/conftest.py` blocks live `socket.socket.connect` & `socket.create_connection` via `autouse=True`; trimmed real `2026-12-31` fixtures live in `tests/fixtures/nse/` (`COFORGE` `INDAS` XML, `FEDERALBNK` `BANKING` XML, representative JSON snippets).
- **Verify:** `uv run pytest --version` and `python scripts/floor_guard.py` clean.
- **Dependencies:** None
- **Files:** `src/catalyst_terminal/__init__.py`, `tests/conftest.py`, `tests/fixtures/nse/*`
- **Scope:** Small–Medium

## Task 2: TDD `nse_client/contracts.py`
- **Acceptance:** Failing tests first (`RED`), then implement enums, exceptions, `normalize_nse_symbol`, `validate_nsearchives_url` (rejects `.../null`, non-HTTPS, non-allowlisted hosts, dot-segments; allows `.xml`/`.pdf`), locale-independent `parse_nse_timestamp_to_utc` (`JAN..DEC` + `SEPT`, `date_only_eod`), `format_utc_iso`, `resolve_filing_availability_utc`, and frozen typed dataclasses.
- **Verify:** `uv run pytest tests/test_nse_contracts.py` passes (`GREEN`).
- **Dependencies:** Task 1
- **Files:** `tests/test_nse_contracts.py`, `src/catalyst_terminal/nse_client/contracts.py`
- **Scope:** Small (2 files)

## Task 3: TDD `nse_client/cache.py` and `nse_client/session.py`
- **Acceptance:** Failing tests first (`RED`), then implement symlink-safe `(path, *path.parents)` atomic `DiskResponseCache` (`6h` JSON TTL, `24h` CSV TTL, immutable `seq_id`/URL XBRL archive cache) and pooled cookie-warmed `NseHttpSession` (never warms `/`, `>= 0.35s` injectable clock/sleep pacing, `403` single re-warmup, `429`/`5xx` exponential backoff, `fetch_xbrl_bytes` enforcing `10 MB` cap + host allowlist).
- **Verify:** `uv run pytest tests/test_nse_cache_session.py` passes (`GREEN`).
- **Dependencies:** Task 2
- **Files:** `tests/test_nse_cache_session.py`, `src/catalyst_terminal/nse_client/cache.py`, `src/catalyst_terminal/nse_client/session.py`
- **Scope:** Medium (3 files)

## Checkpoint: Foundation (Tasks 1–3)
- [x] `uv run ruff check src tests scripts`
- [x] `uv run mypy --strict src scripts`
- [x] `uv run pytest tests/test_nse_contracts.py tests/test_nse_cache_session.py`

## Task 4: TDD `nse_client/parsers.py`
- **Acceptance:** Failing tests first (`RED`), then implement parsers for `integrated-filing-results` (handling `Original`/`Revision` null `broadcast_Date`, `.../null` PDF), legacy `corporates-financial-results` (filtering null `broadCastDate`), `NextApi` quote/status, corporate announcements, board meetings, event calendar, corporate actions, shareholding master, `pledge_data` (whitespace + `totPromoterHolding` vs `percSharesPledged`), SAST Reg 29, PIT insider (`Sell` in `secAcq`/`secVal`), and Nifty index CSVs.
- **Verify:** `uv run pytest tests/test_nse_parsers.py` passes (`GREEN`).
- **Dependencies:** Task 2
- **Files:** `tests/test_nse_parsers.py`, `src/catalyst_terminal/nse_client/parsers.py`
- **Scope:** Small (2 files)

## Task 5: TDD `nse_client/xbrl.py`
- **Acceptance:** Failing tests first (`RED`), then implement `defusedxml` XBRL parser detecting taxonomy (`INDAS`/`BANKING`/`NBFC`/`INSURANCE`/`GOVERNANCE`/`OTHER`), resolving `<unit>` `<measure>` definitions (`iso4217:INR`, `iso4217:INR/xbrli:shares`, `xbrli:pure`), preserving every non-dimensional `(tag, period_start, period_end, instant)` fact distinctly (3M vs 6M vs instant vs PY instant), extracting `NatureOfReportStandaloneConsolidated`, excluding untrusted `DebtEquityRatio`/`DebtServiceCoverageRatio` from curated lookups, and rejecting `> 10 MB` / malformed / XXE XML payloads.
- **Verify:** `uv run pytest tests/test_xbrl_parser.py` passes (`GREEN`).
- **Dependencies:** Task 2
- **Files:** `tests/test_xbrl_parser.py`, `src/catalyst_terminal/nse_client/xbrl.py`
- **Scope:** Small (2 files)

## Task 6: TDD `nse_client/client.py` & `nse_client/__init__.py`
- **Acceptance:** Failing tests first (`RED`), then implement `NseDisclosuresClient` integrating `NseHttpSession`, `DiskResponseCache`, `parsers`, and `xbrl`: `size=50` pagination stopping cleanly on `totalCount == 0` / empty page / `max_pages=20`, default skipping of `Governance` XML downloads (`include_governance=True` opt-in), `include_legacy=True` opt-in, `seq_id`/URL dedup cache skip, index CSV fetching, and public `__init__.py` exports.
- **Verify:** `uv run pytest tests/test_nse_client.py` passes (`GREEN`).
- **Dependencies:** Tasks 3, 4, 5
- **Files:** `tests/test_nse_client.py`, `src/catalyst_terminal/nse_client/client.py`, `src/catalyst_terminal/nse_client/__init__.py`
- **Scope:** Medium (3 files)

## Checkpoint: Module 1 Complete
- [x] `uv run ruff check src tests scripts`
- [x] `uv run mypy --strict src scripts`
- [x] `python scripts/floor_guard.py` (exit `0`)
- [x] `uv run pytest --cov=src/catalyst_terminal --cov-branch --cov-report=term-missing` (`>= 80%`, `<= 30s`)
- [x] Verify new `floor_guard.py` `urlopen`/`http.client` test checks against deliberate violations

---

# Module 2 Tasks: `pit-store`

## Task M2-1: TDD `pit_store/schema.py`
- **Acceptance:** Failing tests first (`RED`), then implement `SCHEMA_VERSION = "1"`, `PitStoreError` / `PitStoreValidationError` / `PitStoreSchemaError`, `require_utc_iso`, `require_finite_float`, `deterministic_key(parts)`, `initialize_schema(conn)` with WAL PRAGMAs, `schema_meta` future-version refusal, and all 13 tables + indexes.
- **Verify:** `uv run pytest tests/test_pit_store.py -k schema`
- **Files:** `tests/test_pit_store.py`, `src/catalyst_terminal/pit_store/schema.py`

## Task M2-2: TDD `pit_store/queries.py`, `pit_store/store.py`, `pit_store/__init__.py`
- **Acceptance:** Failing tests first (`RED`), then implement full `PitStore` context manager + pure read helpers covering: `Original` vs `Revision` cutover, `filing_category = 'financials'` isolation, XBRL scope/taxonomy precedence, legacy `legacy::{symbol}::{raw_seq_id}` namespacing, `isin_aliases`, order-independent exact pledge linking + ambiguity refusal, announcement `COALESCE(exchange_diss_ts_utc, announcement_ts_utc) <= as_of_utc`, `latest_pledge` `(broadcast_ts_utc DESC, shp_date DESC)`, `list_upcoming_board_meetings` backed strictly by `board_meetings`, `BEGIN DEFERRED` snapshot reads, symlink refusal, and `bool`/`NaN`/`Inf` rejection.
- **Verify:** `uv run pytest tests/test_pit_store.py --cov=src/catalyst_terminal --cov-branch`
- **Files:** `src/catalyst_terminal/pit_store/queries.py`, `src/catalyst_terminal/pit_store/store.py`, `src/catalyst_terminal/pit_store/__init__.py`, `tests/test_pit_store.py`

## Checkpoint: Module 2 Complete
- [x] `uv run ruff check src tests scripts`
- [x] `uv run mypy --strict src scripts`
- [x] `python scripts/floor_guard.py`
- [x] `uv run pytest --cov=src/catalyst_terminal --cov-branch --cov-report=term-missing` (`>= 80%` diff, baseline updated if higher)

---

# Module 3 Tasks: `forensics-engine`

## Task M3-1: TDD `forensics_engine/contracts.py` & `sector.py`
- **Acceptance:** Failing tests first (`RED`), then implement enums, `ForensicsValidationError`, validated `ForensicsThresholds` / `CostModel`, `MetricResult`, `ForensicFlag`, `BarAlignment`, `NetPnlEstimate`, `CompanyForensicReport`, and dual taxonomy+industry (+ override) `classify_sector_regime`.
- **Verify:** `uv run pytest tests/test_forensics_engine.py -k sector`
- **Files:** `src/catalyst_terminal/forensics_engine/contracts.py`, `src/catalyst_terminal/forensics_engine/sector.py`, `tests/test_forensics_engine.py`

## Task M3-2: TDD `quality.py`, `governance.py`, `events.py`, `scorer.py`, `__init__.py`
- **Acceptance:** Failing tests first (`RED`), then implement duration-matched quality metrics (`Q1/Q3` `reporting_quarter` check, strict `[period_start - 3d, period_start]` opening `Assets`, annualized cash-flow accrual, `Equity` → `EquityAttributableToOwnersOfParent` fallback, `92d` preferred for `dso_days`/`interest_coverage`/`ReturnOnAssets`, comparable `±5d` delta guard, `CONSOL_STANDALONE_CFO_DIVERGENCE`), governance/event flags, `15:30 IST` bar aligner, conservative `max(0.0, gross_pnl)` tax helper, pure `evaluate_company_snapshot`, and AST/import check confirming zero `sqlite3`/`httpx` imports.
- **Verify:** `uv run pytest tests/test_forensics_engine.py --cov=src/catalyst_terminal --cov-branch`
- **Files:** `src/catalyst_terminal/forensics_engine/quality.py`, `src/catalyst_terminal/forensics_engine/governance.py`, `src/catalyst_terminal/forensics_engine/events.py`, `src/catalyst_terminal/forensics_engine/scorer.py`, `src/catalyst_terminal/forensics_engine/__init__.py`, `tests/test_forensics_engine.py`

## Checkpoint: Module 3 Complete
- [x] `uv run ruff check src tests scripts`
- [x] `uv run mypy --strict src scripts`
- [x] `python scripts/floor_guard.py`
- [x] `uv run pytest --cov=src/catalyst_terminal --cov-branch --cov-report=term-missing` (`>= 80%` diff, baseline updated if higher)

---

# Module 4 Tasks: `watchlist-overlay`

## Task M4-1: TDD helper extensions on `pit_store` & `nse_client`
- **Acceptance:** Failing tests first (`RED`), then implement `PitStore.get_prior_pledge`, `PitStore.count_recent_revisions`, and optional `skip_xbrl_seq_ids: AbstractSet[str] | None = None` on `NseDisclosuresClient.fetch_integrated_filings`.
- **Verify:** `uv run pytest tests/test_pit_store.py tests/test_nse_client.py`
- **Files:** `src/catalyst_terminal/pit_store/queries.py`, `src/catalyst_terminal/pit_store/store.py`, `src/catalyst_terminal/nse_client/client.py`, `tests/test_pit_store.py`, `tests/test_nse_client.py`

## Task M4-2: TDD `watchlist_overlay/` & `docs/bigdata-workflow.md`
- **Acceptance:** Failing tests first (`RED`), then implement `contracts.py`, `forge_loader.py` (comment stripping, regex naming, `&`/`-` tickers, `<= 0.02` SELL rounding, symlink/non-CSV refusal), `sync.py` (sequential, non-fatal batch feeds, `skip_xbrl_seq_ids`, `SYNC_ERROR` vs `PARTIAL_ERROR`), `overlay.py` (ranking, `STANDALONE_FALLBACK`, divergence wiring, `RISK`/`WATCH`-only triage manifest with `max_items` validation, `allow_nan=False` JSON & Markdown), `__init__.py`, and `docs/bigdata-workflow.md`.
- **Verify:** `uv run pytest tests/test_watchlist_overlay.py --cov=src/catalyst_terminal --cov-branch`
- **Files:** `src/catalyst_terminal/watchlist_overlay/*`, `docs/bigdata-workflow.md`, `tests/test_watchlist_overlay.py`

## Checkpoint: Module 4 Complete
- [x] `uv run ruff check src tests scripts`
- [x] `uv run mypy --strict src scripts`
- [x] `python scripts/floor_guard.py`
- [x] `uv run pytest --cov=src/catalyst_terminal --cov-branch --cov-report=term-missing` (`>= 80%` diff, baseline updated if higher)


---

# Module 5 Tasks: `ablation-audit`

## Task M5-1: TDD `PitStore.list_financial_filings` boundary helper
- **Acceptance:** Failing test first (`RED`), then implement `select_financial_filings_in_window` in `pit_store/queries.py` and `PitStore.list_financial_filings(symbols, *, start_utc, end_utc)` in `pit_store/store.py` (strictly filtering `filing_category = 'financials'` and `effective_available_at_utc` in `[start_utc, end_utc]`, ordered chronologically).
- **Verify:** `uv run pytest tests/test_pit_store.py`
- **Dependencies:** None
- **Files:** `src/catalyst_terminal/pit_store/queries.py`, `src/catalyst_terminal/pit_store/store.py`, `tests/test_pit_store.py`
- **Scope:** Small (3 files)

## Task M5-2: TDD `ablation_audit/contracts.py`, `ohlcv.py`, and `statistics.py`
- **Acceptance:** Failing tests first (`RED`), then implement frozen contracts, symlink-safe sparse CSV loader requiring positive finite `Open`+`Close` (`validate_split_continuity` quarantining `> 5x` overnight jumps, duplicates, inverted `High`/`Low`), explicit `BenchmarkSeriesType` (`TRI` / `PRICE_RETURN_ONLY`), and seeded circular block bootstrap (`block_size=5`, `n_resamples>=1000`, centered null test, Bonferroni `p_adj`, zero-variance constant series -> `p_value=1.0`, `p_adj=1.0`).
- **Verify:** `uv run pytest tests/test_ablation_audit.py -k "ohlcv or split or benchmark or bootstrap"`
- **Dependencies:** None
- **Files:** `src/catalyst_terminal/ablation_audit/contracts.py`, `src/catalyst_terminal/ablation_audit/ohlcv.py`, `src/catalyst_terminal/ablation_audit/statistics.py`, `tests/test_ablation_audit.py`
- **Scope:** Medium (4 files)

## Task M5-3: TDD `ablation_audit/portfolio.py`
- **Acceptance:** Failing tests first (`RED`), then implement deterministic FIFO delivery-lot simulator: `0.0%` cash yield invariant, integer share sizing default (`allow_fractional_shares=False`) with full cash check (`open * (1 + slippage) + stt + stamp_duty`), `T+1 Open` execution blocking missing opens, sparse MTM carrying last `Close` across mid-month halts with `stale_valuation_days`, exact 12-calendar-month STCG (`20.8%`) / LTCG (`13.0%`) with conservative `max(0.0, gross_pnl)` tax floor and `₹17.70` DP/sell, `1x`/`2x`/`3x` (`15/30/45 bps`) slippage stress, and Pre-Tax/After-Tax `twr_cagr`, `xirr`, `max_drawdown`, `annualized_vol`, `sharpe`, `sortino`, `calmar`.
- **Verify:** `uv run pytest tests/test_ablation_audit.py -k "portfolio or fifo or slippage or tax"`
- **Dependencies:** Task M5-2
- **Files:** `src/catalyst_terminal/ablation_audit/portfolio.py`, `tests/test_ablation_audit.py`
- **Scope:** Small (2 files)

## Task M5-4: TDD `ablation_audit/runner.py` and `__init__.py`
- **Acceptance:** Failing tests first (`RED`), then implement `run_preregistered_ablation` (locked `DEFAULT_THRESHOLDS` + SHA-256, `H0/B0` + `H1..H5` weighting semantics, `SECTOR_EXEMPT_*` passing `H1`, `INSIDER_CLUSTER_SELLING` native `WATCH` triggering `H2`, `PRE_EARNINGS_BINARY_RISK` deferring unheld slots in `H3`/`H5` to post-result `actionable_entry_date` `Open`), Event Study deduping `(symbol, period_end, release_date_ist, revision_type)` preferring `CONSOLIDATED` anchored to `Close` strictly preceding `event_reaction_date` (`T+0..T+5`) and `actionable_entry_date` `Open -> T+5/T+20`, exploratory/survivorship tags, `format_ablation_json(..., allow_nan=False)`, and AST check banning external/MCP/HTTP imports.
- **Verify:** `uv run pytest tests/test_ablation_audit.py`
- **Dependencies:** Tasks M5-1, M5-2, M5-3
- **Files:** `src/catalyst_terminal/ablation_audit/runner.py`, `src/catalyst_terminal/ablation_audit/__init__.py`, `tests/test_ablation_audit.py`
- **Scope:** Small (3 files)

## Checkpoint: Module 5 Complete
- [x] `uv run ruff check src tests scripts`
- [x] `uv run mypy --strict src scripts`
- [x] `python scripts/floor_guard.py`
- [x] `uv run pytest --cov=src/catalyst_terminal --cov-branch --cov-report=term-missing` (`>= 80%` diff, baseline `>= 90.25%` preserved, `<= 30s`)


---

# Module 6 Tasks: `reporter-cli`

## Task M6-1: TDD `reporter_cli/io_safety.py` and `reporter_cli/renderers.py`
- **Acceptance:** Failing tests first (`RED`), then implement symlink-free pre-`mkdir` validators, atomic temp+`os.replace` writer (cleaning up temp file on error), `csv_safe_cell`, `sanitize_terminal_text` (CSI/OSC/lone ESC/C0/C1), `escape_html`, `strict_json_dumps`, and terminal/CSV/JSON/HTML renderers for `sync`, `overlay`, and `ablation` (zero CDN/`innerHTML`, prominent `[SHORT_WINDOW_EXPLORATORY]`, `[UNVERIFIED_EXPLORATORY]`, `[SURVIVORSHIP_BIAS_CAVEAT]`, `TRI` vs `PRICE_RETURN_ONLY`, `SYNC_ERROR`/`PARTIAL_ERROR` banners).
- **Verify:** `uv run pytest tests/test_reporter_cli.py -k "io_safety or render"`
- **Dependencies:** None
- **Files:** `src/catalyst_terminal/reporter_cli/io_safety.py`, `src/catalyst_terminal/reporter_cli/renderers.py`, `tests/test_reporter_cli.py`
- **Scope:** Small (3 files)

## Task M6-2: TDD `reporter_cli/cli.py`, `__main__.py`, and `__init__.py`
- **Acceptance:** Failing tests first (`RED`), then implement `catalyst` CLI (`sync`, `overlay`, `triage`, `ablation`), injectable `client_factory`/`store_factory`/`now_utc`/`stdout`/`stderr`, aware `--as-of` check, explicit `--universe {forge,symbols,index-csv}` + `--index-csv`, upfront path checks before DB/HTTP, `sync` exit codes `0`/`1`/`2`, docstring-only `__init__.py` + 2-line `__main__.py`, `runpy -W error::RuntimeWarning` subprocess check, and AST ban on `_conn`/`sqlite3`/`mcp`/`bigdata`/`openai`/`anthropic`.
- **Verify:** `uv run pytest tests/test_reporter_cli.py`
- **Dependencies:** Task M6-1
- **Files:** `src/catalyst_terminal/reporter_cli/__init__.py`, `src/catalyst_terminal/reporter_cli/__main__.py`, `src/catalyst_terminal/reporter_cli/cli.py`, `tests/test_reporter_cli.py`
- **Scope:** Medium (4 files)

## Checkpoint: Module 6 Complete
- [x] `uv run ruff check src tests scripts`
- [x] `uv run mypy --strict src scripts`
- [x] `python scripts/floor_guard.py`
- [x] `uv run python -W error::RuntimeWarning -m catalyst_terminal.reporter_cli --help`
- [x] `uv run pytest --cov=src/catalyst_terminal --cov-branch --cov-report=term-missing` (`>= 80%` diff, baseline `>= 90.25%` preserved, `<= 30s`)


---

# V1.1 Live-Hardening Tasks

## Task V1.1-1: TDD `nse_client` transport wrap & per-filing XBRL resilience
- **Acceptance:** `_warm_origin` wraps `httpx.HTTPError` → `NseFetchError`; `fetch_integrated_filings` catches `(ExternalPayloadError, NseFetchError)` per filing, records `xbrl(<seq_id>): ...` warning, retains valid filings/XBRLs, and leaves failed `seq_id` unarchived (`raw_sha256 IS NULL`).
- **Verify:** `uv run pytest tests/test_nse_cache_session.py tests/test_nse_client.py`

## Task V1.1-2: TDD `forensics_engine` regulatory regex, directional CFO gap & empty-filings INFO
- **Acceptance:** `REGULATORY_OR_TAX_NOTICE` rejects 6-token boilerplate and matches paired authority+enforcement (`"SEBI penalty under Regulation 30"` triggers); `CONSOL_STANDALONE_CFO_DIVERGENCE` keeps signed metric + opposite-sign `RISK` + restricts same-sign `WATCH` to `consol_cfo < standalone_cfo`; `scorer.py` emits `INFO: NO_NSE_FILINGS_AVAILABLE` when `not snapshot.filings`; `ForensicsThresholds` unchanged.
- **Verify:** `uv run pytest tests/test_forensics_engine.py`

## Task V1.1-3: TDD `reporter_cli` `--metadata-index` enrichment
- **Acceptance:** `--metadata-index {none,midcap150,nifty500}` defaults `midcap150` on `--universe forge`, `none` on `--universe symbols`; fetches & upserts once before `sync_cohort` bulk `upsert_pledges`; records non-fatal `batch_warnings` if index fetch fails.
- **Verify:** `uv run pytest tests/test_reporter_cli.py`

## Checkpoint: V1.1 Complete
- [x] `ruff`, `mypy --strict`, `floor_guard.py`, `runpy -W error::RuntimeWarning`, `pytest --cov-branch`
- [x] Commit V1.1 on `main` (zero `data/` or caches staged)
- [x] Re-run live Forge-30 `sync` + `overlay` + `triage` and report updated triage table


---

# V1.2 Event-Study Bucketing & Scale Tasks

## Task V1.2-1: TDD clean Event Study bucketing (`ablation_audit/runner.py`)
- **Verify:** `uv run pytest tests/test_ablation_audit.py -k same_day_earnings`

## Task V1.2-2: TDD 6 additive read indexes (`pit_store/schema.py`)
- **Verify:** `uv run pytest tests/test_pit_store.py -k read_indexes`

## Task V1.2-3: TDD `reset_session()` & `session_rotate_every=20` (`session.py`, `sync.py`)
- **Verify:** `uv run pytest tests/test_nse_cache_session.py tests/test_watchlist_overlay.py -k rotate`

## Task V1.2-4: TDD `--initial-capital` on `catalyst ablation` (`reporter_cli/cli.py`)
- **Verify:** `uv run pytest tests/test_reporter_cli.py -k initial_capital`

## Checkpoint: V1.2 Complete
- [x] V1.1 live Forge-30 `sync` + `overlay` + `triage` completed (`d92a560`, `OK=29 PARTIAL=1 SYNC_ERROR=0`)
- [x] `ruff`, `mypy --strict`, `floor_guard.py`, `runpy -W error::RuntimeWarning`, `pytest --cov-branch`
- [x] Commit V1.2 on `main` (zero `data/` staged)
- [ ] Re-run `catalyst ablation` at `₹10L` & `₹1 Cr` and report speedup + clean Event Study buckets
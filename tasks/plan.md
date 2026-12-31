# Implementation Plan: Module 1 — `nse-client`

Source spec: [spec/SPEC-nse-client.md](../spec/SPEC-nse-client.md)  
Capability Map Ref: [spec/capability-map.md](../spec/capability-map.md) (`nse-client`)

## Overview

Implement `catalyst_terminal.nse_client` using strict RED -> GREEN -> REFACTOR TDD with zero live network access in `pytest` (`httpx.MockTransport` + `tmp_path` + autouse socket blocker in `tests/conftest.py`). Covers validated NSE symbol/URL/timestamp contracts (locale-independent `JAN..DEC` + `SEPT`), symlink-safe TTL + immutable `seq_id`/XML disk caching, pooled cookie-warmed HTTP session with pacing/backoff, unit-validated JSON/CSV parsers (including PIT `Sell`-in-`secAcq`/`secVal`, `pledge_data` whitespace, stale ISIN resilience, `totalCount == 0` pagination), `defusedxml` XBRL extraction with unit-measure verification (`INR`, `INRPerShare`, `pure`) and distinct non-dimensional contexts, and the high-level `NseDisclosuresClient`.

## Architecture Decisions

- **Locale-independent date/timestamp parsing:** Explicit `JAN..DEC` (+ `SEPT`) lookup dictionary maps mixed-case IST strings (`23-Oct-2026`, `03-NOV-2026`, `30-Sept-2026`) deterministically to UTC ISO-8601 on both Windows and Linux.
- **Unit-measure XBRL parsing:** Parse `<unit>` `<measure>` definitions (`iso4217:INR`, `iso4217:INR/xbrli:shares`, `xbrli:pure`) so EPS (`INRPerShare`) and banking ratios (`pure`) are retained accurately while monetary values stay raw INR rupees and untrusted `DebtEquityRatio` stays excluded from curated lookups.
- **Bitemporal safety at ingestion boundary:** Preserve `Original`, `Revision`, `New`, and opt-in `Legacy` rows distinctly; never drop a `Revision` row for null `broadcast_Date` (`BROADCAST` -> `REVISED` -> `CREATION` precedence).
- **Minimal runtime dependencies:** Only `httpx>=0.28.1` and `defusedxml>=0.7.1`; `IST` uses fixed `timezone(timedelta(hours=5, minutes=30))`.

## Task List

### Phase 1: Environment, Fixtures & Test Isolation
- [x] Task 1: Set up `uv` virtual environment, trimmed `2026-12-31` NSE fixtures (`COFORGE` `INDAS`, `FEDERALBNK` `BANKING`), and autouse socket blocker `tests/conftest.py`.

### Phase 2: Contracts, Cache & HTTP Session (TDD)
- [x] Task 2: `contracts.py` — enums, exceptions, `normalize_nse_symbol`, `validate_nsearchives_url` (rejects `.../null`, allows `.xml`/`.pdf`), locale-independent `parse_nse_timestamp_to_utc`, `resolve_filing_availability_utc`, and frozen typed dataclasses.
- [x] Task 3: `cache.py` & `session.py` — symlink-safe `(path, *path.parents)` atomic `DiskResponseCache` (TTL JSON + immutable `seq_id`/URL XBRL cache) and cookie-warmed `NseHttpSession` (`>= 0.35s` pacing, `403` re-warmup, `429`/`5xx` backoff, `10 MB` XML cap).

### Checkpoint: Foundation
- [x] Unit tests green under socket blocker; `ruff`, `mypy --strict`, and `floor_guard.py` clean.

### Phase 3: Parsers, XBRL Extractor & High-Level Client (TDD)
- [x] Task 4: `parsers.py` — strict JSON & index CSV parsers (`integrated-filing-results`, legacy `corporates-financial-results`, `NextApi` quote/status, announcements, board meetings, event calendar, corporate actions, shareholding, pledge whitespace/0%-promoter, SAST Reg 29, PIT `Sell`-in-`secAcq`/`secVal`, Nifty CSVs).
- [x] Task 5: `xbrl.py` — `defusedxml` XBRL parser with taxonomy detection (`INDAS`/`BANKING`/`NBFC`/`INSURANCE`/`GOVERNANCE`/`OTHER`), `<unit>` measure inspection, distinct non-dimensional `(tag, period_start, period_end, instant)` extraction, and `NatureOfReportStandaloneConsolidated`.
- [x] Task 6: `client.py` & package `__init__.py` — `NseDisclosuresClient` composing session + cache + parsers + xbrl (`page=1&size=50`, `totalCount == 0`, `max_pages=20`, `--include-governance` skip, `--include-legacy` null `broadCastDate` filter, `seq_id`/URL cache dedup).

### Checkpoint: Module 1 Complete
- [x] `uv run ruff check src tests scripts` passes cleanly
- [x] `uv run mypy --strict src scripts` passes cleanly
- [x] `python scripts/floor_guard.py` exits `0`
- [x] `uv run pytest --cov=src/catalyst_terminal --cov-branch --cov-report=term-missing` passes (`>= 80%` branch+line coverage, `<= 30s`), baseline coverage recorded in `CONSTRAINTS.md`

## Risks and Mitigations

| Risk | Impact | Mitigation |
|---|---|---|
| Locale `%b` mismatch across Windows/Linux | Med | Explicit `JAN..DEC` (+ `SEPT`) dict lookup with unit tests |
| XBRL EPS or ratio dropped by monetary unit check | High | Resolve `<unit>` `<measure>` composition (`iso4217:INR`, `iso4217:INR/xbrli:shares`, `xbrli:pure`) |
| Live NSE hit accidentally executed in tests | High | Autouse socket blocker in `tests/conftest.py` + AST `floor_guard.py` check |
| Malformed/XXE/oversized archive XML | High | Host allowlist + `10 MB` cap before parsing + `defusedxml.ElementTree.fromstring` |
| `totalCount == 0` infinite pagination loop | Med | Explicit exit on `totalCount == 0`, empty page, `len >= totalCount`, or `max_pages=20` |

---

# Module 2 Plan: `pit-store`

Source spec: [spec/SPEC-pit-store.md](../spec/SPEC-pit-store.md)  
Capability Map Ref: [spec/capability-map.md](../spec/capability-map.md) (`pit-store`)

## Architecture Decisions
- Explicit `isolation_level=None` on `sqlite3.connect` so writes run inside `BEGIN IMMEDIATE` / `COMMIT` and `query_as_of` runs inside `BEGIN DEFERRED` snapshot transactions (clean WAL consistency across tables).
- Unambiguous `json.dumps([...], separators=(",", ":"))` SHA-256 deterministic keys across `board_meetings` (keeps `description`), `event_calendar`, `corporate_actions`, and `pledges`.
- Legacy filings namespaced as `f"legacy::{symbol}::{raw_seq_id}"` while retaining `raw_seq_id` for integer tie-breaking.
- Strict `filing_category = 'financials'` filtering in `query_as_of`, preferring `ParsedXbrlFiling` scope/taxonomy over raw JSON metadata when parsed.
- Order-independent exact pledge linking (`upsert_securities()` backfills `pledges WHERE symbol IS NULL` unambiguously; ambiguous names stay `NULL`).

## Tasks
- [x] Task M2-1: TDD `pit_store/schema.py` — `SCHEMA_VERSION`, idempotent DDL/indexes, PRAGMAs, `PitStoreValidationError`, UTC ISO & finite-numeric validators (`bool`/`NaN`/`Inf` rejected), JSON-encoded SHA-256 key builder.
- [x] Task M2-2: TDD `pit_store/queries.py` & `pit_store/store.py` & `pit_store/__init__.py` — atomic upserts, ISIN alias history, order-independent pledge linking, `query_as_of` (`BEGIN DEFERRED`, `COALESCE(exchange_diss_ts_utc, announcement_ts_utc)`, `(broadcast_ts_utc DESC, shp_date DESC)`), `get_filing_history`, `list_archived_seq_ids`, `list_upcoming_board_meetings`.
- [x] Checkpoint: `ruff`, `mypy --strict`, `floor_guard.py`, `pytest --cov-branch` (`>= 80%` diff, baseline `>= 89.35%` preserved).

---

# Module 3 Plan: `forensics-engine`

Source spec: [spec/SPEC-forensics-engine.md](../spec/SPEC-forensics-engine.md)  
Capability Map Ref: [spec/capability-map.md](../spec/capability-map.md) (`forensics-engine`)

## Architecture Decisions
- Zero `sqlite3`, `httpx`, filesystem I/O, or `datetime.now()` inside `forensics_engine/` so `watchlist-overlay` and `ablation-audit` share 1:1 deterministic parity.
- `UNAVAILABLE_Q1_Q3_OMITTED` checks normalized `reporting_quarter` first (Q3 carries ~275d 9M YTD spans!), falling back to `duration_days <= 95` only when `reporting_quarter` is blank.
- `cash_flow_accrual_ratio` requires `Assets_open` strictly in `[period_start - 3d, period_start]` and annualizes `raw_accrual * (365.0 / duration_days)` so `6M H1` and `12M FY` compare honestly on the `+0.05` / `+0.10` annual scale.
- Flow span precedence: `CFO/PAT` & `accrual` pick cumulative span matching `CFO`; `dso_days`, `interest_coverage`, and `ReturnOnAssets` prefer standalone quarter `<= 95d` (else cumulative) with `abs(delta_days) <= 5` required for prior-period deltas.
- Conservative loss-trade tax floor: `tax_inr = max(0.0, gross_pnl) * tax_rate`.

## Tasks
- [x] Task M3-1: TDD `contracts.py` & `sector.py` — enums, validated `ForensicsThresholds` / `CostModel`, `BarAlignment`, dual taxonomy+industry `classify_sector_regime`.
- [x] Task M3-2: TDD `quality.py` & `governance.py` & `events.py` & `scorer.py` & `__init__.py` — full duration-matched quality metrics, `SECTOR_EXEMPT_*`, pledge/PIT/SAST/revision flags, board-meeting countdown, material announcement regexes, `15:30 IST` bar aligner, `estimate_net_equity_pnl`, and pure `evaluate_company_snapshot`.
- [x] Checkpoint: `ruff`, `mypy --strict`, `floor_guard.py`, `pytest --cov-branch` (`>= 80%` diff, baseline `>= 89.46%` preserved).

---

# Module 4 Plan: `watchlist-overlay`

Source spec: [spec/SPEC-watchlist-overlay.md](../spec/SPEC-watchlist-overlay.md)  
Capability Map Ref: [spec/capability-map.md](../spec/capability-map.md) (`watchlist-overlay`)

## Architecture Decisions
- Clean public boundary extensions first: `PitStore.get_prior_pledge` + `PitStore.count_recent_revisions` (zero `store._conn` poking from `watchlist_overlay`) and `NseDisclosuresClient.fetch_integrated_filings(..., skip_xbrl_seq_ids=None)`.
- `forge_loader.py` enforces symlink-free `.csv`-only access, `^\d{4}-\d{2}-\d{2}-(seed|rotation)\.csv$` naming, `#` comment stripping, `&`/`-` ticker preservation, and `remaining <= 0.02` SELL clearing (matching 2-decimal log rounding).
- `sync.py` runs strictly sequentially (`<= 1` worker) with non-fatal batch `index_csv` / `pledge:all` / `event_calendar` calls, `skip_xbrl_seq_ids` dedup, `SYNC_ERROR` for core failures, and `PARTIAL_ERROR` for optional enrichment failures.
- `overlay.py` emits `RISK`/`WATCH`-only `TriageManifest` (`max_items: int | None = None`), paired with `docs/bigdata-workflow.md` (`Bigdata.com` interactive-only boundary).

## Tasks
- [x] Task M4-1: TDD `PitStore.get_prior_pledge`, `PitStore.count_recent_revisions`, and `NseDisclosuresClient.fetch_integrated_filings(skip_xbrl_seq_ids=...)`.
- [x] Task M4-2: TDD `watchlist_overlay/` (`contracts.py`, `forge_loader.py`, `sync.py`, `overlay.py`, `__init__.py`) + `docs/bigdata-workflow.md`.
- [x] Checkpoint: `ruff`, `mypy --strict`, `floor_guard.py`, `pytest --cov-branch` (`>= 80%` diff, baseline `>= 89.98%` preserved).


---

# Module 5 Plan: `ablation-audit`

Source spec: [spec/SPEC-ablation-audit.md](../spec/SPEC-ablation-audit.md)  
Capability Map Ref: [spec/capability-map.md](../spec/capability-map.md) (`ablation-audit`)

## Architecture Decisions
- Clean `PitStore` boundary extension first: `list_financial_filings(symbols, *, start_utc, end_utc)` backed by `select_financial_filings_in_window` in `pit_store/queries.py` so `ablation_audit/runner.py` stays strictly off `store._conn`.
- Pure stdlib math/stats/CSV/RNG (`random.Random(seed)`) — zero new dependencies (`numpy`/`scipy`/`pandas`), zero `.fillna(`, zero MCP/HTTP imports.
- Strict anti-HARKing lock: `run_preregistered_ablation` enforces `thresholds == DEFAULT_THRESHOLDS`, hashes `DEFAULT_THRESHOLDS`, and defaults to `HYPOTHESIS_REJECTED` unless `p_adj < 0.05` AND net after-tax Sharpe/DD improves vs `B0`.
- Sparse OHLCV + honest halt handling: requires valid `OhlcvBar` on `signal_date` for eligibility; carries last traded `Close` across mid-month halts while tracking `stale_valuation_days`; blocks trades if `T+1 Open` is missing; defaults `allow_fractional_shares=False`.
- Weighting separation: `H1`/`H2`/`H4` equal-weight surviving eligible stocks; `H3`/`H5` reserve `1 / len(post_exclusion_targets)` slots holding `PRE_EARNINGS_BINARY_RISK`-deferred unheld slots in `0.0%` cash until post-result `actionable_entry_date` `Open`.
- Event study dedups `(symbol, period_end, release_date_ist, revision_type)` preferring `CONSOLIDATED` and anchors reaction `T+0..T+5` to `Close` of the session strictly preceding `event_reaction_date`.

## Tasks
- [x] Task M5-1: TDD `PitStore.list_financial_filings` boundary helper (`pit_store/queries.py`, `pit_store/store.py`, `tests/test_pit_store.py`).
- [x] Task M5-2: TDD `ablation_audit/contracts.py`, `ohlcv.py`, and `statistics.py`.
- [x] Task M5-3: TDD `ablation_audit/portfolio.py`.
- [x] Task M5-4: TDD `ablation_audit/runner.py` and `__init__.py` (incl. AST ban on `mcp`/`bigdata`/`httpx`/`requests`/`urllib`/`openai`/`anthropic`).
- [x] Checkpoint: `ruff`, `mypy --strict`, `floor_guard.py`, `pytest --cov-branch` (`>= 80%` diff, baseline `>= 90.25%` preserved, `<= 30s`).


---

# Module 6 Plan: `reporter-cli`

Source spec: [spec/SPEC-reporter-cli.md](../spec/SPEC-reporter-cli.md)  
Capability Map Ref: [spec/capability-map.md](../spec/capability-map.md) (`reporter-cli`)

## Architecture Decisions
- `reporter_cli/__init__.py` stays docstring-only + minimal 2-line `__main__.py` launcher into `cli.main()` so `python -W error::RuntimeWarning -m catalyst_terminal.reporter_cli --help` emits zero `runpy` pre-import warnings.
- `io_safety.py` performs symlink checks on `(path, *path.parents)` strictly *before* calling `mkdir(parents=True, exist_ok=True)`, writes atomically via `NamedTemporaryFile` + `os.replace`, neutralizes CSV formulas (`=`, `+`, `-`, `@`, `\t`, `\r`), strips ANSI CSI/OSC/lone ESC/C0/C1 control chars, escapes HTML via `html.escape(..., quote=True)`, and enforces `allow_nan=False` JSON.
- Offline `--universe {forge,symbols,index-csv}` with `--index-csv PATH` reuses `nse_client.parsers.parse_index_constituents_csv` without HTTP or `store._conn`.
- `--as-of` strictly requires timezone-aware ISO-8601 (`astimezone(UTC)`), raising `CliValidationError` (exit `2`) on naive strings.
- `sync` returns `0` (core OK, including prominently bannered `PARTIAL_ERROR`), `1` (any `SYNC_ERROR`), or `2` (validation/I/O/store error).

## Tasks
- [x] Task M6-1: TDD `reporter_cli/io_safety.py` and `reporter_cli/renderers.py`.
- [x] Task M6-2: TDD `reporter_cli/cli.py`, `__main__.py`, and docstring-only `__init__.py` (incl. `runpy -W error::RuntimeWarning` subprocess check + AST ban on `_conn`/`sqlite3`/`mcp`/`bigdata`/`openai`/`anthropic`).
- [x] Checkpoint: `ruff`, `mypy --strict`, `floor_guard.py`, `python -W error::RuntimeWarning -m catalyst_terminal.reporter_cli --help`, `pytest --cov-branch` (`>= 80%` diff, baseline `>= 90.25%` preserved, `<= 30s`).


---

# V1.1 Live-Hardening Plan

Source spec: [spec/SPEC-v1_1-live-hardening.md](../spec/SPEC-v1_1-live-hardening.md)

## Tasks
- [x] Task V1.1-1: TDD `nse_client/session.py` (`_warm_origin` wraps `httpx.HTTPError` → `NseFetchError`) and `nse_client/client.py` (per-filing `try/except (ExternalPayloadError, NseFetchError)` leaves valid XBRLs intact and failed `seq_id` unarchived for retry).
- [x] Task V1.1-2: TDD `forensics_engine/events.py` (authority + enforcement `REGULATORY_OR_TAX_NOTICE` + 6-token boilerplate exclusion), `forensics_engine/quality.py` (directional `CONSOL_STANDALONE_CFO_DIVERGENCE` keeping opposite-sign `RISK` and restricting same-sign `WATCH` to `gap < 0`), and `forensics_engine/scorer.py` (`INFO: NO_NSE_FILINGS_AVAILABLE` when `not snapshot.filings`; `ForensicsThresholds` untouched).
- [x] Task V1.1-3: TDD `reporter_cli/cli.py` (`--metadata-index {none,midcap150,nifty500}`, defaulting `midcap150` on `--universe forge` / `none` on `--universe symbols`, single fetch before `sync_cohort` bulk pledges, non-fatal `batch_warnings` on index fetch error).
- [x] Checkpoint: `ruff`, `mypy --strict`, `floor_guard.py`, `runpy -W error::RuntimeWarning`, `pytest --cov-branch` (`>= 90.30%` within tolerance), commit on `main`, re-run live Forge-30 `sync` + `overlay` + `triage`.


---

# V1.2 Event-Study Bucketing & Scale Plan

Source spec: [spec/SPEC-v1_2-event-and-scale.md](../spec/SPEC-v1_2-event-and-scale.md)

## Tasks
- [x] Task V1.2-1: TDD clean Event Study bucketing (`ablation_audit/runner.py`) excluding `PRE_EARNINGS_BINARY_RISK` / `PRE_EARNINGS_UPCOMING` from post-release bucket classification while preserving `flag_codes` and untouched `H3`/`H5` deferral.
- [x] Task V1.2-2: TDD 6 additive SQLite composite read indexes (`pit_store/schema.py`, keeping `SCHEMA_VERSION = "1"`) + `EXPLAIN QUERY PLAN` test confirming `USING INDEX` on `announcements`.
- [x] Task V1.2-3: TDD `NseHttpSession.reset_session()` (`nse_client/session.py`) + `sync_cohort(..., session_rotate_every=20)` (`watchlist_overlay/sync.py`) clearing owned/injected cookies under `self._lock` without closing injected clients.
- [x] Task V1.2-4: TDD `--initial-capital` CLI option on `catalyst ablation` (`reporter_cli/cli.py`).
- [x] Checkpoint: `ruff`, `mypy --strict`, `floor_guard.py`, `runpy -W error::RuntimeWarning`, `pytest --cov-branch`, commit V1.2 on `main`, re-run `catalyst ablation` at `₹10L` and `₹1 Cr` on `data/live/catalyst_pit.db`.
# Spec Delta: V1.2 Event-Study Bucketing & Scale (`SPEC-v1_2-event-and-scale`)

**Parent Specs:** [SPEC-pit-store.md](SPEC-pit-store.md), [SPEC-nse-client.md](SPEC-nse-client.md), [SPEC-watchlist-overlay.md](SPEC-watchlist-overlay.md), [SPEC-ablation-audit.md](SPEC-ablation-audit.md), [SPEC-reporter-cli.md](SPEC-reporter-cli.md)  
**Baseline Commit:** `d92a560` (`main`, `135 passed`, `90.47%` branch+line coverage)  
**Status:** Approved (`2027-01-01`; both Open Questions confirmed)

## Objective

Eliminate the two measurement distortions and the two operational scale bottlenecks surfaced by the full **150-stock NIFTY Midcap 150** empirical ablation run (`2026-12-31`, `HYPOTHESIS_REJECTED` across `H1..H5`):
1. Same-day `PRE_EARNINGS_BINARY_RISK` (`days_away == 0`) dumping `85.0%` (`983 / 1,157`) of filing-release snapshots into the Event Study `RISK` bucket.
2. Unindexed `announcements` (`141,457` rows) causing `42.6 ms` full-table scans × `~8,000` calls (`5m 33s` ablation runtime).
3. Single Akamai session tarpitting around `~35` consecutive symbols during full `midcap150` / `nifty500` syncs.
4. Fixed `₹10L` `initial_capital_inr` leaving `~17.2%` idle cash across `~141` integer-share Midcap slots (`~₹7k/slot` skipping `MRF`/`PAGEIND`/`SHREECEM`).

**Zero behavioral changes to `forensics_engine`, `DEFAULT_THRESHOLDS`, or monthly `H3`/`H5` rebalance logic.**

## Current Behavior → New Behavior

### 1. Clean Event Study Bucketing (`ablation_audit/runner.py`)
- **Current:** `_run_event_study` buckets every filing release using all `report.flags`. On release day (`as_of_utc = filing.effective_available_at_utc`), `meeting_date == release_date` triggers `PRE_EARNINGS_BINARY_RISK` (`days_away == 0 < 7`), contaminating `1,004 / 1,157` events as `RISK`.
- **New:** Define `_EVENT_STUDY_IGNORED_CALENDAR_CODES = frozenset({"PRE_EARNINGS_BINARY_RISK", "PRE_EARNINGS_UPCOMING"})`. Inside `_run_event_study` only (leaving `forensics_engine` and monthly `H3`/`H5` rebalance logic completely untouched):
  - Evaluate `bucket_flags = tuple(f for f in report.flags if f.code not in _EVENT_STUDY_IGNORED_CALENDAR_CODES)`.
  - Assign `severity_bucket` (`"RISK"` / `"WATCH"` / `"CLEAN_INFO"`) strictly from `bucket_flags`.
  - Keep `EventStudyObservation.flag_codes` preserving the full `tuple(f.code for f in report.flags)` for transparent auditability (zero hidden information loss).
  - Add TDD regression test verifying a same-day earnings release with `board_meeting == release_date` and zero accounting/governance flags lands in `CLEAN_INFO`.

### 2. SQLite Composite Read Indexes (`pit_store/schema.py`)
- **Current:** Only `filings` and `pledges` carry lookup indexes; `announcements` (`141,457` rows), `board_meetings`, `corporate_actions`, `sast_filings`, and `pit_insiders` perform full-table scans on every `query_as_of` call (`~42.6 ms` each).
- **New:** Add additive, idempotent `CREATE INDEX IF NOT EXISTS` statements inside `_DDL_STATEMENTS`:
  - `idx_announcements_lookup ON announcements (symbol, COALESCE(exchange_diss_ts_utc, announcement_ts_utc), seq_id)`
  - `idx_board_meetings_lookup ON board_meetings (symbol, announced_ts_utc, meeting_date)`
  - `idx_corporate_actions_lookup ON corporate_actions (symbol, broadcast_ts_utc, ex_date)`
  - `idx_sast_lookup ON sast_filings (symbol, reported_ts_utc, application_no)`
  - `idx_pit_insiders_lookup ON pit_insiders (symbol, reported_ts_utc, did)`
- **Schema compatibility:** Keep `SCHEMA_VERSION = "1"` (purely additive non-breaking indexes — zero table/column changes; existing V1 `data/live/catalyst_pit.db` automatically receives the indexes on next `PitStore(...)` open without manual migration!). *(Open Question #1)*

### 3. Polite Periodic Session Rotation (`nse_client/session.py`, `watchlist_overlay/sync.py`)
- **Current:** `sync_cohort` keeps one pooled `httpx.Client` cookie jar for all `150`–`500` symbols, triggering NSE Akamai `ReadTimeout` tarpits around symbol `#35`.
- **New:**
  - Add `NseHttpSession.reset_session() -> None`: clears `self._warmed_origins`; closes & clears `self._owned_client` (if owned), or calls `self._http_client.cookies.clear()` (if injected — **never** closes an injected client!). Next request re-warms cleanly.
  - Add optional `session_rotate_every: int | None = 20` on `sync_cohort(...)` (validates positive non-bool int if non-`None`); before processing symbol index `i` where `i > 0 and i % session_rotate_every == 0`, calls `client.session.reset_session()`.
  - Offline TDD test uses `MockTransport` with `session_rotate_every=2` across `5` symbols and verifies warmup hits occur at symbols `0`, `2`, and `4` (3 warmups total, injected client remains open!).

### 4. `--initial-capital` Flag on `catalyst ablation` (`reporter_cli/cli.py`)
- **Current:** `catalyst ablation` hard-codes `ExecutionFrictionConfig()` default `₹1,000,000` (`~₹7k/slot` across `~141` stocks, causing `~17.2%` idle cash under integer shares).
- **New:** Add `--initial-capital FLOAT` to `catalyst ablation` (default `ExecutionFrictionConfig().initial_capital_inr`), constructing `ExecutionFrictionConfig(initial_capital_inr=float(args.initial_capital))` so positive-finite validation and `cash_yield_annual = 0.0` invariant stay enforced automatically.

## Success Criteria

1. Same-day earnings release with `meeting_date == release_date` and zero accounting/governance flags lands in `CLEAN_INFO` in Event Study while `H3`/`H5` monthly deferral still fires identically.
2. Opening an existing V1 DB containing `announcements`/`sast_filings`/`pit_insiders`/`board_meetings`/`corporate_actions` creates all 5 indexes idempotently; `EXPLAIN QUERY PLAN` confirms `SEARCH ... USING INDEX` instead of `SCAN` on `announcements`.
3. `sync_cohort(..., session_rotate_every=2)` resets cookie jar + re-warms cleanly at symbols `0, 2, 4` without closing injected `httpx.Client`s.
4. `catalyst ablation --initial-capital 10000000` succeeds and `--initial-capital 0` / `-1` / `nan` exits `2`.
5. All offline gates pass (`ruff`, `mypy --strict`, `floor_guard.py`, `runpy -W error::RuntimeWarning`, `pytest --cov-branch` `>= 90.47%` within tolerance), committed cleanly on `main` (checking off remaining `tasks/todo.md` boxes).
6. Re-running `catalyst ablation` on already-synced `data/live/catalyst_pit.db` finishes **dramatically faster** than `5m 33s` and reports clean non-calendar Event Study buckets at both `₹10L` (apples-to-apples) and `₹1 Cr` (full integer-share Midcap 150 comparison).

## Boundaries (Deltas Only)

- **Always:** Keep `DEFAULT_THRESHOLDS`, `forensics_engine`, and `cash_yield_annual = 0.0` completely untouched; keep `pytest` 100% offline.
- **Ask first:** Changing `H0..H5` rebalance logic, adding `numpy`/`pandas`, or re-syncing live NSE data.
- **Never:** Alter historical `ablation` thresholds post-hoc to chase `p_adj < 0.05` (HARKing); commit `data/live/` or `data/cache/`.

## Open Questions

*(None remaining — `SCHEMA_VERSION = "1"` with 6 additive indexes including `idx_shareholding_lookup` and `session_rotate_every = 20` default confirmed 2027-01-01.)*

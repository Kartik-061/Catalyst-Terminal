# Spec Delta: V1.3 Deep-Audit Hardening (`SPEC-v1_3-hardening`)

**Parent Specs:** [SPEC-nse-client.md](SPEC-nse-client.md), [SPEC-pit-store.md](SPEC-pit-store.md), [SPEC-forensics-engine.md](SPEC-forensics-engine.md), [SPEC-watchlist-overlay.md](SPEC-watchlist-overlay.md), [SPEC-ablation-audit.md](SPEC-ablation-audit.md), [SPEC-reporter-cli.md](SPEC-reporter-cli.md)  
**Baseline Commit:** `82c7c0d` (`main`, `140 passed`, `90.53%` branch+line coverage)  
**Status:** Approved (`2027-01-01`; F-M9, A-M4, and hosted-scan decisions locked)

## Objective

Remediate all **3 CRITICAL**, **25 MAJOR**, and selected high-signal **MINOR** correctness/safety bugs verified in the read-only deep audit at `82c7c0d`, via strict TDD (`RED -> GREEN`), **without** modifying `CONSTRAINTS.md`, sibling repos, or calling paid/unquoted CodeRabbit Deep Scan APIs.

---

## Locked Spec-Level Decisions

### 1. F-M9 — `CONSOLIDATED` vs `STANDALONE` Freshness (`overlay.py`, `runner.py`, `quality.py`)
- **Rule:**
  - Keep `CONSOLIDATED` primary whenever `latest_consol_period_end >= latest_standalone_period_end` (or when only `CONSOLIDATED` filings exist).
  - If `latest_standalone_period_end > latest_consol_period_end` (e.g., subsidiary divestment or Standalone released before Consolidated), score `STANDALONE` as primary (tagged `"STANDALONE_NEWER_THAN_CONSOL"` in `consolidation_scope_used` so stale Consolidated never masks newer Standalone results!).
  - In `CONSOL_STANDALONE_CFO_DIVERGENCE` (`quality.py`), compare **matching `period_end`** across `CONSOLIDATED` and `STANDALONE` filings (`sa_f.period_end == c_f.period_end` and `sa_f.consolidation_scope == ConsolidationScope.STANDALONE`). Skip mismatching periods cleanly.

### 2. A-M4 — `H3` & `H5` Deferral Trigger and Post-Earnings Re-Screening (`runner.py`)
- **`_find_next_post_result_entry`:**
  - Accept an optional `nearest_meeting_date: date | None` parameter (from the upcoming board meeting triggering `PRE_EARNINGS_BINARY_RISK`).
  - Disallow early entry triggered by unrelated prior-quarter `REVISION` filings arriving before the board meeting (`filing.revision_type == REVISION` and `align.event_reaction_date < nearest_meeting_date`, or `filing.period_end` not strictly newer than latest known `period_end` prior to `as_of_utc`).
  - Require the deferred release to align on/after the upcoming meeting window (`align.event_reaction_date >= nearest_meeting_date`) unless a fresh `ORIGINAL` / `NEW` financial filing for a strictly newer `period_end` lands first.
- **`H5_FULL_OVERLAY` post-earnings re-screening:**
  - Before committing any `DeferredEntry` in `H5_FULL_OVERLAY`, re-evaluate `_is_h1_excluded` and `_is_h2_excluded` using `store.query_as_of(sym, trigger_eff_utc, ...)` (matching the `F-M9` freshness scope selection!).
  - If the newly released filing triggers any `H1` or `H2` exclusion, **do not schedule the `DeferredEntry`** (never buy into a newly flagged post-earnings `RISK` stock).

### 3. `CONSTRAINTS.md` & Intentional Spec Preservation
- Leave `CONSTRAINTS.md` completely untouched (`scripts/floor_guard.py --base HEAD~1` must remain `clean`).
- Preserve intentional one-sided `Borrowings*` behavior (`SPEC-forensics-engine.md` / existing regression test in `test_forensics_engine.py`).
- Do **not** launch hosted `start_security_scans`; keep the repository Private on GitHub pending CI verification.

---

## Fix Inventory (TDD Slices)

### Slice 1 — `scripts/floor_guard.py` (`C3`, `A-M8`, Minor Guard Fixes) + `tests/test_floor_guard.py`
- `C3`: Catch `from lxml import etree`; check AST line-range overlap `node.lineno..node.end_lineno`; catch `getattr(obj, "fillna")`, `importlib.import_module("xml.etree...")`, aliased `httpx`/`requests`/`urllib.request`/`socket`, `socket.socket`, `urllib3`/`aiohttp`, and `httpx.Client(transport=None)`.
- `A-M8`: Extend `FORBIDDEN_FILENAME_PATTERNS` to `-(wal|shm|journal)` suffixes; add `re.IGNORECASE` to suppression patterns and `# mypy: disable-error-code`.
- Minor: Multi-`pass` except body (`all(pass|...)`), `from pytest import skip` / `from unittest import skip` / pytest alias marks, `--no-renames` and `--end-of-options` on `git diff`.

### Slice 2 — `nse_client` (`N-M1`, `N-M2`, `N-M6`, `N-M7`, `N-M8`, `F-M8` XBRL side, Minors)
- `N-M1` (`session.py`): Use `client.stream("GET", ...)` with incremental `iter_bytes()` byte cap (`max_xbrl_bytes` for XBRL; `16 MB` text cap for `get_text()`); malformed `Content-Length` fails safe (does not coerce silently to skip checks).
- `N-M2` (`client.py`): Validate/parse JSON or CSV before `cache.put_text(...)` so HTTP `200` Akamai error HTML never poisons the cache.
- `N-M6` (`parsers.py`): Accept `"REVISED"` (plus `Y/YES/TRUE/1`) and `revisedStatus` in `parse_shareholding_master()`.
- `N-M7` (`parsers.py`): Catch `ExternalPayloadError` on `broadCastDate` in `parse_legacy_financial_results()`, dropping row and incrementing `dropped`.
- `N-M8` (`contracts.py`): Reject control chars (`ord < 32` or `127`), `unquote` segments before `.`/`..`/`/` checks, and reject `"-"` / `"na"` / `"n/a"` placeholder tails in `validate_nsearchives_url()`.
- `F-M8` (`xbrl.py`): Drop/reject reversed `start_date > end_date` contexts.
- Minors: `cache.py` wrap timestamp subtraction, tzinfo check, `read_bytes()`, and UTF-8 decode inside `try/except`; `client.py` deduplicate `seq_id` across paginated pages & isolate `NseValidationError` per XBRL; `xbrl.py` resolve unit QName prefixes via namespace bindings; `parsers.py` expose `pct_sold` (`totSaleShare`) on `SastRecord`; `contracts.py` reject naive datetime in `format_utc_iso()`.

### Slice 3 — `pit_store` (`N-M3`, `N-M4`, `N-M5`, Minors)
- `N-M3` (`store.py`): Reject/guard `xbrl_facts` insertion when existing `filings.raw_sha256` differs from `parsed.raw_sha256` (`PitStoreValidationError`).
- `N-M4` (`store.py`, `schema.py`): Add `symbol_source` column (idempotently via additive `ALTER TABLE` if absent on V1 DB) distinguishing `'EXPLICIT'` vs `'NAME_BACKFILL'` so `_backfill_pledges()` never wipes explicit upstream symbols.
- `N-M5` (`store.py`): Include `r.company_name` (and explicit `symbol`/`isin`) in `pledge_key` while keeping bulk-row backfill idempotent on exact company match.
- Minors: Preserve `CONSOLIDATED`/`GOVERNANCE` when upgrade has `UNKNOWN`/`OTHER` and `COALESCE` nullable filing metadata (`effective_available_at_utc`, `broadcast_ts_utc`, `revised_ts_utc`, `creation_ts_utc`, `xbrl_url`, `pdf_url`, `revision_remark`); monotonic `MIN`/`MAX` timestamps & source preservation in `_record_isin_alias()` (do not let cached `index_csv` demote fresher `quote_meta` ISIN); safe `if self._conn.in_transaction: ROLLBACK` catching `BaseException` on rollback helper; `corporate_actions` `COALESCE` backfill of `broadcast_ts_utc`; `sast_filings.pct_sold` additive column; `validate_db_path()` checks `-wal`/`-shm` and NTFS junctions; `select_prior_pledge` orders by `shp_date DESC, broadcast_ts_utc DESC` and requires strictly older `shp_date < latest.shp_date`; `queries._parse_opt_iso_dt` rejects naive strings.

### Slice 4 — `forensics_engine` (`F-M1`, `F-M2`, `F-M7`, `F-M8`, `F-M9` divergence, Minors)
- `F-M1` (`events.py`): Replace case-insensitive `\bit\b` with `(?-i:\bIT\b)` or qualified `it\s+(?:act|dept|department|notice|order|raid|search|survey)\b`; allow explicit enforcement actions (`show cause`, `scn`, `adjudication`, `penalty`, `fine`, `demand order`, `prosecution`, `restrain`, `freeze`, `search and seizure`, `raid`) to override `_REG_BOILERPLATE_RE`.
- `F-M2` (`events.py`): Replace unbounded `.*` with bounded `.{0,120}` + `re.DOTALL` (eliminating $O(n^2)$ backtracking and newline misses); add negation guards (`no default`, `no downgrade`, `no fine`) and role proximity for `AUDITOR_RESIGNATION`.
- `F-M7` (`events.py`, `governance.py`, `quality.py`, `scorer.py`): Fail closed when `bm.announced_ts_utc is None`; filter pledges on `broadcast_ts_utc is not None and <= as_of_utc` (+ matching `symbol`); filter filings on `effective_available_at_utc is not None and <= as_of_utc` (+ matching `symbol`); enforce finite non-bool numeric checks inside pure scorer.
- `F-M8` (`quality.py`): Require `f.duration_days > 0` in `_duration_facts` and `cfo_to_pat`.
- `F-M9` (`quality.py`): Enforce matching `period_end` and `ConsolidationScope.STANDALONE` in `_compute_consol_standalone_cfo_gap`.
- Minors: `sector.py` check `"nbfc"` / `"non-banking"` before `"bank"` and normalize `extra_financial_exempt_symbols`; `quality.py` guard `"first half"` / `"1st half"` from `_Q1_Q3_TOKENS`, match `period_end == primary.period_end` in single-filing pickers, require `prev.period_end < curr.period_end` in `DSO_SPIKE`/`GNPA_RISING`; `governance.py` fix `"Zero promoter holding"` message & dynamic lookback days; `scorer.py` fix `UNKNOWN` scope label & strict `int` `revision_count_180d`; `events.py` normalize tz-aware timestamps `.astimezone(UTC)` and validate `is_ltcg` bool + numeric types.

### Slice 5 — `watchlist_overlay` (`F-M3`, `F-M4`, `F-M5`, `F-M6`, `F-M9`, Minors)
- `F-M3` (`forge_loader.py`): Raise `OverlayValidationError` when `remaining < -_SELL_CLEAR_EPS`.
- `F-M4` (`forge_loader.py`): Check `is_symlink() or is_junction()` over `Path(os.path.abspath(path))`.
- `F-M5` (`forge_loader.py`): Read CSV with `encoding="utf-8-sig"`.
- `F-M6` (`sync.py`): Add `sqlite3.Error` to `_SYNC_ERRORS`.
- `F-M9` (`overlay.py`): Compare `consol_snap.filings[0].period_end` vs `sa_snap.filings[0].period_end`; select `STANDALONE` (`"STANDALONE_NEWER_THAN_CONSOL"`) when strictly newer.
- Minors: Strip `DictReader.fieldnames`, validate `price`/`entry_price`/`date`/ragged rows/`\x00`/containment order in `forge_loader.py`; escape `\` before `|` and strip C1 controls in `_sanitize_md_cell`; validate `now_utc` tz-aware, strict `int` `session_rotate_every` & `max_items`, and pass `byte_size_by_seq_id` where supported.

### Slice 6 — `ablation_audit` (`C1`, `C2`, `A-M1`, `A-M2`, `A-M3`, `A-M4`, `F-M9`, Minors)
- `C1` (`runner.py`): Derive `span_days`, `is_short_window`, and `report.start_date`/`end_date` from actual `trading_dates[0]` / `trading_dates[-1]`.
- `C2` (`statistics.py`): Reject `block_size >= n` (or return `raw_p_value=1.0, p_adj_bonferroni=1.0` with explicit detail — raise `AblationValidationError` when `block_size >= n`? Better: return `raw_p_value=1.0, p_adj_bonferroni=1.0`? Wait — raising `AblationValidationError` catches invalid CLI `--block-size 500`, whereas returning `1.0` prevents crashing short synthetic tests; let's check existing tests first! In `SPEC-v1_3`, enforce `raw_p_value=1.0, p_adj_bonferroni=1.0, detail="BLOCK_SIZE_EXCEEDS_SAMPLE"` when `n >= MIN_BOOTSTRAP_DAYS` and `block_size >= n`, plus reject non-`int` floats for `n_hypotheses`/`block_size`/`n_resamples`).
- `A-M1` (`portfolio.py`): Guard partial micro-trims on estimated net proceeds (`notional - sell_stt - est_tax > cdsl_dp_per_sell_inr`), and cap full-exit fee-insolvency cleanly so `cash_inr >= 0.0` (tracking insolvency/fee-cap explicitly instead of negative cash).
- `A-M2` (`portfolio.py`): Compute `pre_metrics` on `pre_curve` and `aft_metrics` on `aft_curve`.
- `A-M3` (`runner.py`): Emit `None` for `OPEN_TO_T+*` when benchmark lacks `open` (`b_entry.open is None`) instead of mixing stock `open` with benchmark `prev_close`.
- `A-M4` (`runner.py`): Enforce the locked deferral & `H5` post-earnings re-screening rules above.
- `F-M9` (`runner.py`): Reuse the same `CONSOLIDATED` vs `STANDALONE` freshness selection rule.
- Minors: `ohlcv.py` `encoding="utf-8-sig"` + `io.StringIO(text)` `newline=""` + junction check; `portfolio.py` `slip_rate < 1.0`, consecutive `stale_valuation_days` per symbol, remove `+ 1e-12` negative-dust allowance; `runner.py` lookup exact `1.0` multiplier (`stress_results`) rather than assuming index `0`.

### Slice 7 — `reporter_cli` (`A-M5`, `A-M6`, `A-M7`, Minors)
- `A-M5` (`io_safety.py`): Check `is_junction()` across `Path(os.path.abspath(path))`; reject drive-relative paths (`bool(drive) != bool(root)`), `:` after drive prefix, trailing `.` segments, and Windows reserved device stems (`CON`, `PRN`, `AUX`, `NUL`, `COM1..9`, `LPT1..9`).
- `A-M6` (`io_safety.py`): Open `NamedTemporaryFile` with `newline=""` so CSVs never emit `\r\r\n`.
- `A-M7` (`cli.py`): Catch `sqlite3.Error` in `main()` (exit `2`, sanitized). Validate all CLI flags (`--as-of`, `--initial-capital`, `--max-items`, `--forge-dir`, etc.) strictly **before** creating directories or opening DBs.
- Minors: `io_safety.py` catch `BaseException` + `flush`/`fsync` in `atomic_write_text`, strip Unicode format/bidi chars & C1 CSI/OSC/DCS sequences, guard leading `\n`/`|`/`%` in `csv_safe_cell`; `renderers.py` add `1x/2x/3x` labels with `1x` qualifier on `p_adj`, add Event Study table to `format_ablation_terminal`, and add `SYNC_ERROR`/`PARTIAL_ERROR` summary counts to `render_overlay_html`.

## Verification Gates
- `uv run --no-sync ruff check src tests scripts`
- `uv run --no-sync mypy --strict src scripts`
- `uv run --no-sync python scripts/floor_guard.py --base HEAD~1`
- `uv run --no-sync python -W error::RuntimeWarning -m catalyst_terminal.reporter_cli --help`
- `uv run --no-sync pytest --cov=src/catalyst_terminal --cov-branch --cov-report=term-missing`
- Local offline re-run of `catalyst overlay`, `catalyst triage` (Forge-30 read-only), and `catalyst ablation` (`₹10L` & `₹1 Cr`) against cached `data/live/catalyst_pit.db` and `data/cache/ohlcv`.

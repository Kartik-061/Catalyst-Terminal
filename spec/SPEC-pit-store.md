# Spec: pit-store — V1

**Capability Map Ref:** [capability-map.md](capability-map.md) (`pit-store`)  
**Depends On:** [SPEC-nse-client.md](SPEC-nse-client.md) (`nse-client`)  
**Status:** Approved (`2026-12-31`; Open Questions locked and 5 refinements folded in below)

## Objective

Provide a strictly zero-lookahead, bitemporal **Point-in-Time SQLite (WAL) filing and event store** for `Catalyst-Terminal` so downstream `forensics-engine`, `watchlist-overlay`, and `ablation-audit` modules can query *only* the filings, XBRL facts, announcements, board meetings, corporate actions, shareholding, pledge, SAST Reg 29, and PIT insider disclosures that were actually publicly available on or before any `as_of_utc` timestamp — never leaking future revisions, restatements, or fiscal-period-end values before their exchange broadcast timestamps.

Real-world traps verified live on `2026-12-31` (`COFORGE`, `MARICO`, `FEDERALBNK`) that this schema directly enforces:
1. **`Original` vs `Revision` dual retention:** `COFORGE` Q2 FY27 Consolidated has `Original` (`broadcast_ts_utc = 2026-10-23T16:01:28Z`) AND `Revision` (`seq_id = 208716`, `broadcast_ts_utc = NULL`, `effective_available_at_utc = 2026-11-03T10:35:30Z`, `availability_source = REVISED`). Queries as of `2026-10-24T00:00:00Z` MUST return `Original`; queries as of `2026-11-04T00:00:00Z` MUST return `Revision`.
2. **Explicit `consolidation_scope` indexing:** Live NSE ordering puts `STANDALONE` and `CONSOLIDATED` side-by-side (e.g. `FEDERALBNK`'s newest filing row was `STANDALONE`, while `MARICO`'s was `CONSOLIDATED`). `query_as_of` MUST filter explicitly by `consolidation_scope` (defaulting to `CONSOLIDATED`, with `STANDALONE` queried explicitly — never mixing both in one series).
3. **Stale pre-split ISINs:** Legacy endpoints report `INE591G01017` for `COFORGE` while `NextApi` and XBRL report `INE591G01025`. Primary joins key on normalized NSE `symbol`, and `isin_aliases` records every observed ISIN per symbol with `first_seen_utc` / `last_seen_utc` and `is_current`.
4. **Bulk `pledge:all` name-keyed joins:** Live `pledge_data` (`1,558` rows) omits `symbol`/`isin` and carries inconsistent spacing (`"The Federal Bank  Limited"`). Rows persist `normalized_company_name` (`normalize_company_name`) and resolve `symbol` via exact match against `securities` (`normalized_company_name`) while keeping unmatched rows safely preserved with `symbol = NULL` (never dropped or fuzzy-guessed!).
5. **Dual-column pledge honesty:** `FEDERALBNK` shows `perc_promoter_holding = 1.0`, `perc_promoter_shares_pledged = 0.0`, `perc_total_shares_pledged = 1.93`; `COFORGE` shows `perc_promoter_holding = 0.0`, `perc_promoter_shares_pledged = NULL`, `perc_total_shares_pledged = 3.54`. Both columns remain strictly distinct.
6. **Sector metadata alongside XBRL taxonomy:** `securities.industry` (from `ind_niftymidcap150list.csv` / `ind_nifty500list.csv`) persists alongside `filings.taxonomy` so `forensics-engine` can exempt Banking / NBFC / Insurance / Capital-Markets entities (`SECTOR_EXEMPT_*`) using **both** taxonomy and industry metadata.

## Tech Stack

- **Language:** Python `3.13+` (`from __future__ import annotations`, `mypy --strict`)
- **Storage:** Stdlib `sqlite3` (WAL journal mode, `foreign_keys = ON`, `busy_timeout = 5000`, transactional writes, zero extra dependencies).
- **Dependencies:** Only `catalyst_terminal.nse_client` contracts and Python stdlib (`sqlite3`, `datetime`, `pathlib`, `dataclasses`, `contextlib`, `typing`).

## Commands

*(Executable once Module 2 is implemented.)*

```powershell
# Quality & static floor checks
uv run ruff check src tests scripts
uv run mypy --strict src scripts
python scripts/floor_guard.py

# Offline tests (tmp_path / :memory: only, autouse socket blocker active, <= 30s)
uv run pytest tests/test_pit_store.py --cov=src/catalyst_terminal --cov-branch --cov-report=term-missing
```

## Project Structure

```text
src/catalyst_terminal/
  pit_store/
    __init__.py      # Public exports (PitStore, schema version, query result dataclasses)
    schema.py        # SCHEMA_VERSION, idempotent DDL (tables + indexes), PRAGMA setup
    queries.py       # Pure SQL read helpers (zero-lookahead as-of selection, scope/span filtering)
    store.py         # PitStore context manager: atomic upserts, ISIN alias tracking, bulk pledge linking, query_as_of API
tests/
  test_pit_store.py  # tmp_path / :memory: bitemporal tests (COFORGE Orig vs Rev, scope isolation, ISIN aliases, pledge join, WAL, schema idempotency, symlink refusal)
```

## Public Boundary Contracts

### 1. Path Safety & Connection Lifecycle (`store.py`)
- `PitStore(db_path: Path | str = ":memory:")`:
  - Accepts `":memory:"` or a concrete file path validated via `(path, *path.parents)` symlink check (rejecting empty strings, directories, and ancestor symlinks with `PitStoreValidationError`).
  - Sets `PRAGMA journal_mode=WAL;` (for file DBs), `PRAGMA foreign_keys=ON;`, `PRAGMA busy_timeout=5000;`, `PRAGMA synchronous=NORMAL;`.
  - Runs idempotent `CREATE TABLE IF NOT EXISTS` migrations tracked in `schema_meta(key, value)` (`schema_version = "1"`). Rejects opening a DB whose recorded `schema_version` exceeds the running code's version (fail closed!).
  - Implements `close()`, `__enter__()`, `__exit__()`. All write methods execute inside explicit transactions (`with self._conn:`).

### 2. Core Normalized Schema (`schema.py`)
Every timestamp column stores **canonical UTC ISO-8601 `YYYY-MM-DDTHH:MM:SSZ`** strings (enforced by a strict helper rejecting naive datetimes!). Dates store `YYYY-MM-DD`.

- `schema_meta(key PRIMARY KEY, value NOT NULL)`
- `securities(symbol PRIMARY KEY, company_name NOT NULL, normalized_company_name NOT NULL, industry, series, current_isin, index_names, updated_at_utc NOT NULL)`
- `isin_aliases(symbol NOT NULL, isin NOT NULL, is_current INTEGER NOT NULL, source NOT NULL, first_seen_utc NOT NULL, last_seen_utc NOT NULL, PRIMARY KEY(symbol, isin))`
- `filings(seq_id PRIMARY KEY, raw_seq_id NOT NULL, symbol NOT NULL, company_name NOT NULL, filing_category NOT NULL, revision_type NOT NULL, consolidation_scope NOT NULL, taxonomy NOT NULL, period_start, period_end, board_meeting_approval_date, reporting_quarter, level_of_rounding, audited, broadcast_ts_utc, revised_ts_utc, creation_ts_utc, effective_available_at_utc, availability_source NOT NULL, xbrl_url, pdf_url, raw_sha256, revision_remark, is_legacy INTEGER NOT NULL, ingested_at_utc NOT NULL)`
  - *Immutability & legacy namespacing:* Integrated Filing keys use `seq_id = raw_seq_id`; legacy `--include-legacy` rows are namespaced as `f"legacy::{symbol}::{raw_seq_id}"` so legacy `seqNumber`s never collide with Integrated Filing `seq_Id`s across symbols (**`Original` and `Revision` NEVER overwrite each other**). When `ParsedXbrlFiling` is present for a filing, prefer `parsed.consolidation_scope` (when not `UNKNOWN`) and `parsed.taxonomy` over raw JSON metadata. Re-ingesting the same PK is idempotent and preserves existing `raw_sha256`. Rejects inserting a row whose `effective_available_at_utc` is `None` unless `allow_missing_timestamp=True` (disabled by default).
  - Indexes: `idx_filings_lookup(symbol, filing_category, consolidation_scope, period_end, effective_available_at_utc)`, `idx_filings_avail(symbol, effective_available_at_utc)`.
- `xbrl_facts(seq_id NOT NULL, tag NOT NULL, period_start NOT NULL DEFAULT '', period_end NOT NULL DEFAULT '', instant NOT NULL DEFAULT '', duration_days, unit NOT NULL, decimals, numeric_value REAL, text_value TEXT, PRIMARY KEY(seq_id, tag, period_start, period_end, instant), FOREIGN KEY(seq_id) REFERENCES filings(seq_id))`
  - *Distinct context guarantee:* Preserves 3M (`duration_days=92`), 6M (`duration_days=183`), current instant, and prior-year instant facts distinctly per `seq_id`. Raw INR floats stored verbatim (never rounded or multiplied; `bool`/`NaN`/`Inf` rejected across all tables).
- `xbrl_archive_registry(seq_id PRIMARY KEY, xbrl_url NOT NULL, raw_sha256 NOT NULL, byte_size INTEGER, downloaded_at_utc NOT NULL)` — tracks already-persisted XBRL payloads for `sync` skip/audit queries.
- `announcements(seq_id PRIMARY KEY, symbol NOT NULL, isin, company_name NOT NULL, desc NOT NULL, text NOT NULL, announcement_ts_utc, exchange_diss_ts_utc, attachment_url, has_xbrl INTEGER NOT NULL)`
- `board_meetings(meeting_key PRIMARY KEY, symbol NOT NULL, isin, company_name NOT NULL, meeting_date, purpose NOT NULL, description NOT NULL, announced_ts_utc, attachment_url)` — deterministic SHA-256 over `json.dumps([symbol, meeting_date, purpose, description, announced_ts_utc], separators=(",", ":"))` (preserves amendments/addenda as distinct rows).
- `event_calendar(event_key PRIMARY KEY, symbol NOT NULL, company_name NOT NULL, purpose NOT NULL, description NOT NULL, event_date, fetched_at_utc NOT NULL)` — deterministic SHA-256 over `json.dumps([symbol, event_date, purpose, description], separators=(",", ":"))`.
- `corporate_actions(action_key PRIMARY KEY, symbol NOT NULL, isin, company_name NOT NULL, subject NOT NULL, ex_date, record_date, face_value, broadcast_ts_utc)` — deterministic SHA-256 over `json.dumps([symbol, ex_date, record_date, subject], separators=(",", ":"))`.
- `shareholding(record_id PRIMARY KEY, symbol NOT NULL, isin, period_end, promoter_pct, public_pct, employee_trusts_pct, revised_data INTEGER NOT NULL, broadcast_ts_utc, xbrl_url)`
- `pledges(pledge_key PRIMARY KEY, symbol, isin, company_name NOT NULL, normalized_company_name NOT NULL, shp_date, broadcast_ts_utc, tot_issued_shares, tot_promoter_holding, perc_promoter_holding, perc_promoter_shares_pledged, num_shares_pledged, perc_total_shares_pledged)` — deterministic SHA-256 over `json.dumps([normalized_company_name, shp_date, broadcast_ts_utc], separators=(",", ":"))`. `symbol`/`isin` linked strictly on **unambiguous exact** `normalized_company_name` match against `securities` (ambiguity across 2+ symbols leaves `symbol = NULL` and records a warning; `upsert_securities()` also backfills previously unmatched `pledges WHERE symbol IS NULL` for order-independence!).
- `sast_filings(application_no PRIMARY KEY, symbol NOT NULL, acquirer_name NOT NULL, promoter_type NOT NULL, acq_sale_type NOT NULL, acquisition_mode NOT NULL, reg_type NOT NULL, shares_acquired, shares_sold, pct_acquired, pct_after, reported_ts_utc)`
- `pit_insiders(did PRIMARY KEY, symbol NOT NULL, acquirer_name NOT NULL, person_category NOT NULL, transaction_type NOT NULL, normalized_side NOT NULL, normalized_qty, normalized_value_inr, acq_from_date, acq_to_date, reported_ts_utc, xbrl_url)`

### 3. Zero-Lookahead Point-in-Time Query API (`store.py`, `queries.py`)
- `upsert_securities(...)`, `upsert_quote_metadata(...)` (marks `current_isin` authoritative and flips prior aliases `is_current=0`), `ingest_integrated_batch(batch, ingested_at_utc=...)` (atomically writes filings + facts + archive registry + ISIN aliases + optional legacy rows), `upsert_announcements(...)`, `upsert_board_meetings(...)`, `upsert_event_calendar(...)`, `upsert_corporate_actions(...)`, `upsert_shareholding(...)`, `upsert_pledges(...)` (resolving exact unique `normalized_company_name` against `securities`, returning `(inserted_or_updated, unmatched_count, ambiguous_names)`), `upsert_sast(...)`, `upsert_pit_insiders(...)`.
- **`query_as_of(symbol: str, as_of_utc: datetime, *, consolidation_scope: ConsolidationScope = ConsolidationScope.CONSOLIDATED, include_legacy: bool = True) -> AsOfSnapshot`**:
  - Executes inside an explicit **`BEGIN DEFERRED`** read snapshot transaction (`isolation_level=None`) so concurrent WAL writers never tear across tables.
  - Strictly enforces timezone-aware `as_of_utc` (raises `PitStoreValidationError` on naive datetime).
  - Filters **every** table by timestamp `<= format_utc_iso(as_of_utc)` (excluding `NULL` timestamps!):
    - `announcements`: `COALESCE(exchange_diss_ts_utc, announcement_ts_utc) <= as_of_iso`
    - `latest_pledge`: `broadcast_ts_utc <= as_of_iso` ordered by `(broadcast_ts_utc DESC, shp_date DESC)`
    - `filings`: strictly filters **`filing_category = 'financials'`** (so Governance filings never shadow financial results!) and `consolidation_scope = ?`.
  - For each `period_end`, selects the **single latest revision available as of `as_of_utc`** using locked tie-breaking:
    `ORDER BY effective_available_at_utc DESC, CASE revision_type WHEN 'REVISION' THEN 3 WHEN 'ORIGINAL' THEN 2 WHEN 'NEW' THEN 1 WHEN 'LEGACY' THEN 0 ELSE -1 END DESC, CASE WHEN raw_seq_id GLOB '[0-9]*' AND raw_seq_id NOT GLOB '*[^0-9]*' THEN CAST(raw_seq_id AS INTEGER) ELSE -1 END DESC, seq_id DESC`.
  - Returns frozen `AsOfSnapshot(symbol, as_of_utc, consolidation_scope, security, filings: tuple[StoredFiling, ...], latest_pledge, latest_shareholding, announcements, board_meetings, corporate_actions, sast_filings, pit_insiders)` — where each `StoredFiling` carries its exact `facts: tuple[XbrlFactRecord, ...]`!
- `list_archived_seq_ids(symbol: str | None = None) -> frozenset[str]`: lets sync skip re-ingesting/re-downloading archived `seq_id`s.
- `get_filing_history(symbol: str, period_end: date, *, consolidation_scope: ConsolidationScope) -> tuple[StoredFiling, ...]`: returns all revisions chronologically for audit inspection.
- `get_isin_aliases(symbol: str) -> tuple[IsinAliasRecord, ...]`.
- `list_upcoming_board_meetings(symbols: Sequence[str], *, as_of_utc: datetime, window_end: date) -> tuple[BoardMeetingRecord, ...]`: backed strictly by `board_meetings` (never undated `event_calendar`), filtering `announced_ts_utc <= as_of_utc` and `meeting_date` in `[as_of_ist_date, window_end]`.

## Code Style

```python
from __future__ import annotations

from datetime import UTC, datetime

from catalyst_terminal.nse_client.contracts import format_utc_iso


def require_utc_iso(dt: datetime, field_name: str) -> str:
    """Validate timezone-aware datetime and return canonical UTC ISO-8601 string."""
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise ValueError(f"{field_name} must be timezone-aware UTC datetime, got naive {dt!r}")
    return format_utc_iso(dt.astimezone(UTC)) or ""
```

*(Full `mypy --strict`, frozen `slots=True` dataclasses, parameterized SQL `?` placeholders everywhere — zero f-string SQL value interpolation, zero suppressions, zero `.fillna(`.)*

## Testing Strategy

- **Framework:** `pytest` + `pytest-cov` (`--cov-branch`), 100% offline (`tmp_path` and `:memory:` only; zero live DBs or sibling repos; autouse socket blocker active).
- **Key Test Cases (`tests/test_pit_store.py`):**
  - `COFORGE` `Original` (`2026-10-23T16:01:28Z`) vs `Revision` (`2026-11-03T10:35:30Z`): verify `query_as_of` on `2026-10-24`, `2026-11-03T10:35:29Z`, `2026-11-03T10:35:30Z`, and `2026-12-31` returns exact expected revision and never leaks `Revision` early.
  - `consolidation_scope` isolation (`CONSOLIDATED` vs `STANDALONE`, including `FEDERALBNK` live ordering).
  - Distinct 3M / 6M / instant / prior-year instant `xbrl_facts` round-trip without overwriting.
  - Stale pre-split ISIN (`INE591G01017`) + current ISIN (`INE591G01025`) alias tracking with `is_current` transition.
  - Bulk `pledge:all` exact unique `normalized_company_name` join (`"The Federal Bank  Limited"` ↔ `"The Federal Bank Ltd."`), plus ambiguous-name refusal (`symbol=None`, warning surfaced) and dual-column `perc_promoter_shares_pledged` vs `perc_total_shares_pledged`.
  - Naive datetime rejection, `NaN`/`Inf` fact rejection, missing `effective_available_at_utc` rejection, future `schema_version` rejection, WAL mode check on `tmp_path` file DB, symlink refusal, and idempotent double-ingest.
- **Coverage Target:** `>= 80%` branch+line coverage on changed lines, keeping project baseline (`>= 89.35%` within `0.5%` tolerance) and total suite runtime `<= 30s`.

## Boundaries

- **Always:** Parameterize every SQL statement (`?` placeholders); store canonical UTC ISO-8601 strings; keep `Original` and `Revision` rows side-by-side; filter strictly `<= as_of_utc` in `query_as_of` (excluding `NULL` timestamps); enforce `consolidation_scope`; validate file DB paths for symlinks; isolate all tests in `tmp_path` / `:memory:`.
- **Ask first:** Switching from stdlib `sqlite3` to DuckDB, adding ORM/migration frameworks, or adding destructive `DELETE`/retention pruning commands.
- **Never:** Overwrite an `Original` filing row with a `Revision` row; interpolate untrusted exchange text into SQL strings; fuzzy-match pledge company names; invent timestamps for undated rows; read/write `Forge-Terminal/forge.db`.

## Success Criteria

1. `PitStore` persists all `nse-client` record types idempotently in WAL-mode `sqlite3` with `schema_meta` versioning and zero duplicate rows across re-syncs.
2. `query_as_of` passes exact `COFORGE` `Original` vs `Revision` cutover tests, isolates `CONSOLIDATED` vs `STANDALONE`, excludes undated/`> as_of_utc` rows from every table, and preserves distinct 3M/6M/instant XBRL contexts.
3. `isin_aliases` handles `INE591G01017` → `INE591G01025` cleanly, and `upsert_pledges` links unambiguous `normalized_company_name` matches while leaving ambiguous/unknown names safely `symbol = NULL`.
4. `uv run ruff check src tests scripts`, `uv run mypy --strict src scripts`, `python scripts/floor_guard.py`, and `uv run pytest --cov=src/catalyst_terminal --cov-branch` (`>= 80%` changed lines, `<= 30s`, baseline preserved) all pass cleanly.

## Out of Scope (Deferred)

- Earnings-quality ratios, DSO/accrual calculations, sector-exemption flagging, and `15:30 IST` bar alignment (`forensics-engine` — Module 3).
- OHLCV price/bhavcopy table (`ablation-audit` — Module 5, or a clean delta spec once price source is finalized).
- CLI sync orchestration and `Forge-Terminal` CSV overlay (`watchlist-overlay` / `reporter-cli`).

## Open Questions

*(None remaining — both Open Questions and all 5 refinements locked 2026-12-31.)*

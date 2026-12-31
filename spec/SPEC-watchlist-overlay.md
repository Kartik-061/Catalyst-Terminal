# Spec: watchlist-overlay — V1

**Capability Map Ref:** [capability-map.md](capability-map.md) (`watchlist-overlay`)  
**Depends On:** [SPEC-nse-client.md](SPEC-nse-client.md), [SPEC-pit-store.md](SPEC-pit-store.md), [SPEC-forensics-engine.md](SPEC-forensics-engine.md)  
**Status:** Approved (`2026-12-31`; Open Questions locked and 3 disk-verified refinements folded in below)

## Objective

Provide a strictly read-only, resilient **Cohort Sync, Cross-Terminal Holdings Overlay, and Offline Triage-Manifest Generator** that links `nse-client`, `pit-store`, and `forensics-engine` across:
1. **`Forge-Terminal` Active Top-30 Holdings** — reconstructed strictly read-only from `*-seed.csv` + sorted `YYYY-MM-DD-rotation.csv` text CSVs (never opening `forge.db`, `.env`, or `keys/`).
2. **Nifty Midcap 150** (default broad universe, verified `150` rows live `2026-12-31`) or **Nifty 500** (opt-in, verified `500` rows live).
3. **Custom symbol lists** (CLI-passed or CSV).

And emits a structured **`Bigdata.com` triage manifest** (`triage_manifest.json` / Markdown queue) **exclusively for `RISK`/`WATCH`-flagged holdings**, paired with `docs/bigdata-workflow.md` — keeping Python runtime and `pytest` CI 100% offline/zero-MCP/`₹0` and ensuring zero manual qualitative signal bleeds into Module 5's mechanical backtest (`ablation-audit`).

### Live `ind_niftymidcap150list.csv` Industry Audit (`2026-12-31`)
Checked directly against live NSE `ind_niftymidcap150list.csv` and `ind_nifty500list.csv`:
- `FEDERALBNK` → `'Financial Services'` (exempt via `BANKING` XBRL taxonomy + industry)
- `MAHABANK` → `'Financial Services'`
- `MOTILALOFS` → `'Financial Services'`
- `GROWW` → `'Financial Services'`
- `MCX` → `'Financial Services'`
- `PAYTM` → `'Financial Services'`

All 6 financial-sector entities match `sector.py`'s existing `"financial services"` token cleanly — **zero hardcoded symbol overrides required** in the default V1 config (`extra_financial_exempt_symbols` remains exposed as an optional escape hatch for any non-index / misclassified custom symbol).

## Tech Stack

- **Language:** Python `3.13+` (`from __future__ import annotations`, `mypy --strict`).
- **Dependencies:** Internal (`nse_client`, `pit_store`, `forensics_engine`) + stdlib (`csv`, `dataclasses`, `datetime`, `json`, `pathlib`, `re`). **Zero** MCP SDKs, zero extra runtime packages.

## Commands

*(Executable once Module 4 is implemented; CLI wiring ships in Module 6 `reporter-cli`.)*

```powershell
# Quality & static floor checks
uv run ruff check src tests scripts
uv run mypy --strict src scripts
python scripts/floor_guard.py

# Offline tests (100% synthetic tmp_path CSVs + MockTransport; ZERO dependency on Forge-Terminal files!)
uv run pytest tests/test_watchlist_overlay.py --cov=src/catalyst_terminal --cov-branch --cov-report=term-missing
```

## Project Structure

```text
src/catalyst_terminal/
  watchlist_overlay/
    __init__.py      # Public boundary exports
    contracts.py     # SyncStatus, SymbolSyncResult, CohortSyncSummary, CohortRiskRow, OverlayReport, TriageItem
    forge_loader.py  # Strictly read-only Forge-Terminal seed + sorted rotation CSV loader (symlink-safe, allowlists .csv only)
    sync.py          # Sequential polite cohort sync runner (skip archived seq_ids, single bulk pledge:all, per-symbol error isolation)
    overlay.py       # Pure cohort evaluator + ranked risk overlay + Bigdata.com triage manifest builder (RISK/WATCH only)
docs/
  bigdata-workflow.md  # Interactive operator/agent runbook for flagged names (Bigdata.com MCP + FMP zero-fill caveat)
tests/
  test_watchlist_overlay.py  # 100% tmp_path synthetic Forge CSVs, MockTransport sync failure isolation, pledge backfill, triage manifest
```

## Public Boundary Contracts

### 1. Strict Read-Only `Forge-Terminal` Loader (`forge_loader.py`)
- `load_forge_active_holdings(records_dir: Path | str, *, rotation_csv: Path | None = None) -> ForgeWatchlistSnapshot`:
  - Validates `records_dir` (and optional `rotation_csv`) via symlink-free `(path, *path.parents)` check, **refusing any file not ending in `.csv`** (defensively rejects `.db`, `.sqlite*`, `.env`, `.json`, `.txt`) and enforcing `^\d{4}-\d{2}-\d{2}-(seed|rotation)\.csv$` naming.
  - Strips blank and `#` comment lines before header parsing (`symbol,qty,entry_price` for seed; `date,symbol,side,qty,price` for rotation). Applies sorted rotation CSVs up to and including `rotation_csv` (or the latest dated rotation CSV when `rotation_csv is None`).
  - Normalizes every symbol via `normalize_nse_symbol` (preserving `&` and `-` tickers like `GVT&D`, `NAM-INDIA`). `BUY` adds qty; `SELL` rejects unknown symbols (`OverlayValidationError`) and clears the holding when `remaining <= 0.02` (matching 2-decimal log rounding documented in Forge seed CSVs). Returns sorted unique active symbol tuple + source CSV names.
  - **Zero runtime dependency during `pytest`:** tests construct synthetic `tmp_path` seed/rotation CSVs and never read `E:\Project CODEX\Forge-Terminal\`.

### 2. Resilient Sequential Cohort Sync (`sync.py`)
- `sync_cohort(symbols: Sequence[str], *, client: NseDisclosuresClient, store: PitStore, now_utc: datetime, index_key: str | None = "midcap150", include_governance: bool = False, include_legacy: bool = False) -> CohortSyncSummary`:
  - Strictly sequential (`<= 1` worker — never parallelizes across `session.py`'s `0.35s` polite rate limit!).
  - **Batch-first setup (all non-fatal with batch warnings if failed):**
    1. When `index_key` is set (`"midcap150"` or `"nifty500"`), fetches index CSV once and calls `store.upsert_securities(...)`.
    2. Fetches `client.fetch_pledge_data()` **once** (single bulk call for ~1,558 rows) and calls `store.upsert_pledges(...)`.
    3. Fetches `client.fetch_event_calendar()` once (informational only; never feeds dated `board_meetings`!; batch warning recorded if fetch fails).
  - **Per-symbol incremental loop (error-isolated):**
    - Passes `skip_xbrl_seq_ids=store.list_archived_seq_ids(sym)` to `NseDisclosuresClient.fetch_integrated_filings(...)` so already-archived XBRLs are skipped cleanly without re-download/re-parse while `PitStore` preserves stored facts and SHA-256.
    - Core step: `quote_metadata` + `integrated_filings` + `store.ingest_integrated_batch(...)`. Failure marks `SymbolSyncResult.status = SyncStatus.SYNC_ERROR`.
    - Optional enrichment feeds: `board_meetings`, `announcements`, `shareholding_master`, `sast_reg29`, `pit_insider`, `corporate_actions`. Any enrichment failure marks `SyncStatus.PARTIAL_ERROR` with failed feed names recorded inside `SymbolSyncResult.warnings` — **never** aborting remaining symbols!

### 3. Ranked Cohort Overlay & Triage Manifest (`overlay.py`)
- `build_cohort_overlay(symbols: Sequence[str], *, store: PitStore, as_of_utc: datetime, cohort_name: str, thresholds: ForensicsThresholds = DEFAULT_THRESHOLDS, sync_summary: CohortSyncSummary | None = None) -> OverlayReport`:
  - For each symbol:
    1. Queries `store.query_as_of(sym, as_of_utc, consolidation_scope=CONSOLIDATED)`; if empty filings, falls back to `STANDALONE` (`consolidation_scope_used = "STANDALONE_FALLBACK"`).
    2. When `CONSOLIDATED` filings exist, also loads `STANDALONE` snapshot for `CONSOL_STANDALONE_CFO_DIVERGENCE` detection.
    3. Calls clean public `PitStore` helpers (zero `store._conn` access!): `store.count_recent_revisions(sym, as_of_utc=as_of_utc, lookback_days=thresholds.revision_churn_lookback_days, consolidation_scope=scope_used)` and `store.get_prior_pledge(sym, as_of_utc=as_of_utc)`.
    4. Runs pure `evaluate_company_snapshot(...)` from `forensics_engine`.
  - Ranks rows deterministically: `(-risk_count, -watch_count, nearest_board_meeting_days_or_inf, symbol)`.
- `build_bigdata_triage_manifest(report: OverlayReport, *, max_items: int | None = None) -> TriageManifest`:
  - Validates `max_items` (`OverlayValidationError` if non-`None` and `bool` or `<= 0`); defaults unlimited (`None`).
  - **Strictly includes only symbols with `>= 1` `RISK` or `WATCH` flag** (`INFO`-only or clean symbols are excluded to conserve MCP research budget!).
  - Each `TriageItem` carries: `symbol`, `current_isin`, `company_name`, `sector_regime`, `risk_codes`, `watch_codes`, `nearest_board_meeting`, `suggested_skills` (mapped deterministically: quality/accrual/CFO flags → `["bigdata-earnings-quality"]`, pre-earnings/upcoming catalyst flags → `["bigdata-catalysts", "bigdata-earnings-preview"]`, pledge/auditor/rating/insider/regulatory flags → `["bigdata-risk"]`).
  - Serializes cleanly with `json.dumps(..., allow_nan=False)` and Markdown table renderer (escaping untrusted text safely when rendering reports in Module 6).

### 4. Interactive Workflow Guide (`docs/bigdata-workflow.md`)
- Documents exact manual/agent sequence on flagged `TriageItem`s: `find_securities` (confirming `listing_type` & `rp_entity_id`) → `bigdata_events_calendar` (Quartr call timing supplementary to NSE `board-meetings`) → `bigdata_search` (Quartr Transcripts & Reports, one aspect per call) → job skills (`bigdata-earnings-quality`, `bigdata-catalysts`, `bigdata-risk`).
- Explicitly documents the `2026-12-31` `FMP` caveat (zero-filled Indian Q1/Q3 Balance Sheet / Cash Flow `0.0000` must be treated as `MISSING`, never `0.0`).
- States explicitly that manual `Bigdata.com` research outputs **never** feed back into Module 5's mechanical backtest (`ablation-audit`).

## Code Style

- Frozen `slots=True` dataclasses, `from __future__ import annotations`, full `mypy --strict`, zero `# noqa`, zero `.fillna(`, zero MCP imports, explicit exception narrowing (`except (NseClientError, PitStoreError, OSError, ValueError)` — never bare `except: pass`).

## Testing Strategy

- **Framework:** `pytest` + `pytest-cov` (`--cov-branch`), 100% offline (`tmp_path` + `:memory:` + `MockTransport` + autouse socket blocker; zero reads from `E:\Project CODEX\Forge-Terminal\`).
- **Key Tests (`tests/test_watchlist_overlay.py`):**
  - Synthetic `seed.csv` + multiple `YYYY-MM-DD-rotation.csv` (explicit `--rotation-csv` pinning, `BUY`/`SELL` netting, `.db`/`.env` refusal, symlink refusal).
  - Sequential cohort sync: verifies bulk `pledge:all` fetched **once**, index CSV fetched **once**, `list_archived_seq_ids` skips redundant XBRL downloads, and a simulated `403`/`500`/malformed XML on 1 symbol records `SYNC_ERROR` while the other symbols succeed cleanly.
  - Cohort overlay ranking (`RISK` > `WATCH` > `INFO`/clean), `CONSOLIDATED` + `STANDALONE` divergence wiring, `STANDALONE_FALLBACK` when Consolidated is absent, and `prior_pledge` / `revision_count_180d` plumbing.
  - `build_bigdata_triage_manifest`: verifies clean and `INFO`-only (`NON_PROMOTER_ENCUMBRANCE_PRESENT`) names are excluded, flagged names emit exact mapped skills, and JSON serializes with `allow_nan=False`.
  - Import check confirming zero MCP/external AI SDK imports anywhere in `src/`.
- **Coverage Target:** `>= 80%` branch+line coverage on changed lines, keeping project baseline (`>= 89.67%` within `0.5%` tolerance) and runtime `<= 30s`.

## Boundaries

- **Always:** Keep `Forge-Terminal` strictly read-only `.csv`-only; run sync sequentially respecting `>= 0.35s` pacing; isolate per-symbol failures; keep triage manifest restricted to `RISK`/`WATCH` symbols; keep `src/` and `pytest` 100% offline/zero-MCP.
- **Ask first:** Adding parallel HTTP worker pools, importing any MCP SDK into `src/`, or writing files into sibling repositories.
- **Never:** Open `forge.db`, `.env`, or `keys/`; fabricate `extra_financial_exempt_symbols` guesses without checking CSV labels; mix manual `Bigdata.com` views into `ablation-audit`.

## Success Criteria

1. `load_forge_active_holdings` reproduces exact active holdings from synthetic seed + rotation CSVs while refusing non-CSV/symlink targets.
2. `sync_cohort` syncs sequentially with single bulk `pledge:all` + index CSV fetches, skips archived XBRLs, and isolates per-symbol errors as `SYNC_ERROR` / `PARTIAL_ERROR`.
3. `build_cohort_overlay` wires `CONSOLIDATED`, `STANDALONE_FALLBACK`, `STANDALONE` CFO divergence, `prior_pledge`, and `revision_count_180d` identically into pure `forensics_engine.evaluate_company_snapshot`.
4. `build_bigdata_triage_manifest` includes only `RISK`/`WATCH` names, maps skills deterministically, serializes strictly (`allow_nan=False`), and `docs/bigdata-workflow.md` documents the manual interactive research layer cleanly.
5. `ruff`, `mypy --strict`, `floor_guard.py`, and `pytest --cov-branch` (`>= 80%` diff, baseline preserved, `<= 30s`) all pass cleanly.

## Out of Scope (Deferred)

- CLI commands (`catalyst sync`, `catalyst overlay-forge`, `catalyst handoff`) and CSV/HTML/terminal renderers (`reporter-cli` — Module 6).
- Historical OHLCV / split continuity & Bonferroni ablation (`ablation-audit` — Module 5).

## Open Questions

*(None remaining — `PARTIAL_ERROR`, `max_items: int | None = None`, and all 3 refinements locked 2026-12-31.)*

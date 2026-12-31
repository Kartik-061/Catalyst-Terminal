# Spec Delta: V1.1 Live-Hardening (`SPEC-v1_1-live-hardening`)

**Parent Specs:** [SPEC-nse-client.md](SPEC-nse-client.md), [SPEC-forensics-engine.md](SPEC-forensics-engine.md), [SPEC-watchlist-overlay.md](SPEC-watchlist-overlay.md), [SPEC-reporter-cli.md](SPEC-reporter-cli.md)  
**Baseline Commit:** `76a9ca7` (`main`, `130 passed`, `90.30%` branch+line coverage)  
**Status:** Approved (`2026-12-31`; both Open Questions confirmed)

## Objective

Eliminate the 6 real-world defects and false-positive noise sources discovered during the first live read-only **Forge-Terminal** 30-holding NSE smoke scan (`2026-12-31`: `OK=27`, `SYNC_ERROR=3`, `26/26` regulatory-notice noise, `GROWW`/`PAYTM` missing industry metadata, `MCX` BSE-primary `totalCount=0`), while preserving every existing V1 invariant and keeping `pytest` 100% offline.

## Current Behavior → New Behavior

### 1. `--metadata-index {none,midcap150,nifty500}` on `catalyst sync` (`reporter_cli/cli.py`, `watchlist_overlay/sync.py`)
- **Current:** `--universe forge` and `--universe symbols` pass `index_key=None` to `sync_cohort(...)`, skipping `ind_niftymidcap150list.csv`. As a result, `GROWW` and `PAYTM` lacked `Industry = 'Financial Services'` (mis-classifying `GROWW` as `INDAS_CORPORATE` with 3 false `RISK` flags), `MCX` lacked `Financial Services`, and all `1,558` bulk pledge rows arrived `unmatched` until per-symbol `quote_metadata` backfilled them.
- **New:** Add `--metadata-index {none,midcap150,nifty500}` to `catalyst sync`:
  - Defaults to `midcap150` when `--universe forge` (and `none` when `--universe symbols`; ignored when `--universe midcap150|nifty500`, which already prefetch that index CSV once).
  - Fetches & upserts the chosen index CSV **once** into `securities` strictly before `sync_cohort(...)`'s bulk pledge upsert and per-symbol loop (never fetches twice, even under `--force-refresh`).
  - Index fetch failure during metadata enrichment records a non-fatal `batch_warnings` entry (does not abort symbol syncing!).

### 2. Tightened `REGULATORY_OR_TAX_NOTICE` (`forensics_engine/events.py`)
- **Current:** `r"\b(sebi|income tax|gst|show cause|penalty|ed\s+search|raid)\b"` matched `100` of `666` trailing-90d disclosures across **`26/26` synced stocks** (boilerplate `"Trading Window"`, `"Certificate under SEBI (Depositories..."`, `"Regulation 31(4)"` takeover filings).
- **New:**
  - Exclude routine compliance boilerplate (`trading\s+window`, `depositories\s+and\s+participants`, `not\s+debarred`, `reconstitution`, `regulation\s+74\s*\(5\)`, `takeover\s+regulations`).
  - Require **both** an authority token (`sebi`, `rbi`, `income\s+tax`, `\bit\b`, `gst`, `enforcement\s+directorate`, `\bed\b`, `cbi`, `sfio`, `customs`, `tax\s+authorit\w*`, `tribunal`) **and** a material enforcement/dispute token (`show[\s-]+cause`, `\bscn\b`, `adjudicat\w*`, `penalt\w*`, `\bfine\b`, `\bfined\b`, `search\s+and\s+seizure`, `\bed\s+search\b`, `\braid\w*\b`, `investigat\w*`, `demand\s+order`, `prosecut\w*`, `freez\w*`, `restrain\w*`) within `<= 120` chars (either order).
  - **Live DB read-only validation (`2026-12-31`, `666` trailing-90d rows):** Drops hits from **`100` (`26` symbols)** → **`2` (`PAYTM`, `PETRONET`)** with zero changes to test fixtures (`pytest` tests synthetic positive enforcement notices + negative boilerplate disclosures).

### 3. Directional `CONSOL_STANDALONE_CFO_DIVERGENCE` (`forensics_engine/quality.py`)
- **Current:** Same-sign `WATCH` fires symmetrically whenever `abs(gap) >= ₹50 Cr` and `abs(gap) / denom >= 50%`, flagging `7` healthy global/subsidiary cash generators (`NYKAA +57.7 Cr`, `ASTERDM +470.1 Cr`, `AUROPHARMA +2360.7 Cr`, `ENDURANCE +545.5 Cr`, `KPRMILL +739.9 Cr`, `LENSKART +471.2 Cr`, `PAYTM +348.0 Cr`).
- **New:**
  - Preserve the raw signed `consol_standalone_cfo_gap_inr` metric value (`consol_cfo - standalone_cfo`) unchanged.
  - Keep `RISK` on **opposite-sign** divergence with `abs(gap) >= min_cfo_divergence_inr` (`₹50 Cr`, e.g., `COFORGE +1381.7 Cr`, `GLENMARK -342.1 Cr`, `MEESHO -780.5 Cr`).
  - Restrict same-sign `WATCH` strictly to **`consol_cfo < standalone_cfo`** (`gap < 0.0`, `abs(gap) >= ₹50 Cr`, `abs(gap) / denom >= 50%`), eliminating false `WATCH` noise when consolidated subsidiaries generate *more* cash than standalone.

### 4. Per-Filing XBRL Resilience (`nse_client/client.py`)
- **Current:** One corrupt or timed-out XBRL archive (`LAURUSLABS` `unclosed token: line 1, column 65227`; `PHOENIXLTD` `ReadTimeout`) aborts the entire `fetch_integrated_filings` loop, discarding all 22+ valid filings and marking `SYNC_ERROR`.
- **New:** Inside `fetch_integrated_filings`'s XBRL download/parse loop, catch `(ExternalPayloadError, NseFetchError)` per filing, append `f"xbrl({filing.seq_id}): {type(exc).__name__}: {exc}"` to `batch.warnings`, and continue processing the remaining filings. Valid metadata + XBRLs still persist cleanly in `PitStore`, and `sync_cohort` naturally surfaces the symbol as `PARTIAL_ERROR` instead of `SYNC_ERROR`.

### 5. Transport-Error Wrapping in `_warm_origin` (`nse_client/session.py`)
- **Current:** `_execute_get` already wraps `httpx.HTTPError` → `NseFetchError`, **but** `_warm_origin` calls `client.get(warmup_url, ...)` outside `try/except httpx.HTTPError`, letting raw `httpx.ConnectError` / `ReadTimeout` escape past `sync_cohort`'s `except (NseClientError, ...)`.
- **New:** Wrap `_warm_origin`'s `client.get(...)` in `try/except httpx.HTTPError as exc: raise NseFetchError(f"Warmup request failed for {warmup_url}: {exc}") from exc` so zero raw `httpx` transport errors escape `NseHttpSession`.

### 6. Explicit `NO_NSE_FILINGS_AVAILABLE` `INFO` Flag (`forensics_engine/scorer.py`)
- **Current:** BSE-primary / NSE Permitted-to-Trade tickers like `MCX` (`integrated:MCX:p1:s50` = `{"data":[],"size":50,"page":0,"totalCount":0}`) emit `scope = NONE` with zero flags, looking indistinguishable from a cleanly screened company.
- **New:** When `not snapshot.filings`, append `ForensicFlag("NO_NSE_FILINGS_AVAILABLE", ForensicFlagSeverity.INFO, "No NSE financial filings available (e.g. BSE-primary or unsynced)")` inside `scorer.py` (never bumps `RISK`/`WATCH` counts, never enters `triage_queue.md` on its own, clearly visible in `overlay` terminal/CSV/JSON/HTML).

## Success Criteria

1. `catalyst sync --universe forge` fetches `ind_niftymidcap150list.csv` once by default (`--metadata-index none` opts out; `--metadata-index nifty500` supported), fails gracefully into `batch_warnings` if index CSV errors, and immediately classifies `GROWW`/`PAYTM`/`MCX` as `SECTOR_EXEMPT_FINANCIALS` while resolving matching bulk pledge rows on upsert.
2. `REGULATORY_OR_TAX_NOTICE` rejects boilerplate SEBI/LODR compliance notices and triggers strictly on paired authority + material enforcement language (unit tests for both positive & negative disclosures; verified `100 → 2` hits on trailing-90d live DB).
3. `CONSOL_STANDALONE_CFO_DIVERGENCE` preserves signed metric value, keeps opposite-sign `RISK`, emits same-sign `WATCH` only when `consol_cfo < standalone_cfo`, and skips `WATCH` when `consol_cfo > standalone_cfo`.
4. One corrupt/timed-out XBRL inside `fetch_integrated_filings` emits `xbrl(<seq_id>): ...` warning and persists all other valid filings (`PARTIAL_ERROR` in `sync_cohort`, zero total `SYNC_ERROR`).
5. `_warm_origin` wraps `httpx.HTTPError` cleanly as `NseFetchError` (zero raw `httpx` leak).
6. Empty-filings snapshots emit `INFO: NO_NSE_FILINGS_AVAILABLE` without altering `RISK`/`WATCH` counts or triage eligibility.
7. All existing gates pass (`ruff`, `mypy --strict`, `floor_guard.py`, `runpy -W error::RuntimeWarning`, `pytest --cov-branch` `>= 80%` diff, baseline `90.30%` preserved within `0.5%`, `<= 30s`).
8. Re-run live `Forge-30` smoke (`sync --force-refresh` only for errored/updated metadata or clean `sync` reusing cache, `overlay`, `triage`) after merge to confirm `GROWW` exempts, `LAURUSLABS`/`PHOENIXLTD` retain valid filings (`PARTIAL_ERROR` only if NSE archive still corrupt/timing out), `MCX` shows `SECTOR_EXEMPT_FINANCIALS` + `INFO: NO_NSE_FILINGS_AVAILABLE`, and triage drops sharply from `26` down to genuine high-signal names.

## Boundaries (Deltas Only)

- **Always:** Keep `pytest` 100% offline with synthetic fixtures (zero dependency on `data/live/`); preserve `ablation_audit` `DEFAULT_THRESHOLDS` compatibility (zero field changes on `ForensicsThresholds`).
- **Ask first:** Changing `CONSOL_STANDALONE_CFO_DIVERGENCE` opposite-sign `RISK` threshold or expanding `NO_NSE_FILINGS_AVAILABLE` to `WATCH`/`RISK`.
- **Never:** Hardcode symbol names (`GROWW`, `PAYTM`, `MCX`, `LAURUSLABS`) in `src/`; commit `data/live/` or `data/cache/`.

## Open Questions

*(None remaining — 6-token boilerplate exclusion list and `--metadata-index` defaults `midcap150` on `--universe forge` / `none` on `--universe symbols` confirmed 2026-12-31.)*

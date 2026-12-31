# Spec: reporter-cli — V1

**Capability Map Ref:** [capability-map.md](capability-map.md) (`reporter-cli`)  
**Depends On:** [SPEC-nse-client.md](SPEC-nse-client.md), [SPEC-pit-store.md](SPEC-pit-store.md), [SPEC-forensics-engine.md](SPEC-forensics-engine.md), [SPEC-watchlist-overlay.md](SPEC-watchlist-overlay.md), [SPEC-ablation-audit.md](SPEC-ablation-audit.md)  
**Status:** Approved (`2026-12-31`; both Open Questions resolved and 3 final guardrails locked below)

## Assumptions

1. **Zero-daemon read-only CLI (`₹0` / SEBI April 1, 2026 compliant):** `catalyst` runs strictly on-demand, reads public NSE endpoints (only under `sync`) or local SQLite/CSV files, writes sanitized reports under `--out-dir`, and performs zero automated broker execution or MCP calls.
2. **Command consolidation vs. initial capability-map sketch:** `capability-map.md` originally listed 7 verb sketches (`sync`, `scan`, `overlay-forge`, `events`, `as-of`, `handoff`, `ablation`). V1 consolidates cleanly into **4 cohesive subcommands** (`sync`, `overlay`, `triage`, `ablation`): `--universe forge` covers `overlay-forge`, `--as-of` covers point-in-time replay, and `triage` covers `handoff` (keeping CLI surface crisp and maintainable).
3. **Runtime packaging:** Matches `pyproject.toml` (`catalyst = "catalyst_terminal.reporter_cli.cli:main"`). `reporter_cli/__init__.py` stays docstring-only (no eager `cli` import) so `python -m catalyst_terminal.reporter_cli` emits zero `runpy` pre-import `RuntimeWarning`s.
4. **Gitignored default paths:** Defaults target `data/live/catalyst_pit.db`, `data/cache/nse`, and `data/live/reports` — all covered by `.gitignore` (`*.db`, `data/live/`, `data/cache/`). Tests always inject explicit `tmp_path` locations and never touch `data/live/` or sibling repos.

## Objective

Ship the final user-facing layer of **Catalyst-Terminal**: a deterministic, offline-testable, security-hardened `catalyst` CLI paired with **formula-safe CSV**, **strict JSON (`allow_nan=False`)**, **atomic self-contained XSS-safe HTML dashboards** (mirroring `Prism-V2/src/prism_v2/etf_monitor/renderer.py`), and **control-char-sanitized terminal tables** that surface every honesty banner prominently (`[SHORT_WINDOW_EXPLORATORY]`, `[UNVERIFIED_EXPLORATORY]`, `[SURVIVORSHIP_BIAS_CAVEAT]`, `TRI` vs `PRICE_RETURN_ONLY`, `SYNC_ERROR`, `PARTIAL_ERROR`).

## Tech Stack

- **Language:** Python `3.13+` (`from __future__ import annotations`, `mypy --strict`).
- **Dependencies:** Internal (`nse_client`, `pit_store`, `forensics_engine`, `watchlist_overlay`, `ablation_audit`) + stdlib (`argparse`, `csv`, `datetime`, `html`, `json`, `os`, `pathlib`, `re`, `sys`, `tempfile`). Zero extra runtime packages, zero MCP SDKs.

## Commands

*(Executable once Module 6 is implemented.)*

```powershell
# CLI invocation (both installed script and module entry emit zero RuntimeWarnings)
catalyst --help
python -m catalyst_terminal.reporter_cli --help

# Quality & static floor checks
uv run ruff check src tests scripts
uv run mypy --strict src scripts
python scripts/floor_guard.py

# Offline tests (100% tmp_path + MockTransport + injectable client/store factories)
uv run pytest tests/test_reporter_cli.py --cov=src/catalyst_terminal --cov-branch --cov-report=term-missing
```

## Project Structure

```text
src/catalyst_terminal/
  reporter_cli/
    __init__.py   # Docstring-only (no eager cli import -> zero runpy RuntimeWarning)
    __main__.py   # Minimal 2-line launcher into cli.main()
    io_safety.py  # Symlink-safe path validation (files & dirs), atomic temp+os.replace writer, CSV formula neutralizer, ANSI/control-char terminal sanitizer, HTML escape helper
    renderers.py  # Terminal tables, CSV exporters, strict JSON wrappers, and self-contained XSS-safe HTML dashboards (sync, overlay, ablation)
    cli.py        # argparse parser, 4 subcommands (sync, overlay, triage, ablation), injectable ClientFactory/StoreFactory, explicit exit codes
tests/
  test_reporter_cli.py  # Offline end-to-end CLI tests (tmp_path + MockTransport), runpy zero-warning test, XSS/CSV-injection/ANSI/symlink/atomic-write tests, AST check banning _conn/MCP/sibling writes
```

## Public Boundary Contracts

### 1. Path & Output Hardening (`io_safety.py`)
- `validate_output_file_path(raw_path: Path | str, *, ensure_parent: bool = True) -> Path`
- `validate_directory_path(raw_path: Path | str, *, must_exist: bool = False, create: bool = False) -> Path`
  - Reject empty, whitespace-padded, `.`, `..`, NUL-containing paths (`CliValidationError`).
  - Walk `(path, *path.parents)` rejecting any symlink component **before** creating directories, writing files, opening SQLite DBs, or performing HTTP syncs!
  - Reject file path pointing at an existing directory (and directory path pointing at an existing file).
- `atomic_write_text(target: Path, content: str, *, prefix: str = ".catalyst_") -> Path`:
  - Validates `target`, writes UTF-8 via `tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=target.parent, prefix=prefix, suffix=".tmp", delete=False)`, replaces atomically via `os.replace(tmp_path, target)`, and unlinks `tmp_path` on any exception.
- `csv_safe_cell(value: object) -> str`:
  - Mirrors `Prism-V2`: converts `None` to `""`, prefixes `'` whenever `text` or `text.lstrip()` starts with `("=", "+", "-", "@", "\t", "\r")`.
- `sanitize_terminal_text(value: object) -> str`:
  - Strips ANSI CSI (`\x1b\[[0-?]*[ -/]*[@-~]`), OSC (`\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)`), lone `\x1b`, and C0/C1 control chars (`[\x00-\x1f\x7f-\x9f]+` → `" "`).
- `escape_html(value: object) -> str`:
  - `html.escape(str(value), quote=True)` for every dynamic HTML node and attribute.
- `strict_json_dumps(payload: object) -> str`:
  - `json.dumps(payload, indent=2, allow_nan=False)` (never emits `NaN`/`Infinity`).

### 2. Renderers (`renderers.py`)
Every HTML dashboard is **single-file, zero external CDN/font/script, zero `innerHTML`** (interactive filtering uses `textContent` and `classList.toggle`, matching `Prism-V2/etf_monitor/renderer.py`).
- **Sync outputs:**
  - `format_sync_terminal(summary: CohortSyncSummary) -> str`: prominently banners `SYNC_ERROR` and `PARTIAL_ERROR` counts, `batch_warnings`, and per-symbol error/warning rows (sanitized).
  - `format_sync_json(summary: CohortSyncSummary) -> str`: `allow_nan=False`.
- **Overlay outputs:**
  - `format_overlay_terminal(report: OverlayReport) -> str`: header + `as_of_utc` + scope counts + ranked table (`Symbol | ISIN | Sector | Scope | RISK | WATCH | INFO | Next BM | Sync | Flags`), prominently showing `SYNC_ERROR` / `PARTIAL_ERROR` badges if `sync_summary` is attached.
  - `format_overlay_csv(report: OverlayReport) -> str`: formula-safe CSV of ranked cohort rows (`as_of_utc`, `symbol`, `company_name`, `isin`, `sector_regime`, `scope_used`, `primary_period_end`, `cfo_to_pat`, `cash_flow_accrual_ratio`, `dso_days`, `debt_to_equity`, `interest_coverage`, `gross_npa_ratio`, `risk_count`, `watch_count`, `info_count`, `nearest_board_meeting`, `sync_status`, `risk_codes`, `watch_codes`).
  - `format_overlay_json(report: OverlayReport) -> str`: strict `allow_nan=False` JSON preserving exact `MetricAvailability` reasons (`None`, never `0.0`).
  - `render_overlay_html(report: OverlayReport) -> str`: summary cards (`Scanned`, `RISK Flagged`, `WATCH Only`, `Sector Exempt`, `SYNC_ERROR`/`PARTIAL_ERROR`), client-side search/severity/sector filters, flag badges, explicit `SYNC_ERROR`/`PARTIAL_ERROR` banner when present, all dynamic fields escaped via `escape_html`.
- **Ablation outputs:**
  - `format_ablation_terminal(report: AblationAuditReport) -> str`: **prominent top banner** displaying `verdict_tag` (`UNVERIFIED_EXPLORATORY` vs `FULL_SAMPLE_AUDIT`), every marker (`[SHORT_WINDOW_EXPLORATORY]`, `[SURVIVORSHIP_BIAS_CAVEAT]`), `benchmark_name` + `benchmark_series_type` (`TRI` vs `PRICE_RETURN_ONLY`), `thresholds_sha256`, `0.0%` cash yield note, quarantined symbols count, `H0..H5` pre-tax & after-tax `1x/2x/3x` table + Bonferroni `p_adj` + honest verdict (`HYPOTHESIS_REJECTED` / `EXPLORATORY_SIGNAL_UNVERIFIED` / `HYPOTHESIS_SUPPORTED`), and Event Study summary table.
  - `format_ablation_csv(report: AblationAuditReport) -> str`: formula-safe CSV (`hypothesis_id`, `verdict`, `slippage_multiplier`, `slippage_bps`, `pre_tax_*`, `after_tax_*`, `raw_p_value`, `p_adj_bonferroni`, `n_days`, `excluded_symbol_months`, `blocked_missing_open_trades`, `deferred_entries`).
  - `render_ablation_html(report: AblationAuditReport) -> str`: prominent warning banner when `verdict_tag == UNVERIFIED_EXPLORATORY` or `benchmark_series_type == PRICE_RETURN_ONLY`, `H0..H5` stress matrix table, quarantined symbols audit table, Event Study summary table, zero `innerHTML`/CDN.
  - Reuses `ablation_audit.format_ablation_json(report)` directly for strict JSON.
- **Triage outputs:**
  - Reuses `watchlist_overlay.format_triage_json(manifest)` and `watchlist_overlay.format_triage_markdown(manifest)` directly, written atomically via `atomic_write_text`.

### 3. CLI Subcommands & Injectable Wiring (`cli.py`, `__main__.py`)
- Entrypoint:
  ```python
  ClientFactory = Callable[[Path], AbstractContextManager[NseDisclosuresClient]]
  StoreFactory = Callable[[Path], AbstractContextManager[PitStore]]

  def main(
      argv: Sequence[str] | None = None,
      *,
      client_factory: ClientFactory | None = None,
      store_factory: StoreFactory | None = None,
      now_utc: datetime | None = None,
      stdout: TextIO | None = None,
      stderr: TextIO | None = None,
  ) -> int:
  ```
- **Upfront validation before any I/O or network:** Validate `--db`, `--out-dir`, `--cache-dir`, `--forge-dir`, `--rotation-csv`, `--ohlcv-dir`, `--benchmark-csv` via `io_safety` before opening `PitStore`, calling `client_factory`, or creating files.
- **Shared universe resolution flags:**
  - `sync`: `--universe {midcap150,nifty500,forge,symbols}` (default `midcap150`).
  - `overlay` / `triage`: `--universe {forge,symbols,index-csv}` (default `forge`), requiring `--index-csv PATH` (symlink-free `.csv`, reusing `nse_client.parsers.parse_index_constituents_csv` offline) when `--universe index-csv` so flag precedence is unambiguous.
  - `--symbols SYM1,SYM2` (normalized via `normalize_nse_symbol`; required when `--universe symbols`)
  - `--forge-dir PATH` (read-only Forge CSV records directory; required when `--universe forge`)
  - `--rotation-csv PATH` (optional pin inside `--forge-dir`)
  - `--as-of ISO_UTC`: requires explicit UTC/offset suffix (`tzinfo is not None` and `utcoffset() is not None`), normalized `.astimezone(UTC)`, raising `CliValidationError` (exit `2`) on naive strings.
- **Subcommands:**
  1. `catalyst sync --db ... --cache-dir ... --universe {midcap150,nifty500,forge,symbols} [--symbols ...] [--forge-dir ...] [--rotation-csv ...] [--include-governance] [--include-legacy] [--force-refresh] [--out-dir ...]`
     - Fetches index CSV inside `sync_cohort` for `midcap150`/`nifty500`; for `forge` calls `load_forge_active_holdings` (strictly read-only CSVs); writes `sync_summary.json` if `--out-dir` supplied; prints `format_sync_terminal` banner.
     - Exit code: `0` when zero `SYNC_ERROR` (even with `PARTIAL_ERROR` warnings prominently displayed); `1` if any symbol hit `SYNC_ERROR`. *(Open Question #1)*
  2. `catalyst overlay --db ... [--as-of ISO_UTC] [--cohort-name ...] --universe {forge,symbols,index-csv} [--forge-dir ...] [--rotation-csv ...] [--symbols ...] [--index-csv ...] --out-dir ...`
     - Evaluates `build_cohort_overlay(...)` strictly read-only from `--db` (`store.query_as_of`); atomically writes `overlay.csv`, `overlay.json`, and `overlay.html` into `--out-dir`; prints `format_overlay_terminal`.
  3. `catalyst triage --db ... [--as-of ISO_UTC] [--cohort-name ...] [--max-items N] --universe {forge,symbols,index-csv} [--forge-dir ...] [--rotation-csv ...] [--symbols ...] [--index-csv ...] --out-dir ...`
     - Builds `RISK`/`WATCH`-only `TriageManifest` via `build_bigdata_triage_manifest`; atomically writes `triage_manifest.json` and `triage_queue.md` into `--out-dir`; prints summary count and runbook pointer (`docs/bigdata-workflow.md`, `[Bigdata.com](https://bigdata.com)`). Zero MCP calls!
  4. `catalyst ablation --db ... --ohlcv-dir ... --benchmark-csv ... --benchmark-type {tri,price_return_only} [--benchmark-name ...] --start YYYY-MM-DD --end YYYY-MM-DD [--block-size 5] [--n-resamples 2000] [--seed 20261231] [--delistings-included] [--pit-constituents-supplied] --out-dir ...`
     - Loads sparse OHLCV via `load_ohlcv_directory` + `load_benchmark_csv`, calls `run_preregistered_ablation` (locked `DEFAULT_THRESHOLDS`, zero parameter sweep flags!), atomically writes `ablation.json`, `ablation.csv`, and `ablation.html` into `--out-dir`, prints `format_ablation_terminal`.
- **Error mapping:** Catch `(CliValidationError, NseClientError, PitStoreError, ForensicsValidationError, OverlayError, AblationError, OSError, ValueError)` cleanly, emit sanitized single-line error to `stderr` (never dumping secrets/raw stack traces), and return exit code `2`.
- **`__main__.py`:**
  ```python
  """Module entrypoint for python -m catalyst_terminal.reporter_cli."""

  from catalyst_terminal.reporter_cli.cli import main

  raise SystemExit(main())
  ```

## Code Style

- Frozen/pure renderer functions, `from __future__ import annotations`, full `mypy --strict`, zero `# noqa` / `# type: ignore` / `# pragma`, zero `._conn` access, zero MCP imports, zero `innerHTML`, zero external URLs/CDNs in generated HTML, zero `.fillna(`.

## Testing Strategy

- **Framework:** `pytest` + `pytest-cov` (`--cov-branch`), 100% offline (`tmp_path` + `MockTransport` + autouse socket blocker; zero access to `data/live/` or `E:\Project CODEX\Forge-Terminal`).
- **Key Tests (`tests/test_reporter_cli.py`):**
  - `python -m catalyst_terminal.reporter_cli --help` subprocess check with `-W error::RuntimeWarning` confirming zero `runpy` pre-import warnings!
  - `io_safety.py`: rejects empty/whitespace/`.`/`..`/NUL paths, rejects symlink file and symlink ancestor dir (skipping gracefully only? No — never skip tests! On Windows if unprivileged symlink creation fails, test via monkeypatched `Path.is_symlink`, keeping zero `@pytest.mark.skip`!). Tests `csv_safe_cell` (`=`, `+`, `-`, `@`, `\t`, `\r`, leading-space variants), `sanitize_terminal_text` (ANSI CSI + `\r\n\x00\x07`), `escape_html` (`<script>`, quotes, `&`), `atomic_write_text` failure cleanup leaving target untouched.
  - `renderers.py`: verifies XSS payloads in `company_name` / `symbol` / `warning` / `flag.detail` are HTML-escaped, zero `innerHTML` / external `<script src=` / `<link href=http`, CSV payloads neutralized, JSON `allow_nan=False`, terminal banners show `[SHORT_WINDOW_EXPLORATORY]`, `[UNVERIFIED_EXPLORATORY]`, `[SURVIVORSHIP_BIAS_CAVEAT]`, `PRICE_RETURN_ONLY` vs `TRI`, and `SYNC_ERROR`/`PARTIAL_ERROR`.
  - End-to-end `cli.main(...)` tests for all 4 subcommands (`sync` with `OK` + `PARTIAL_ERROR` + `SYNC_ERROR` exit codes, `overlay` writing `.csv`/`.json`/`.html`, `triage` excluding clean/`INFO`-only holdings, `ablation` requiring `--benchmark-type` and writing `.csv`/`.json`/`.html` with exploratory banners, plus bad symlink/empty path rejected BEFORE invoking `client_factory`).
  - AST test verifying zero `_conn`, `sqlite3`, `mcp`, `bigdata`, `openai`, or `anthropic` references inside `src/catalyst_terminal/reporter_cli/`.
- **Coverage Target:** `>= 80%` branch+line coverage on changed lines, keeping project baseline (`>= 90.25%` within `0.5%` tolerance) and runtime `<= 30s`.

## Boundaries

- **Always:** Validate all paths (symlink-safe) before creating files or making HTTP calls; write every output atomically; escape HTML, neutralize CSV formulas, sanitize ANSI/control chars in terminal tables, and serialize JSON with `allow_nan=False`; keep `runner`/`cli` strictly free of `._conn` and MCP calls.
- **Ask first:** Adding CLI flags that override `DEFAULT_THRESHOLDS` in `ablation`, adding a web server/daemon, or writing into sibling repos.
- **Never:** Emit `runpy` warnings from `__main__.py`; include external CDNs or `innerHTML` in HTML outputs; silently assume `TRI` when `--benchmark-type` is omitted; expose secrets or broker keys.

## Success Criteria

1. `catalyst --help` / `python -m catalyst_terminal.reporter_cli --help` executes cleanly with zero `RuntimeWarning`s (`-W error::RuntimeWarning`).
2. All 4 subcommands (`sync`, `overlay`, `triage`, `ablation`) work end-to-end offline via injectable factories and `tmp_path`, rejecting bad/symlink paths before creating files or invoking HTTP.
3. HTML reports escape every dynamic string (`html.escape(..., quote=True)`, zero CDN/`innerHTML`), CSVs neutralize formula injection, JSON uses `allow_nan=False`, terminal tables strip ANSI/control chars and prominently surface exploratory/benchmark/`SYNC_ERROR`/`PARTIAL_ERROR` banners, and writes are atomic.
4. Zero `._conn`, `sqlite3`, or MCP imports inside `reporter_cli/`.
5. `ruff`, `mypy --strict`, `floor_guard.py`, and `pytest --cov-branch` (`>= 80%` diff, baseline preserved, `<= 30s`) all pass cleanly.

## Out of Scope (Deferred)

- Automated scheduling/cron daemon (`schtasks`/systemd) — deferred; manual on-demand CLI only.
- Live `Bigdata.com` MCP execution inside `catalyst triage` — permanently out of scope per Decision 4 (`docs/bigdata-workflow.md` owns interactive deep research).
- Standalone `events` / `as-of` / `scan` alias commands — can be added as a small V2 delta if daily ergonomics warrant them (`overlay --as-of` already provides PIT inspection).

## Open Questions

*(None remaining — `sync` exit codes `0`/`1`/`2`, offline `--universe {forge,symbols,index-csv}` + `--index-csv PATH`, timezone-aware `--as-of`, ANSI CSI/OSC/C1 stripping, and pre-`mkdir` symlink walks locked 2026-12-31.)*

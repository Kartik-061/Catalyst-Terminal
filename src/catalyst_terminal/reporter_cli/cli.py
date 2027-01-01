"""Zero-daemon argparse CLI wiring sync, overlay, triage, and ablation subcommands."""

from __future__ import annotations

import argparse
import sys
from collections.abc import Callable, Iterator, Sequence
from contextlib import AbstractContextManager, contextmanager
from dataclasses import replace
from datetime import UTC, date, datetime
from pathlib import Path
from typing import TextIO

from catalyst_terminal.ablation_audit import (
    AblationError,
    BenchmarkSeriesType,
    ExecutionFrictionConfig,
    format_ablation_json,
    load_benchmark_csv,
    load_ohlcv_directory,
    run_preregistered_ablation,
)
from catalyst_terminal.forensics_engine import ForensicsValidationError
from catalyst_terminal.nse_client import (
    DiskResponseCache,
    NseClientError,
    NseDisclosuresClient,
    NseHttpSession,
    normalize_nse_symbol,
)
from catalyst_terminal.nse_client.parsers import parse_index_constituents_csv
from catalyst_terminal.pit_store import STORE_BACKEND_ERRORS, PitStore
from catalyst_terminal.reporter_cli.io_safety import (
    CliError,
    CliValidationError,
    atomic_write_text,
    parse_aware_iso_utc,
    sanitize_terminal_text,
    validate_directory_path,
    validate_input_file_path,
    validate_output_file_path,
)
from catalyst_terminal.reporter_cli.renderers import (
    format_ablation_csv,
    format_ablation_terminal,
    format_overlay_csv,
    format_overlay_json,
    format_overlay_terminal,
    format_sync_json,
    format_sync_terminal,
    render_ablation_html,
    render_overlay_html,
)
from catalyst_terminal.watchlist_overlay import (
    OverlayError,
    SyncStatus,
    build_bigdata_triage_manifest,
    build_cohort_overlay,
    format_triage_json,
    format_triage_markdown,
    load_forge_active_holdings,
    sync_cohort,
)

DEFAULT_DB_PATH = "data/live/catalyst_pit.db"
DEFAULT_CACHE_DIR = "data/cache/nse"
DEFAULT_OUT_DIR = "data/live/reports"

ClientFactory = Callable[[Path], AbstractContextManager[NseDisclosuresClient]]
StoreFactory = Callable[[Path], AbstractContextManager[PitStore]]


@contextmanager
def _default_client_factory(cache_dir: Path) -> Iterator[NseDisclosuresClient]:
    session = NseHttpSession()
    try:
        client = NseDisclosuresClient(session=session, cache=DiskResponseCache(root=cache_dir))
        yield client
    finally:
        session.close()


@contextmanager
def _default_store_factory(db_path: Path) -> Iterator[PitStore]:
    with PitStore(db_path) as store:
        yield store


def _parse_iso_date_arg(raw: str, flag: str) -> date:
    try:
        return date.fromisoformat(raw.strip())
    except ValueError as exc:
        raise CliValidationError(f"Invalid ISO date for {flag}: {raw!r}") from exc


def _parse_symbols_arg(raw: str | None) -> tuple[str, ...]:
    if not raw or not raw.strip():
        raise CliValidationError("--symbols must provide at least one comma-separated ticker")
    parts = [normalize_nse_symbol(part) for part in raw.split(",") if part.strip()]
    if not parts:
        raise CliValidationError("--symbols must provide at least one comma-separated ticker")
    return tuple(dict.fromkeys(parts))


def _resolve_offline_symbols(args: argparse.Namespace) -> tuple[tuple[str, ...], str]:
    universe = str(args.universe)
    if universe == "forge":
        if not args.forge_dir:
            raise CliValidationError("--forge-dir is required when --universe forge")
        forge_dir = validate_directory_path(args.forge_dir, must_exist=True, create=False)
        rot_csv: Path | None = None
        if args.rotation_csv:
            rot_csv = validate_input_file_path(args.rotation_csv, suffix=".csv")
        snap = load_forge_active_holdings(forge_dir, rotation_csv=rot_csv)
        return snap.symbols, str(args.cohort_name or "forge-active")
    if universe == "symbols":
        syms = _parse_symbols_arg(args.symbols)
        return syms, str(args.cohort_name or "custom-symbols")
    if universe == "index-csv":
        if not args.index_csv:
            raise CliValidationError("--index-csv is required when --universe index-csv")
        idx_path = validate_input_file_path(args.index_csv, suffix=".csv")
        recs = parse_index_constituents_csv(
            idx_path.read_text(encoding="utf-8"),
            index_name=idx_path.stem,
        )
        return tuple(dict.fromkeys(r.symbol for r in recs)), str(args.cohort_name or idx_path.stem)
    raise CliValidationError(f"Unsupported offline universe: {universe!r}")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="catalyst",
        description="Catalyst-Terminal read-only PIT filing forensics & catalyst alerting CLI.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_sync = sub.add_parser("sync", help="Politely sync NSE filings and disclosures into PitStore")
    p_sync.add_argument("--db", default=DEFAULT_DB_PATH)
    p_sync.add_argument("--cache-dir", default=DEFAULT_CACHE_DIR)
    p_sync.add_argument("--out-dir", default=None)
    p_sync.add_argument(
        "--universe",
        choices=("midcap150", "nifty500", "forge", "symbols"),
        default="midcap150",
    )
    p_sync.add_argument(
        "--metadata-index",
        choices=("none", "midcap150", "nifty500"),
        default=None,
    )
    p_sync.add_argument("--symbols", default=None)
    p_sync.add_argument("--forge-dir", default=None)
    p_sync.add_argument("--rotation-csv", default=None)
    p_sync.add_argument("--include-governance", action="store_true")
    p_sync.add_argument("--include-legacy", action="store_true")
    p_sync.add_argument("--force-refresh", action="store_true")

    for name, help_text in (
        ("overlay", "Rank cohort forensic risks offline and write CSV/JSON/HTML reports"),
        ("triage", "Emit RISK/WATCH Bigdata.com triage manifest JSON + Markdown offline"),
    ):
        p_cmd = sub.add_parser(name, help=help_text)
        p_cmd.add_argument("--db", default=DEFAULT_DB_PATH)
        p_cmd.add_argument("--out-dir", default=DEFAULT_OUT_DIR)
        p_cmd.add_argument("--as-of", default=None)
        p_cmd.add_argument("--cohort-name", default=None)
        p_cmd.add_argument(
            "--universe",
            choices=("forge", "symbols", "index-csv"),
            default="forge",
        )
        p_cmd.add_argument("--forge-dir", default=None)
        p_cmd.add_argument("--rotation-csv", default=None)
        p_cmd.add_argument("--symbols", default=None)
        p_cmd.add_argument("--index-csv", default=None)
        if name == "triage":
            p_cmd.add_argument("--max-items", type=int, default=None)

    p_ab = sub.add_parser("ablation", help="Run locked pre-registered offline ablation audit")
    p_ab.add_argument("--db", default=DEFAULT_DB_PATH)
    p_ab.add_argument("--ohlcv-dir", required=True)
    p_ab.add_argument("--benchmark-csv", required=True)
    p_ab.add_argument(
        "--benchmark-type",
        choices=("tri", "price_return_only"),
        required=True,
    )
    p_ab.add_argument("--benchmark-name", default="NIFTY MIDCAP 150")
    p_ab.add_argument("--start", required=True)
    p_ab.add_argument("--end", required=True)
    p_ab.add_argument("--block-size", type=int, default=5)
    p_ab.add_argument("--n-resamples", type=int, default=2000)
    p_ab.add_argument("--seed", type=int, default=20261231)
    p_ab.add_argument(
        "--initial-capital",
        type=float,
        default=ExecutionFrictionConfig().initial_capital_inr,
    )
    p_ab.add_argument("--delistings-included", action="store_true")
    p_ab.add_argument("--pit-constituents-supplied", action="store_true")
    p_ab.add_argument("--out-dir", default=DEFAULT_OUT_DIR)
    return parser


def _run_sync(
    args: argparse.Namespace,
    *,
    client_factory: ClientFactory,
    store_factory: StoreFactory,
    ts_utc: datetime,
    stdout: TextIO,
) -> int:
    # Validate ALL paths and arguments strictly BEFORE creating directories or opening clients.
    db_path = validate_output_file_path(args.db, ensure_parent=False)
    cache_dir = validate_directory_path(args.cache_dir, create=False)
    out_dir: Path | None = (
        validate_directory_path(args.out_dir, create=False) if args.out_dir is not None else None
    )

    universe = str(args.universe)
    index_key: str | None = None
    metadata_index: str | None = None
    explicit_syms: tuple[str, ...] = ()
    if universe in {"midcap150", "nifty500"}:
        index_key = universe
    elif universe == "forge":
        if not args.forge_dir:
            raise CliValidationError("--forge-dir is required when --universe forge")
        forge_dir = validate_directory_path(args.forge_dir, must_exist=True, create=False)
        rot_csv = (
            validate_input_file_path(args.rotation_csv, suffix=".csv")
            if args.rotation_csv
            else None
        )
        explicit_syms = load_forge_active_holdings(forge_dir, rotation_csv=rot_csv).symbols
        raw_meta = args.metadata_index
        metadata_index = (
            "midcap150"
            if raw_meta is None
            else (None if raw_meta == "none" else str(raw_meta))
        )
    else:
        explicit_syms = _parse_symbols_arg(args.symbols)
        raw_meta = args.metadata_index
        metadata_index = None if raw_meta in (None, "none") else str(raw_meta)

    db_path.parent.mkdir(parents=True, exist_ok=True)
    cache_dir.mkdir(parents=True, exist_ok=True)
    if out_dir is not None:
        out_dir.mkdir(parents=True, exist_ok=True)

    with client_factory(cache_dir) as client, store_factory(db_path) as store:
        syms = explicit_syms
        prefetched_count = 0
        if index_key is not None:
            constituents = client.fetch_index_constituents(
                index_key, force_refresh=bool(args.force_refresh)
            )
            store.upsert_securities(constituents, updated_at_utc=ts_utc)
            prefetched_count = len(constituents)
            syms = tuple(dict.fromkeys(c.symbol for c in constituents))
        summary = sync_cohort(
            syms,
            client=client,
            store=store,
            now_utc=ts_utc,
            index_key=metadata_index if index_key is None else None,
            include_governance=bool(args.include_governance),
            include_legacy=bool(args.include_legacy),
            force_refresh=bool(args.force_refresh),
        )
        if index_key is not None:
            summary = replace(
                summary,
                index_key=index_key,
                securities_upserted=prefetched_count,
            )

    stdout.write(format_sync_terminal(summary) + "\n")
    if out_dir is not None:
        atomic_write_text(out_dir / "sync_summary.json", format_sync_json(summary))
    has_sync_err = any(r.status == SyncStatus.SYNC_ERROR for r in summary.results)
    return 1 if has_sync_err else 0


def _run_overlay(
    args: argparse.Namespace,
    *,
    store_factory: StoreFactory,
    ts_utc: datetime,
    stdout: TextIO,
) -> int:
    db_path = validate_input_file_path(args.db, suffix=None)
    out_dir = validate_directory_path(args.out_dir, create=False)
    as_of_utc = parse_aware_iso_utc(args.as_of) if args.as_of is not None else ts_utc
    symbols, cohort_name = _resolve_offline_symbols(args)
    out_dir.mkdir(parents=True, exist_ok=True)

    with store_factory(db_path) as store:
        report = build_cohort_overlay(
            symbols,
            store=store,
            as_of_utc=as_of_utc,
            cohort_name=cohort_name,
        )

    atomic_write_text(out_dir / "overlay.csv", format_overlay_csv(report))
    atomic_write_text(out_dir / "overlay.json", format_overlay_json(report))
    atomic_write_text(out_dir / "overlay.html", render_overlay_html(report))
    stdout.write(format_overlay_terminal(report) + "\n")
    return 0


def _run_triage(
    args: argparse.Namespace,
    *,
    store_factory: StoreFactory,
    ts_utc: datetime,
    stdout: TextIO,
) -> int:
    db_path = validate_input_file_path(args.db, suffix=None)
    out_dir = validate_directory_path(args.out_dir, create=False)
    as_of_utc = parse_aware_iso_utc(args.as_of) if args.as_of is not None else ts_utc
    symbols, cohort_name = _resolve_offline_symbols(args)

    with store_factory(db_path) as store:
        report = build_cohort_overlay(
            symbols,
            store=store,
            as_of_utc=as_of_utc,
            cohort_name=cohort_name,
        )
    manifest = build_bigdata_triage_manifest(report, max_items=args.max_items)
    out_dir.mkdir(parents=True, exist_ok=True)
    atomic_write_text(out_dir / "triage_manifest.json", format_triage_json(manifest))
    atomic_write_text(out_dir / "triage_queue.md", format_triage_markdown(manifest))
    stdout.write(
        f"Triage manifest written ({len(manifest.items)} flagged of {manifest.total_scanned}). "
        "Runbook: docs/bigdata-workflow.md (Bigdata.com).\n"
    )
    return 0


def _run_ablation(
    args: argparse.Namespace,
    *,
    store_factory: StoreFactory,
    stdout: TextIO,
) -> int:
    db_path = validate_input_file_path(args.db, suffix=None)
    ohlcv_dir = validate_directory_path(args.ohlcv_dir, must_exist=True, create=False)
    bench_csv = validate_input_file_path(args.benchmark_csv, suffix=".csv")
    out_dir = validate_directory_path(args.out_dir, create=False)
    start_dt = _parse_iso_date_arg(args.start, "--start")
    end_dt = _parse_iso_date_arg(args.end, "--end")
    series_type = (
        BenchmarkSeriesType.TRI
        if args.benchmark_type == "tri"
        else BenchmarkSeriesType.PRICE_RETURN_ONLY
    )
    friction_cfg = ExecutionFrictionConfig(initial_capital_inr=float(args.initial_capital))
    out_dir.mkdir(parents=True, exist_ok=True)

    valid_bars, dir_quarantined = load_ohlcv_directory(ohlcv_dir)
    benchmark = load_benchmark_csv(
        bench_csv,
        series_type=series_type,
        benchmark_name=str(args.benchmark_name),
    )
    with store_factory(db_path) as store:
        report = run_preregistered_ablation(
            store=store,
            bars_by_symbol=valid_bars,
            benchmark=benchmark,
            start_date=start_dt,
            end_date=end_dt,
            config=friction_cfg,
            block_size=int(args.block_size),
            n_resamples=int(args.n_resamples),
            seed=int(args.seed),
            delistings_included=bool(args.delistings_included),
            pit_constituents_supplied=bool(args.pit_constituents_supplied),
        )
    if dir_quarantined:
        merged_loaded = tuple(
            sorted(
                {
                    *report.data_integrity.loaded_symbols,
                    *(q.symbol for q in dir_quarantined),
                }
            )
        )
        merged_quarantined = (*report.data_integrity.quarantined, *dir_quarantined)
        report = replace(
            report,
            data_integrity=replace(
                report.data_integrity,
                loaded_symbols=merged_loaded,
                quarantined=merged_quarantined,
            ),
        )

    atomic_write_text(out_dir / "ablation.json", format_ablation_json(report))
    atomic_write_text(out_dir / "ablation.csv", format_ablation_csv(report))
    atomic_write_text(out_dir / "ablation.html", render_ablation_html(report))
    stdout.write(format_ablation_terminal(report) + "\n")
    return 0


def main(
    argv: Sequence[str] | None = None,
    *,
    client_factory: ClientFactory | None = None,
    store_factory: StoreFactory | None = None,
    now_utc: datetime | None = None,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
) -> int:
    """Execute Catalyst-Terminal CLI returning 0 (OK/PARTIAL), 1 (SYNC_ERROR), or 2 (error)."""
    out = stdout if stdout is not None else sys.stdout
    err = stderr if stderr is not None else sys.stderr
    c_factory = client_factory if client_factory is not None else _default_client_factory
    s_factory = store_factory if store_factory is not None else _default_store_factory
    ts_utc = now_utc if now_utc is not None else datetime.now(UTC)

    parser = _build_parser()
    try:
        args = parser.parse_args(list(argv) if argv is not None else None)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2

    try:
        cmd = str(args.command)
        if cmd == "sync":
            return _run_sync(
                args,
                client_factory=c_factory,
                store_factory=s_factory,
                ts_utc=ts_utc,
                stdout=out,
            )
        if cmd == "overlay":
            return _run_overlay(args, store_factory=s_factory, ts_utc=ts_utc, stdout=out)
        if cmd == "triage":
            return _run_triage(args, store_factory=s_factory, ts_utc=ts_utc, stdout=out)
        return _run_ablation(args, store_factory=s_factory, stdout=out)
    except (
        CliError,
        NseClientError,
        ForensicsValidationError,
        OverlayError,
        AblationError,
        OSError,
        ValueError,
    ) as exc:
        err.write(f"error: {sanitize_terminal_text(f'{type(exc).__name__}: {exc}')}\n")
        return 2
    except STORE_BACKEND_ERRORS as exc:
        err.write(f"error: {sanitize_terminal_text(f'{type(exc).__name__}: {exc}')}\n")
        return 2

"""Offline RED->GREEN tests for catalyst_terminal.reporter_cli (100% tmp_path)."""

from __future__ import annotations

import ast
import json
import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

from catalyst_terminal.ablation_audit.contracts import (
    BenchmarkBar,
    BenchmarkSeries,
    BenchmarkSeriesType,
    OhlcvBar,
)
from catalyst_terminal.ablation_audit.runner import run_preregistered_ablation
from catalyst_terminal.forensics_engine import (
    CompanyForensicReport,
    ForensicFlag,
    ForensicFlagSeverity,
    MetricAvailability,
    MetricResult,
    SectorRegime,
)
from catalyst_terminal.nse_client import (
    AvailabilitySource,
    ConsolidationScope,
    DiskResponseCache,
    FilingMetadata,
    FilingRevisionType,
    IntegratedFilingsBatch,
    NseDisclosuresClient,
    NseHttpSession,
    PledgeRecord,
)
from catalyst_terminal.pit_store import PitStore
from catalyst_terminal.reporter_cli.cli import main
from catalyst_terminal.reporter_cli.io_safety import (
    CliValidationError,
    atomic_write_text,
    csv_safe_cell,
    escape_html,
    sanitize_terminal_text,
    strict_json_dumps,
    validate_directory_path,
    validate_output_file_path,
)
from catalyst_terminal.reporter_cli.renderers import (
    format_ablation_csv,
    format_ablation_terminal,
    format_overlay_csv,
    format_overlay_json,
    format_overlay_terminal,
    format_sync_terminal,
    render_ablation_html,
    render_overlay_html,
)
from catalyst_terminal.watchlist_overlay.contracts import (
    CohortRiskRow,
    CohortSyncSummary,
    OverlayReport,
    SymbolSyncResult,
    SyncStatus,
)


def _utc(y: int, m: int, d: int, hh: int = 0, mm: int = 0, ss: int = 0) -> datetime:
    return datetime(y, m, d, hh, mm, ss, tzinfo=UTC)


def _trading_days(start: date, count: int) -> list[date]:
    days: list[date] = []
    cur = start
    while len(days) < count:
        if cur.weekday() < 5:
            days.append(cur)
        cur += timedelta(days=1)
    return days


def _sample_overlay_report(*, evil_text: str) -> OverlayReport:
    as_of = _utc(2026, 12, 31, 10, 0, 0)
    avail = MetricResult("m", None, MetricAvailability.UNAVAILABLE_MISSING_FACT)
    report = CompanyForensicReport(
        symbol="EVILCO",
        as_of_utc=as_of,
        sector_regime=SectorRegime.INDAS_CORPORATE,
        consolidation_scope_used="CONSOLIDATED",
        primary_period_end=date(2026, 9, 30),
        primary_seq_id="1",
        cfo_to_pat=MetricResult("cfo_to_pat", 0.25, MetricAvailability.AVAILABLE),
        cash_flow_accrual_ratio=avail,
        dso_days=avail,
        inventory_days=avail,
        debt_to_equity=avail,
        interest_coverage=avail,
        gross_npa_ratio=MetricResult("gnpa", None, MetricAvailability.EXEMPT_SECTOR),
        return_on_assets=MetricResult("roa", None, MetricAvailability.EXEMPT_SECTOR),
        consol_standalone_cfo_gap_inr=avail,
        flags=(
            ForensicFlag(
                "LOW_CFO_TO_PAT",
                ForensicFlagSeverity.RISK,
                evil_text,
                period_end=date(2026, 9, 30),
            ),
        ),
    )
    sync_sum = CohortSyncSummary(
        synced_at_utc=as_of,
        index_key="midcap150",
        securities_upserted=1,
        pledges_upserted=0,
        pledges_unmatched=0,
        batch_warnings=("event_calendar: down",),
        results=(
            SymbolSyncResult("EVILCO", SyncStatus.PARTIAL_ERROR, 1, 0, ("sast: boom",), None),
            SymbolSyncResult("DEADCO", SyncStatus.SYNC_ERROR, 0, 0, (), "HTTP 500"),
        ),
    )
    return OverlayReport(
        cohort_name=f"forge-{evil_text}",
        as_of_utc=as_of,
        rows=(
            CohortRiskRow(
                report=report,
                company_name=evil_text,
                current_isin="INE001A01001",
                risk_count=1,
                watch_count=0,
                info_count=0,
                nearest_board_meeting=date(2027, 1, 10),
                nearest_board_meeting_days=10,
                sync_status=SyncStatus.PARTIAL_ERROR,
            ),
        ),
        sync_summary=sync_sum,
    )


def test_io_safety_validators_sanitizers_and_atomic_write(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for bad in ("", "   ", ".", "..", "a\x00b.html"):
        with pytest.raises(CliValidationError):
            validate_output_file_path(bad, ensure_parent=False)
        with pytest.raises(CliValidationError):
            validate_directory_path(bad, create=False)

    # Pre-mkdir symlink check: monkeypatch Path.is_symlink to detect ancestor symlink
    # BEFORE mkdir runs!
    blocked_dir = tmp_path / "sym_ancestor" / "nested" / "out"
    orig_is_symlink = Path.is_symlink

    def fake_is_symlink(self: Path) -> bool:
        if self.name == "sym_ancestor":
            return True
        return orig_is_symlink(self)

    monkeypatch.setattr(Path, "is_symlink", fake_is_symlink)
    with pytest.raises(CliValidationError, match="symlink"):
        validate_output_file_path(blocked_dir / "report.html", ensure_parent=True)
    with pytest.raises(CliValidationError, match="symlink"):
        validate_directory_path(blocked_dir, create=True)
    assert not (tmp_path / "sym_ancestor").exists()  # mkdir MUST NOT have run!
    monkeypatch.setattr(Path, "is_symlink", orig_is_symlink)

    # CSV formula injection neutralization
    assert csv_safe_cell("=cmd|' /C calc'!A0").startswith("'")
    assert csv_safe_cell("  +1+1").startswith("'")
    assert csv_safe_cell("-100").startswith("'")
    assert csv_safe_cell("@SUM(A1)").startswith("'")
    assert csv_safe_cell("\t=1").startswith("'")
    assert csv_safe_cell("\r+2").startswith("'")
    assert csv_safe_cell("SAFE TEXT") == "SAFE TEXT"
    assert csv_safe_cell(None) == ""

    # ANSI CSI + OSC + lone ESC + C0/C1 control char stripping
    raw = "\x1b[31mRED\x1b[0m \x1b]0;TITLE\x07OSC \x1b]8;;url\x1b\\LINK \x1bX\x00\x07\x85\x9bOK"
    cleaned = sanitize_terminal_text(raw)
    assert "\x1b" not in cleaned
    assert "\x00" not in cleaned
    assert "\x07" not in cleaned
    assert "\x85" not in cleaned
    assert "\x9b" not in cleaned
    assert "RED" in cleaned and "OSC" in cleaned and "LINK" in cleaned and "OK" in cleaned

    # HTML escaping & strict JSON
    assert "&lt;script&gt;" in escape_html('<script>alert("x")</script>')
    with pytest.raises(ValueError, match="Out of range float"):
        strict_json_dumps({"x": float("nan")})

    # Atomic write preserves existing file on write failure and cleans temp file
    target = tmp_path / "atomic.txt"
    atomic_write_text(target, "v1")
    assert target.read_text(encoding="utf-8") == "v1"

    def boom_replace(_src: Any, _dst: Any) -> None:
        raise OSError("disk full")

    monkeypatch.setattr("catalyst_terminal.reporter_cli.io_safety.os.replace", boom_replace)
    with pytest.raises(OSError, match="disk full"):
        atomic_write_text(target, "v2")
    assert target.read_text(encoding="utf-8") == "v1"
    leftovers = list(tmp_path.glob(".catalyst_*.tmp"))
    assert leftovers == []


def test_renderers_xss_csv_banners_and_no_cdn_or_innerhtml() -> None:
    evil = '=cmd|<script>alert("xss")</script>\x1b[31m\x1b]0;pwn\x07\nROW'
    overlay = _sample_overlay_report(evil_text=evil)

    html_out = render_overlay_html(overlay)
    assert "<script>alert" not in html_out
    assert "&lt;script&gt;" in html_out
    assert "innerHTML" not in html_out
    assert "http://" not in html_out
    assert "https://" not in html_out
    assert "PARTIAL_ERROR" in html_out
    assert "SYNC_ERROR" in html_out

    csv_out = format_overlay_csv(overlay)
    assert "'=cmd|" in csv_out

    json_out = json.loads(format_overlay_json(overlay))
    assert json_out["rows"][0]["symbol"] == "EVILCO"

    term_out = format_overlay_terminal(overlay)
    assert "\x1b" not in term_out
    assert "PARTIAL_ERROR" in term_out
    assert "SYNC_ERROR" in term_out

    sync_sum = overlay.sync_summary
    assert sync_sum is not None
    sync_term = format_sync_terminal(sync_sum)
    assert "SYNC_ERROR" in sync_term
    assert "PARTIAL_ERROR" in sync_term

    # Ablation renderer banners ([SHORT_WINDOW_EXPLORATORY], UNVERIFIED_EXPLORATORY,
    # PRICE_RETURN_ONLY)
    dates = _trading_days(date(2026, 1, 1), 30)
    bars = {
        "AAA": tuple(
            OhlcvBar(
                "AAA",
                d,
                100.0 + i * 0.2,
                102.0 + i * 0.2,
                99.0 + i * 0.2,
                100.5 + i * 0.2,
                1000.0,
            )
            for i, d in enumerate(dates)
        )
    }
    bench = BenchmarkSeries(
        name="NIFTY MIDCAP 150",
        series_type=BenchmarkSeriesType.PRICE_RETURN_ONLY,
        bars=tuple(BenchmarkBar(d, close=1000.0 + i) for i, d in enumerate(dates)),
    )
    with PitStore(":memory:") as store:
        ab_report = run_preregistered_ablation(
            store=store,
            bars_by_symbol=bars,
            benchmark=bench,
            start_date=dates[0],
            end_date=dates[-1],
            n_resamples=1000,
        )
    ab_term = format_ablation_terminal(ab_report)
    assert "UNVERIFIED_EXPLORATORY" in ab_term
    assert "[SHORT_WINDOW_EXPLORATORY]" in ab_term
    assert "[SURVIVORSHIP_BIAS_CAVEAT]" in ab_term
    assert "PRICE_RETURN_ONLY" in ab_term

    ab_html = render_ablation_html(ab_report)
    assert "UNVERIFIED_EXPLORATORY" in ab_html
    assert "[SHORT_WINDOW_EXPLORATORY]" in ab_html
    assert "PRICE_RETURN_ONLY" in ab_html
    assert "innerHTML" not in ab_html
    assert "http://" not in ab_html
    assert "https://" not in ab_html

    ab_csv = format_ablation_csv(ab_report)
    assert "H0_BASELINE" in ab_csv
    assert "H5_FULL_OVERLAY" in ab_csv


def test_cli_end_to_end_sync_overlay_triage_ablation_and_guards(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import io

    db_path = tmp_path / "pit.db"
    cache_dir = tmp_path / "cache"
    out_dir = tmp_path / "reports"
    forge_dir = tmp_path / "forge_records"
    forge_dir.mkdir()
    (forge_dir / "2026-10-06-seed.csv").write_text(
        "symbol,qty,entry_price\nRISKY,1.0,100\nCLEAN,1.0,100\n",
        encoding="utf-8",
    )
    index_csv = tmp_path / "index.csv"
    index_csv.write_text(
        "Company Name,Industry,Symbol,Series,ISIN Code\n"
        "Risky Ltd.,Capital Goods,RISKY,EQ,INE001A01001\n"
        "Clean Ltd.,Information Technology,CLEAN,EQ,INE002A01001\n",
        encoding="utf-8",
    )

    fail_flag = {"fail_risky": False}

    def handler(req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        if req.url.path.startswith("/companies-listing/") or req.url.path.startswith(
            "/get-quotes/"
        ):
            return httpx.Response(200, text="<html>ok</html>")
        if "symbol=RISKY" in url and fail_flag["fail_risky"]:
            return httpx.Response(500, text="core fail")
        if "integrated-filing-results" in url:
            return httpx.Response(200, json={"size": 50, "page": 1, "totalCount": 0, "data": []})
        if "corporate-sast-reg29" in url and "symbol=CLEAN" in url:
            return httpx.Response(500, text="optional warn")
        if "corporate-pledgedata" in url or "event-calendar" in url:
            return httpx.Response(200, json=[])
        return httpx.Response(200, json={"data": []} if ("pit" in url or "sast" in url) else [])

    @contextmanager
    def make_client(c_dir: Path) -> Iterator[NseDisclosuresClient]:
        with httpx.Client(transport=httpx.MockTransport(handler)) as http_client:
            client = NseDisclosuresClient(
                session=NseHttpSession(
                    http_client=http_client,
                    min_request_interval_seconds=0.0,
                    max_retries=0,
                ),
                cache=DiskResponseCache(root=c_dir),
            )
            yield client

    @contextmanager
    def make_store(path: Path) -> Iterator[PitStore]:
        with PitStore(path) as store:
            yield store

    # 1. sync with PARTIAL_ERROR only -> exit code 0!
    stdout, stderr = io.StringIO(), io.StringIO()
    rc = main(
        [
            "sync",
            "--db",
            str(db_path),
            "--cache-dir",
            str(cache_dir),
            "--out-dir",
            str(out_dir),
            "--universe",
            "forge",
            "--forge-dir",
            str(forge_dir),
        ],
        client_factory=make_client,
        store_factory=make_store,
        now_utc=_utc(2026, 12, 31, 10, 0, 0),
        stdout=stdout,
        stderr=stderr,
    )
    assert rc == 0, stderr.getvalue()
    assert "PARTIAL_ERROR" in stdout.getvalue()
    assert (out_dir / "sync_summary.json").is_file()

    # 2. sync with core SYNC_ERROR -> exit code 1!
    fail_flag["fail_risky"] = True
    stdout, stderr = io.StringIO(), io.StringIO()
    rc_err = main(
        [
            "sync",
            "--db",
            str(db_path),
            "--cache-dir",
            str(cache_dir),
            "--universe",
            "symbols",
            "--symbols",
            "RISKY,CLEAN",
            "--force-refresh",
        ],
        client_factory=make_client,
        store_factory=make_store,
        now_utc=_utc(2026, 12, 31, 10, 0, 0),
        stdout=stdout,
        stderr=stderr,
    )
    assert rc_err == 1
    assert "SYNC_ERROR" in stdout.getvalue()

    # Seed RISKY pledge so triage actually flags RISKY and excludes CLEAN
    with PitStore(db_path) as store:
        store.upsert_pledges(
            (
                PledgeRecord(
                    "Risky Ltd.",
                    date(2026, 9, 30),
                    _utc(2026, 12, 20),
                    100,
                    50,
                    50.0,
                    30.0,
                    15,
                    15.0,
                    symbol="RISKY",
                    normalized_company_name="RISKY",
                ),
            )
        )
        store.ingest_integrated_batch(
            IntegratedFilingsBatch(
                "CLEAN",
                (
                    FilingMetadata(
                        "c1",
                        "CLEAN",
                        "Clean Ltd.",
                        "financials",
                        FilingRevisionType.ORIGINAL,
                        ConsolidationScope.CONSOLIDATED,
                        date(2026, 9, 30),
                        False,
                        _utc(2026, 10, 20),
                        None,
                        _utc(2026, 10, 20),
                        _utc(2026, 10, 20),
                        AvailabilitySource.BROADCAST,
                        None,
                        None,
                        None,
                        False,
                    ),
                ),
                {},
                (),
                0,
                (),
                False,
            ),
            ingested_at_utc=_utc(2026, 12, 31, 10, 0, 0),
        )

    # 3. overlay with --universe index-csv & aware --as-of
    stdout, stderr = io.StringIO(), io.StringIO()
    rc_ov = main(
        [
            "overlay",
            "--db",
            str(db_path),
            "--universe",
            "index-csv",
            "--index-csv",
            str(index_csv),
            "--as-of",
            "2026-12-31T15:30:00+05:30",
            "--out-dir",
            str(out_dir / "ov"),
        ],
        store_factory=make_store,
        stdout=stdout,
        stderr=stderr,
    )
    assert rc_ov == 0, stderr.getvalue()
    assert (out_dir / "ov" / "overlay.csv").is_file()
    assert (out_dir / "ov" / "overlay.json").is_file()
    assert (out_dir / "ov" / "overlay.html").is_file()

    # Naive --as-of MUST fail with exit code 2!
    stdout, stderr = io.StringIO(), io.StringIO()
    rc_naive = main(
        [
            "overlay",
            "--db",
            str(db_path),
            "--universe",
            "symbols",
            "--symbols",
            "RISKY",
            "--as-of",
            "2026-12-31T10:00:00",
            "--out-dir",
            str(out_dir / "ov2"),
        ],
        store_factory=make_store,
        stdout=stdout,
        stderr=stderr,
    )
    assert rc_naive == 2
    assert "timezone" in stderr.getvalue().lower()

    # 4. triage writes manifest JSON + markdown strictly for RISK/WATCH
    stdout, stderr = io.StringIO(), io.StringIO()
    rc_tr = main(
        [
            "triage",
            "--db",
            str(db_path),
            "--universe",
            "forge",
            "--forge-dir",
            str(forge_dir),
            "--as-of",
            "2026-12-31T10:00:00Z",
            "--out-dir",
            str(out_dir / "tr"),
        ],
        store_factory=make_store,
        stdout=stdout,
        stderr=stderr,
    )
    assert rc_tr == 0, stderr.getvalue()
    manifest = json.loads((out_dir / "tr" / "triage_manifest.json").read_text(encoding="utf-8"))
    assert [i["symbol"] for i in manifest["items"]] == ["RISKY"]
    assert (out_dir / "tr" / "triage_queue.md").is_file()

    # 5. ablation writes JSON/CSV/HTML offline with mandatory --benchmark-type
    ohlcv_dir = tmp_path / "ohlcv"
    ohlcv_dir.mkdir()
    dates = _trading_days(date(2026, 1, 1), 35)
    (ohlcv_dir / "RISKY.csv").write_text(
        "date,open,close\n" + "\n".join(f"{d.isoformat()},100,101" for d in dates) + "\n",
        encoding="utf-8",
    )
    (ohlcv_dir / "SPLITCO.csv").write_text(
        f"date,open,close\n{dates[0].isoformat()},100,100\n{dates[1].isoformat()},10,10\n",
        encoding="utf-8",
    )
    bench_csv = tmp_path / "bench.csv"
    bench_csv.write_text(
        "date,close\n" + "\n".join(f"{d.isoformat()},1000" for d in dates) + "\n",
        encoding="utf-8",
    )
    stdout, stderr = io.StringIO(), io.StringIO()
    rc_ab = main(
        [
            "ablation",
            "--db",
            str(db_path),
            "--ohlcv-dir",
            str(ohlcv_dir),
            "--benchmark-csv",
            str(bench_csv),
            "--benchmark-type",
            "price_return_only",
            "--start",
            dates[0].isoformat(),
            "--end",
            dates[-1].isoformat(),
            "--n-resamples",
            "1000",
            "--out-dir",
            str(out_dir / "ab"),
        ],
        store_factory=make_store,
        stdout=stdout,
        stderr=stderr,
    )
    assert rc_ab == 0, stderr.getvalue()
    assert "UNVERIFIED_EXPLORATORY" in stdout.getvalue()
    assert (out_dir / "ab" / "ablation.json").is_file()
    assert (out_dir / "ab" / "ablation.csv").is_file()
    assert (out_dir / "ab" / "ablation.html").is_file()
    ab_payload = json.loads((out_dir / "ab" / "ablation.json").read_text(encoding="utf-8"))
    assert any(q["symbol"] == "SPLITCO" for q in ab_payload["data_integrity"]["quarantined"])

    # Symlink out-dir rejected BEFORE invoking client_factory!
    called = {"count": 0}

    @contextmanager
    def spy_client(_c: Path) -> Iterator[NseDisclosuresClient]:
        called["count"] += 1
        with make_client(_c) as client:
            yield client

    orig_is_symlink = Path.is_symlink

    def fake_sym(self: Path) -> bool:
        return self.name == "evil_sym" or orig_is_symlink(self)

    monkeypatch.setattr(Path, "is_symlink", fake_sym)
    rc_sym = main(
        [
            "sync",
            "--db",
            str(db_path),
            "--cache-dir",
            str(cache_dir),
            "--out-dir",
            str(tmp_path / "evil_sym"),
            "--universe",
            "symbols",
            "--symbols",
            "RISKY",
        ],
        client_factory=spy_client,
        store_factory=make_store,
        stdout=io.StringIO(),
        stderr=io.StringIO(),
    )
    monkeypatch.setattr(Path, "is_symlink", orig_is_symlink)
    assert rc_sym == 2
    assert called["count"] == 0


def test_python_module_entrypoint_zero_runtime_warnings() -> None:
    proc = subprocess.run(
        [
            sys.executable,
            "-W",
            "error::RuntimeWarning",
            "-m",
            "catalyst_terminal.reporter_cli",
            "--help",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "sync" in proc.stdout
    assert "overlay" in proc.stdout
    assert "triage" in proc.stdout
    assert "ablation" in proc.stdout


def test_reporter_cli_has_no_conn_sqlite_or_mcp_imports() -> None:
    mod_dir = Path(__file__).parent.parent / "src" / "catalyst_terminal" / "reporter_cli"
    banned = {"sqlite3", "mcp", "bigdata", "openai", "anthropic"}
    for py_file in mod_dir.rglob("*.py"):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert alias.name.split(".")[0] not in banned
            if isinstance(node, ast.ImportFrom) and node.module:
                assert node.module.split(".")[0] not in banned
            if isinstance(node, ast.Attribute):
                assert node.attr != "_conn"


def test_io_safety_input_validation_and_parse_aware_iso_utc(tmp_path: Path) -> None:
    from catalyst_terminal.reporter_cli.io_safety import (
        parse_aware_iso_utc,
        validate_input_file_path,
    )

    bad_file = tmp_path / "notes.txt"
    bad_file.write_text("hi", encoding="utf-8")
    with pytest.raises(CliValidationError, match=r"\.csv"):
        validate_input_file_path(bad_file, suffix=".csv")
    with pytest.raises(CliValidationError, match="does not exist"):
        validate_input_file_path(tmp_path / "missing.csv", suffix=".csv")

    assert parse_aware_iso_utc("2026-12-31T15:30:00+05:30") == _utc(2026, 12, 31, 10, 0, 0)
    assert parse_aware_iso_utc("2026-12-31T10:00:00Z") == _utc(2026, 12, 31, 10, 0, 0)
    with pytest.raises(CliValidationError, match="non-empty"):
        parse_aware_iso_utc("   ")
    with pytest.raises(CliValidationError, match="Invalid ISO-8601"):
        parse_aware_iso_utc("not-a-date")
    with pytest.raises(CliValidationError, match="timezone offset"):
        parse_aware_iso_utc("2026-12-31T10:00:00")


def test_sync_midcap150_force_refresh_fetches_index_csv_once(tmp_path: Path) -> None:
    import io

    index_hits = {"count": 0}

    def handler(req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        if req.url.path.startswith("/companies-listing/") or req.url.path.startswith(
            "/get-quotes/"
        ):
            return httpx.Response(200, text="<html>ok</html>")
        if "ind_niftymidcap150list.csv" in url:
            index_hits["count"] += 1
            return httpx.Response(
                200,
                text=(
                    "Company Name,Industry,Symbol,Series,ISIN Code\n"
                    "Alpha Ltd.,Capital Goods,ALPHA,EQ,INE001A01001\n"
                ),
            )
        if "integrated-filing-results" in url:
            return httpx.Response(200, json={"size": 50, "page": 1, "totalCount": 0, "data": []})
        return httpx.Response(200, json={"data": []} if ("pit" in url or "sast" in url) else [])

    @contextmanager
    def make_client(c_dir: Path) -> Iterator[NseDisclosuresClient]:
        with httpx.Client(transport=httpx.MockTransport(handler)) as http_client:
            yield NseDisclosuresClient(
                session=NseHttpSession(
                    http_client=http_client,
                    min_request_interval_seconds=0.0,
                    max_retries=0,
                ),
                cache=DiskResponseCache(root=c_dir),
            )

    @contextmanager
    def make_store(path: Path) -> Iterator[PitStore]:
        with PitStore(path) as store:
            yield store

    out_dir = tmp_path / "out"
    rc = main(
        [
            "sync",
            "--db",
            str(tmp_path / "pit.db"),
            "--cache-dir",
            str(tmp_path / "cache"),
            "--out-dir",
            str(out_dir),
            "--universe",
            "midcap150",
            "--force-refresh",
        ],
        client_factory=make_client,
        store_factory=make_store,
        now_utc=_utc(2026, 12, 31, 10, 0, 0),
        stdout=io.StringIO(),
        stderr=io.StringIO(),
    )
    assert rc == 0
    assert index_hits["count"] == 1
    payload = json.loads((out_dir / "sync_summary.json").read_text(encoding="utf-8"))
    assert payload["index_key"] == "midcap150"
    assert payload["securities_upserted"] == 1


def test_sync_forge_metadata_index_defaults_and_nonfatal_failure(tmp_path: Path) -> None:
    import io

    forge_dir = tmp_path / "forge"
    forge_dir.mkdir()
    (forge_dir / "2026-10-06-seed.csv").write_text(
        "symbol,qty,entry_price\nGROWW,1.0,100\n",
        encoding="utf-8",
    )
    order: list[str] = []
    fail_index = {"flag": False}

    def handler(req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        if req.url.path.startswith("/companies-listing/") or req.url.path.startswith(
            "/get-quotes/"
        ):
            return httpx.Response(200, text="<html>ok</html>")
        if "ind_niftymidcap150list.csv" in url:
            order.append("index_midcap150")
            if fail_index["flag"]:
                return httpx.Response(503, text="down")
            return httpx.Response(
                200,
                text=(
                    "Company Name,Industry,Symbol,Series,ISIN Code\n"
                    "Billionbrains Garage Ventures Ltd.,Financial Services,GROWW,EQ,INE0HOQ01053\n"
                ),
            )
        if "ind_nifty500list.csv" in url:
            order.append("index_nifty500")
            return httpx.Response(
                200,
                text=(
                    "Company Name,Industry,Symbol,Series,ISIN Code\n"
                    "Billionbrains Garage Ventures Ltd.,Financial Services,GROWW,EQ,INE0HOQ01053\n"
                ),
            )
        if "corporate-pledgedata" in url:
            order.append("pledge")
            return httpx.Response(200, json=[])
        if "integrated-filing-results" in url:
            return httpx.Response(200, json={"size": 50, "page": 1, "totalCount": 0, "data": []})
        return httpx.Response(200, json={"data": []} if ("pit" in url or "sast" in url) else [])

    @contextmanager
    def make_client(c_dir: Path) -> Iterator[NseDisclosuresClient]:
        with httpx.Client(transport=httpx.MockTransport(handler)) as http_client:
            yield NseDisclosuresClient(
                session=NseHttpSession(
                    http_client=http_client,
                    min_request_interval_seconds=0.0,
                    max_retries=0,
                ),
                cache=DiskResponseCache(root=c_dir),
            )

    @contextmanager
    def make_store(path: Path) -> Iterator[PitStore]:
        with PitStore(path) as store:
            yield store

    # Default on --universe forge fetches midcap150 strictly BEFORE pledge:all!
    out_def = tmp_path / "out_def"
    rc = main(
        [
            "sync",
            "--db",
            str(tmp_path / "def.db"),
            "--cache-dir",
            str(tmp_path / "c1"),
            "--out-dir",
            str(out_def),
            "--universe",
            "forge",
            "--forge-dir",
            str(forge_dir),
        ],
        client_factory=make_client,
        store_factory=make_store,
        now_utc=_utc(2026, 12, 31, 10, 0, 0),
        stdout=io.StringIO(),
        stderr=io.StringIO(),
    )
    assert rc == 0
    assert order == ["index_midcap150", "pledge"]
    p_def = json.loads((out_def / "sync_summary.json").read_text(encoding="utf-8"))
    assert p_def["securities_upserted"] == 1

    # Explicit --metadata-index none skips index CSV
    order.clear()
    rc_none = main(
        [
            "sync",
            "--db",
            str(tmp_path / "none.db"),
            "--cache-dir",
            str(tmp_path / "c2"),
            "--universe",
            "forge",
            "--forge-dir",
            str(forge_dir),
            "--metadata-index",
            "none",
        ],
        client_factory=make_client,
        store_factory=make_store,
        now_utc=_utc(2026, 12, 31, 10, 0, 0),
        stdout=io.StringIO(),
        stderr=io.StringIO(),
    )
    assert rc_none == 0
    assert order == ["pledge"]

    # --universe symbols defaults to none; --metadata-index nifty500 fetches nifty500 once
    order.clear()
    rc_sym_n500 = main(
        [
            "sync",
            "--db",
            str(tmp_path / "sym.db"),
            "--cache-dir",
            str(tmp_path / "c3"),
            "--universe",
            "symbols",
            "--symbols",
            "GROWW",
            "--metadata-index",
            "nifty500",
        ],
        client_factory=make_client,
        store_factory=make_store,
        now_utc=_utc(2026, 12, 31, 10, 0, 0),
        stdout=io.StringIO(),
        stderr=io.StringIO(),
    )
    assert rc_sym_n500 == 0
    assert order == ["index_nifty500", "pledge"]

    # Index fetch failure is non-fatal batch_warnings
    fail_index["flag"] = True
    out_warn = tmp_path / "out_warn"
    rc_warn = main(
        [
            "sync",
            "--db",
            str(tmp_path / "warn.db"),
            "--cache-dir",
            str(tmp_path / "c4"),
            "--out-dir",
            str(out_warn),
            "--universe",
            "forge",
            "--forge-dir",
            str(forge_dir),
        ],
        client_factory=make_client,
        store_factory=make_store,
        now_utc=_utc(2026, 12, 31, 10, 0, 0),
        stdout=io.StringIO(),
        stderr=io.StringIO(),
    )
    assert rc_warn == 0
    p_warn = json.loads((out_warn / "sync_summary.json").read_text(encoding="utf-8"))
    assert any("index_csv(midcap150)" in w for w in p_warn["batch_warnings"])


def test_cli_ablation_initial_capital_flag_and_validation(tmp_path: Path) -> None:
    import io

    db_path = tmp_path / "pit.db"
    with PitStore(db_path):
        pass
    ohlcv_dir = tmp_path / "ohlcv"
    ohlcv_dir.mkdir()
    dates = _trading_days(date(2026, 1, 1), 35)
    (ohlcv_dir / "AAA.csv").write_text(
        "date,open,close\n" + "\n".join(f"{d.isoformat()},5000,5010" for d in dates) + "\n",
        encoding="utf-8",
    )
    bench_csv = tmp_path / "bench.csv"
    bench_csv.write_text(
        "date,close\n" + "\n".join(f"{d.isoformat()},1000" for d in dates) + "\n",
        encoding="utf-8",
    )

    @contextmanager
    def make_store(path: Path) -> Iterator[PitStore]:
        with PitStore(path) as store:
            yield store

    for bad_cap in ("0", "-100", "nan"):
        rc_bad = main(
            [
                "ablation",
                "--db",
                str(db_path),
                "--ohlcv-dir",
                str(ohlcv_dir),
                "--benchmark-csv",
                str(bench_csv),
                "--benchmark-type",
                "price_return_only",
                "--start",
                dates[0].isoformat(),
                "--end",
                dates[-1].isoformat(),
                "--initial-capital",
                bad_cap,
                "--n-resamples",
                "1000",
                "--out-dir",
                str(tmp_path / "bad"),
            ],
            store_factory=make_store,
            stdout=io.StringIO(),
            stderr=io.StringIO(),
        )
        assert rc_bad == 2

    out_ok = tmp_path / "ok"
    rc_ok = main(
        [
            "ablation",
            "--db",
            str(db_path),
            "--ohlcv-dir",
            str(ohlcv_dir),
            "--benchmark-csv",
            str(bench_csv),
            "--benchmark-type",
            "price_return_only",
            "--start",
            dates[0].isoformat(),
            "--end",
            dates[-1].isoformat(),
            "--initial-capital",
            "10000000",
            "--n-resamples",
            "1000",
            "--out-dir",
            str(out_ok),
        ],
        store_factory=make_store,
        stdout=io.StringIO(),
        stderr=io.StringIO(),
    )
    assert rc_ok == 0
    payload = json.loads((out_ok / "ablation.json").read_text(encoding="utf-8"))
    eq_day0 = payload["hypotheses"][0]["stress_results"][0]["equity_curve"][0]["after_tax_equity"]
    assert eq_day0 == 10_000_000.0


def test_v1_3_io_safety_windows_paths_csv_crlf_bidi_and_cli_sqlite_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import io
    import sqlite3

    from catalyst_terminal.reporter_cli.io_safety import (
        atomic_write_text,
        csv_safe_cell,
        sanitize_terminal_text,
        validate_output_file_path,
    )

    # A-M5: Windows drive-relative, ADS, reserved device names, and junctions
    for bad in ("C:report.html", "report.html:ads", "CON.html", "NUL"):
        with pytest.raises(CliValidationError):
            validate_output_file_path(bad, ensure_parent=False)

    junc_dir = tmp_path / "junc_target"
    junc_dir.mkdir()
    orig_is_junction = Path.is_junction

    def fake_junc(self: Path) -> bool:
        return self == junc_dir or orig_is_junction(self)

    monkeypatch.setattr(Path, "is_junction", fake_junc)
    with pytest.raises(CliValidationError, match=r"symlink|junction"):
        validate_output_file_path(junc_dir / "out.html", ensure_parent=False)
    monkeypatch.setattr(Path, "is_junction", orig_is_junction)

    # A-M6: exact CRLF preserved (no double \r\r\n on Windows)
    csv_out = tmp_path / "exact.csv"
    atomic_write_text(csv_out, "a,b\r\n1,2\r\n")
    assert csv_out.read_bytes() == b"a,b\r\n1,2\r\n"

    # CSV edge prefixes + bidi / C1 stripping
    assert csv_safe_cell("\u200b=1+1").startswith("'")
    assert csv_safe_cell("\ufeff=1+1").startswith("'")
    assert csv_safe_cell("\nfoo").startswith("'")
    assert csv_safe_cell("|cmd").startswith("'")
    assert csv_safe_cell("%COMSPEC%").startswith("'")
    cleaned = sanitize_terminal_text("\x9b31mHI\x9bm \x1b]0;UNTERM AB\u202eCD")
    assert "\x9b" not in cleaned
    assert "\u202e" not in cleaned
    assert "31m" not in cleaned
    assert "UNTERM" not in cleaned

    # A-M7: sqlite3.Error caught cleanly returning exit 2 + no dir created on bad --as-of
    db_path = tmp_path / "corrupt.db"
    db_path.write_text("not a db", encoding="utf-8")

    @contextmanager
    def bad_store(_p: Path) -> Iterator[PitStore]:
        raise sqlite3.DatabaseError("file is not a database")

    stderr = io.StringIO()
    rc_db = main(
        [
            "overlay",
            "--db",
            str(db_path),
            "--universe",
            "symbols",
            "--symbols",
            "AAA",
            "--out-dir",
            str(tmp_path / "out_db_err"),
        ],
        store_factory=bad_store,
        stdout=io.StringIO(),
        stderr=stderr,
    )
    assert rc_db == 2
    assert "DatabaseError" in stderr.getvalue()

    never_created = tmp_path / "should_not_exist"
    rc_bad_asof = main(
        [
            "overlay",
            "--db",
            str(db_path),
            "--universe",
            "symbols",
            "--symbols",
            "AAA",
            "--as-of",
            "2026-12-31T10:00:00",
            "--out-dir",
            str(never_created),
        ],
        store_factory=bad_store,
        stdout=io.StringIO(),
        stderr=io.StringIO(),
    )
    assert rc_bad_asof == 2
    assert not never_created.exists()


def test_io_safety_drive_relative_check_posix_and_windows() -> None:
    from pathlib import PurePosixPath, PureWindowsPath

    from catalyst_terminal.reporter_cli.io_safety import _check_drive_relative

    # Valid POSIX absolute path must pass under os_name="posix"
    posix_abs = PurePosixPath("/tmp/pytest-of-runner/pytest-0/out.html")
    _check_drive_relative(posix_abs, str(posix_abs), os_name="posix")

    # Windows drive-relative and root-relative paths must raise under os_name="nt"
    for bad in (PureWindowsPath("C:report.html"), PureWindowsPath(r"\report.html")):
        with pytest.raises(CliValidationError, match="Drive-relative"):
            _check_drive_relative(bad, str(bad), os_name="nt")

    # Valid Windows absolute path must pass under os_name="nt"
    win_abs = PureWindowsPath(r"C:\tmp\report.html")
    _check_drive_relative(win_abs, str(win_abs), os_name="nt")

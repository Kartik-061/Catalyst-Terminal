"""RED->GREEN offline tests for catalyst_terminal.watchlist_overlay (100% tmp_path)."""

from __future__ import annotations

import ast
import json
from datetime import UTC, date, datetime
from pathlib import Path

import httpx
import pytest

from catalyst_terminal.nse_client import (
    AvailabilitySource,
    BoardMeetingRecord,
    ConsolidationScope,
    DiskResponseCache,
    FilingMetadata,
    FilingRevisionType,
    FilingTaxonomy,
    IndexConstituentRecord,
    IntegratedFilingsBatch,
    NseDisclosuresClient,
    NseHttpSession,
    PledgeRecord,
    XbrlFactRecord,
)
from catalyst_terminal.pit_store import PitStore
from catalyst_terminal.watchlist_overlay import (
    OverlayValidationError,
    SyncStatus,
    build_bigdata_triage_manifest,
    build_cohort_overlay,
    format_triage_json,
    format_triage_markdown,
    load_forge_active_holdings,
    sync_cohort,
)
from catalyst_terminal.watchlist_overlay.contracts import TriageItem, TriageManifest


def _utc(y: int, m: int, d: int, hh: int = 0, mm: int = 0, ss: int = 0) -> datetime:
    return datetime(y, m, d, hh, mm, ss, tzinfo=UTC)


def test_forge_loader_strips_comments_preserves_tickers_and_handles_rounding(
    tmp_path: Path,
) -> None:
    rec = tmp_path / "records"
    rec.mkdir()
    (rec / "2026-10-06-seed.csv").write_text(
        "# Quantities are rounded to 2 decimals in the log\n"
        "symbol,qty,entry_price\n"
        "GVT&D,0.78,4278.50\n"
        "NAM-INDIA,3.10,1070.30\n"
        "COFORGE,1.80,1843.00\n",
        encoding="utf-8",
    )
    (rec / "2026-10-30-rotation.csv").write_text(
        "date,symbol,side,qty,price\n"
        "2026-10-30,NAM-INDIA,SELL,3.09,906.00\n"  # remaining 0.01 <= 0.02 clears!
        "2026-10-30,MARICO,BUY,3.58,804.00\n",
        encoding="utf-8",
    )
    rot2 = rec / "2026-11-30-rotation.csv"
    rot2.write_text(
        "date,symbol,side,qty,price\n2026-11-30,GVT&D,SELL,0.78,4298.10\n",
        encoding="utf-8",
    )
    snap_latest = load_forge_active_holdings(rec)
    assert snap_latest.symbols == ("COFORGE", "MARICO")
    assert snap_latest.source_files == (
        "2026-10-06-seed.csv",
        "2026-10-30-rotation.csv",
        "2026-11-30-rotation.csv",
    )

    # Pin earlier rotation CSV
    snap_oct = load_forge_active_holdings(rec, rotation_csv=rec / "2026-10-30-rotation.csv")
    assert snap_oct.symbols == ("COFORGE", "GVT&D", "MARICO")

    # Reject unknown SELL ticker, non-CSV file, and bad filename
    bad_dir = tmp_path / "bad"
    bad_dir.mkdir()
    (bad_dir / "2026-10-06-seed.csv").write_text("symbol,qty,entry_price\nAAA,1.0,10\n")
    (bad_dir / "2026-10-30-rotation.csv").write_text(
        "date,symbol,side,qty,price\n2026-10-30,ZZZ,SELL,1,10\n"
    )
    with pytest.raises(OverlayValidationError, match="unknown"):
        load_forge_active_holdings(bad_dir)

    db_fake = rec / "forge.db"
    db_fake.write_text("nope", encoding="utf-8")
    with pytest.raises(OverlayValidationError, match=r"\.csv"):
        load_forge_active_holdings(rec, rotation_csv=db_fake)

    bad_name = rec / "notes.csv"
    bad_name.write_text("a,b\n1,2\n", encoding="utf-8")
    with pytest.raises(OverlayValidationError, match=r"pattern|naming"):
        load_forge_active_holdings(rec, rotation_csv=bad_name)


def test_sync_cohort_batch_once_skip_archived_nonfatal_calendar_and_error_isolation(
    tmp_path: Path,
    nse_fixtures_dir: Path,
) -> None:
    coforge_xml = (nse_fixtures_dir / "coforge_q2fy27.xml").read_bytes()
    quote_ok = (nse_fixtures_dir / "nextapi_quote_coforge.json").read_text(encoding="utf-8")
    pledge_ok = (nse_fixtures_dir / "pledge_data_coforge.json").read_text(encoding="utf-8")
    bm_ok = (nse_fixtures_dir / "board_meetings_coforge.json").read_text(encoding="utf-8")
    xbrl_url = "https://nsearchives.nseindia.in/corporate/xbrl/INTEGRATED_FILING_INDAS_1_WEB.xml"

    counts = {"pledge": 0, "index": 0, "calendar": 0, "xbrl": 0}

    def handler(req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        if req.url.path.startswith("/companies-listing/") or req.url.path.startswith(
            "/get-quotes/"
        ):
            return httpx.Response(200, text="<html>ok</html>")
        if "ind_niftymidcap150list.csv" in url:
            counts["index"] += 1
            return httpx.Response(
                200,
                text=(
                    "Company Name,Industry,Symbol,Series,ISIN Code\n"
                    "Coforge Ltd.,Information Technology,COFORGE,EQ,INE591G01025\n"
                    "Partial Co Ltd.,Capital Goods,PARTCO,EQ,INE000A01001\n"
                    "Fail Co Ltd.,Capital Goods,FAILCO,EQ,INE000A01002\n"
                ),
            )
        if "corporate-pledgedata" in url:
            counts["pledge"] += 1
            return httpx.Response(200, text=pledge_ok)
        if "event-calendar" in url:
            counts["calendar"] += 1
            return httpx.Response(503, text="down")  # non-fatal batch warning!
        if "symbol=FAILCO" in url:
            return httpx.Response(500, text="core failed")
        if "symbol=PARTCO" in url:
            if "functionName=getSymbolData" in url:
                return httpx.Response(
                    200,
                    json={
                        "equityResponse": [
                            {
                                "metaData": {
                                    "symbol": "PARTCO",
                                    "companyName": "Partial Co Ltd.",
                                    "isinCode": "INE000A01001",
                                    "closePrice": 100.0,
                                },
                                "lastUpdateTime": "31-Dec-2026 16:00:00",
                            }
                        ]
                    },
                )
            if "integrated-filing-results" in url:
                return httpx.Response(
                    200, json={"size": 50, "page": 1, "totalCount": 0, "data": []}
                )
            if "corporate-sast-reg29" in url:
                return httpx.Response(500, text="optional boom")
            return httpx.Response(200, json={"data": []} if ("pit" in url or "sast" in url) else [])
        # COFORGE
        if "functionName=getSymbolData" in url:
            return httpx.Response(200, text=quote_ok)
        if "integrated-filing-results" in url:
            return httpx.Response(
                200,
                json={
                    "size": 50,
                    "page": 1,
                    "totalCount": 1,
                    "data": [
                        {
                            "seq_Id": "208716",
                            "symbol": "COFORGE",
                            "cmName": "Coforge Limited",
                            "type": "Integrated Filing- Financials",
                            "type_Sub": "Original",
                            "consolidated": "Consolidated",
                            "qe_Date": "30-SEP-2026",
                            "broadcast_Date": "23-Oct-2026 21:31:28",
                            "xbrl": xbrl_url,
                        }
                    ],
                },
            )
        if url == xbrl_url:
            counts["xbrl"] += 1
            return httpx.Response(200, content=coforge_xml)
        if "corporate-board-meetings" in url:
            return httpx.Response(200, text=bm_ok)
        return httpx.Response(200, json={"data": []} if ("pit" in url or "sast" in url) else [])

    with httpx.Client(transport=httpx.MockTransport(handler)) as http_client:
        client = NseDisclosuresClient(
            session=NseHttpSession(
                http_client=http_client,
                min_request_interval_seconds=0.0,
                max_retries=0,
            ),
            cache=DiskResponseCache(root=tmp_path / "cache"),
        )
        with PitStore(":memory:") as store:
            summary = sync_cohort(
                ("COFORGE", "PARTCO", "FAILCO"),
                client=client,
                store=store,
                now_utc=_utc(2026, 12, 31, 12, 0, 0),
                index_key="midcap150",
            )
            by_sym = {r.symbol: r for r in summary.results}
            assert counts["index"] == 1
            assert counts["pledge"] == 1
            assert counts["calendar"] == 1
            assert counts["xbrl"] == 1
            assert any("event_calendar" in w for w in summary.batch_warnings)
            assert by_sym["COFORGE"].status == SyncStatus.OK
            assert by_sym["PARTCO"].status == SyncStatus.PARTIAL_ERROR
            assert any("sast_reg29" in w for w in by_sym["PARTCO"].warnings)
            assert by_sym["FAILCO"].status == SyncStatus.SYNC_ERROR

            # Second sync skips already-archived XBRL for COFORGE
            sync_cohort(
                ("COFORGE",),
                client=client,
                store=store,
                now_utc=_utc(2026, 12, 31, 13, 0, 0),
                index_key=None,
            )
            assert counts["xbrl"] == 1


def test_build_overlay_and_bigdata_triage_manifest_filtering_and_max_items() -> None:
    as_of = _utc(2026, 12, 31, 10, 0, 0)
    with PitStore(":memory:") as store:
        store.upsert_securities(
            (
                IndexConstituentRecord("CLEAN", "Clean Ltd.", "IT", "EQ", "INE001A01001", "CUSTOM"),
                IndexConstituentRecord(
                    "INFOONLY", "Info Ltd.", "IT", "EQ", "INE002A01001", "CUSTOM"
                ),
                IndexConstituentRecord("RISKY", "Risky Ltd.", "IT", "EQ", "INE003A01001", "CUSTOM"),
            ),
            updated_at_utc=as_of,
        )
        # INFOONLY has zero promoter holding + total encumbrance -> INFO only (excluded from triage)
        store.upsert_pledges(
            (
                PledgeRecord(
                    "Info Ltd.",
                    date(2026, 9, 30),
                    _utc(2026, 12, 20),
                    100,
                    0,
                    0.0,
                    None,
                    3,
                    3.0,
                    symbol="INFOONLY",
                    normalized_company_name="INFO",
                ),
                PledgeRecord(
                    "Risky Ltd.",
                    date(2026, 6, 30),
                    _utc(2026, 9, 20),
                    100,
                    50,
                    50.0,
                    15.0,
                    8,
                    8.0,
                    symbol="RISKY",
                    normalized_company_name="RISKY",
                ),
                PledgeRecord(
                    "Risky Ltd.",
                    date(2026, 9, 30),
                    _utc(2026, 12, 20),
                    100,
                    50,
                    50.0,
                    28.0,
                    14,
                    14.0,
                    symbol="RISKY",
                    normalized_company_name="RISKY",
                ),
            )
        )
        store.upsert_board_meetings(
            (
                BoardMeetingRecord(
                    "RISKY",
                    "INE003A01001",
                    "Risky Ltd.",
                    date(2027, 1, 5),
                    "Results",
                    "Q3",
                    _utc(2026, 12, 20),
                    None,
                ),
            ),
            seen_at_utc=as_of,
        )
        # STANDALONE_FALLBACK check on CLEAN
        clean_sa = FilingMetadata(
            "sa1",
            "CLEAN",
            "Clean Ltd.",
            "financials",
            FilingRevisionType.ORIGINAL,
            ConsolidationScope.STANDALONE,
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
        )
        store.ingest_integrated_batch(
            IntegratedFilingsBatch("CLEAN", (clean_sa,), {}, (), 0, (), False),
            ingested_at_utc=as_of,
        )
        # RISKY also gets two recent revisions
        rev1 = FilingMetadata(
            "rv1",
            "RISKY",
            "Risky Ltd.",
            "financials",
            FilingRevisionType.REVISION,
            ConsolidationScope.CONSOLIDATED,
            date(2026, 9, 30),
            False,
            _utc(2026, 11, 1),
            None,
            _utc(2026, 11, 1),
            _utc(2026, 11, 1),
            AvailabilitySource.REVISED,
            None,
            None,
            "r1",
            False,
        )
        rev2 = FilingMetadata(
            "rv2",
            "RISKY",
            "Risky Ltd.",
            "financials",
            FilingRevisionType.REVISION,
            ConsolidationScope.CONSOLIDATED,
            date(2026, 9, 30),
            False,
            _utc(2026, 11, 15),
            None,
            _utc(2026, 11, 15),
            _utc(2026, 11, 15),
            AvailabilitySource.REVISED,
            None,
            None,
            "r2",
            False,
        )
        store.ingest_integrated_batch(
            IntegratedFilingsBatch("RISKY", (rev1, rev2), {}, (), 0, (), False),
            ingested_at_utc=as_of,
        )
        _ = (FilingTaxonomy.INDAS, XbrlFactRecord)  # keep contracts clear in fixture

        overlay = build_cohort_overlay(
            ("CLEAN", "INFOONLY", "RISKY"),
            store=store,
            as_of_utc=as_of,
            cohort_name="test-cohort",
        )
        assert overlay.rows[0].report.symbol == "RISKY"
        clean_row = next(r for r in overlay.rows if r.report.symbol == "CLEAN")
        assert clean_row.report.consolidation_scope_used == "STANDALONE_FALLBACK"
        risky_codes = {f.code for f in overlay.rows[0].report.flags}
        assert "PROMOTER_PLEDGE_HIGH" in risky_codes
        assert "PROMOTER_PLEDGE_SPIKE" in risky_codes
        assert "REVISION_CHURN_HIGH" in risky_codes
        assert "PRE_EARNINGS_BINARY_RISK" in risky_codes

        manifest = build_bigdata_triage_manifest(overlay)
        assert [i.symbol for i in manifest.items] == ["RISKY"]  # CLEAN & INFOONLY excluded!
        assert "bigdata-risk" in manifest.items[0].suggested_skills
        assert "bigdata-catalysts" in manifest.items[0].suggested_skills
        assert "bigdata-earnings-preview" in manifest.items[0].suggested_skills

        parsed_json = json.loads(format_triage_json(manifest))
        assert parsed_json["items"][0]["symbol"] == "RISKY"
        md = format_triage_markdown(manifest)
        assert "RISKY" in md
        assert "Bigdata.com" in md

        with pytest.raises(OverlayValidationError, match="max_items"):
            build_bigdata_triage_manifest(overlay, max_items=0)
        with pytest.raises(OverlayValidationError, match="max_items"):
            build_bigdata_triage_manifest(overlay, max_items=True)


def test_forge_loader_rejects_rotation_csv_outside_records_dir(tmp_path: Path) -> None:
    rec = tmp_path / "records"
    rec.mkdir()
    (rec / "2026-10-06-seed.csv").write_text("symbol,qty,entry_price\nAAA,1.0,10\n")
    other = tmp_path / "other"
    other.mkdir()
    outside_rot = other / "2026-10-30-rotation.csv"
    outside_rot.write_text("date,symbol,side,qty,price\n2026-10-30,AAA,SELL,1.0,11\n")

    with pytest.raises(OverlayValidationError, match="records_dir"):
        load_forge_active_holdings(rec, rotation_csv=outside_rot)


def test_forge_loader_applies_seed_and_rotation_files_chronologically(tmp_path: Path) -> None:
    rec = tmp_path / "records"
    rec.mkdir()
    (rec / "2026-10-06-seed.csv").write_text(
        "symbol,qty,entry_price\nAAA,1.0,100\nBBB,2.0,200\n",
        encoding="utf-8",
    )
    (rec / "2026-10-06-rotation.csv").write_text(
        "date,symbol,side,qty,price\n2026-10-06,BBB,SELL,2.0,201\n",
        encoding="utf-8",
    )
    (rec / "2026-10-15-rotation.csv").write_text(
        "date,symbol,side,qty,price\n2026-10-15,AAA,SELL,1.0,105\n",
        encoding="utf-8",
    )
    (rec / "2026-10-20-seed.csv").write_text(
        "symbol,qty,entry_price\nAAA,3.0,110\n",
        encoding="utf-8",
    )

    snap = load_forge_active_holdings(rec)
    assert snap.symbols == ("AAA",)
    assert snap.source_files == (
        "2026-10-06-seed.csv",
        "2026-10-06-rotation.csv",
        "2026-10-15-rotation.csv",
        "2026-10-20-seed.csv",
    )


def test_sync_cohort_quote_metadata_failure_is_partial_error_not_sync_error(
    tmp_path: Path,
) -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        if req.url.path.startswith("/companies-listing/") or req.url.path.startswith(
            "/get-quotes/"
        ):
            return httpx.Response(200, text="<html>ok</html>")
        if "ind_niftymidcap150list.csv" in url:
            return httpx.Response(
                200,
                text=(
                    "Company Name,Industry,Symbol,Series,ISIN Code\n"
                    "Quote Fail Co Ltd.,Capital Goods,QUOTEBAD,EQ,INE000A01099\n"
                ),
            )
        if "corporate-pledgedata" in url:
            return httpx.Response(200, json=[])
        if "event-calendar" in url:
            return httpx.Response(200, json=[])
        if "functionName=getSymbolData" in url:
            return httpx.Response(500, text="quote endpoint down")
        if "integrated-filing-results" in url:
            return httpx.Response(
                200,
                json={
                    "size": 50,
                    "page": 1,
                    "totalCount": 1,
                    "data": [
                        {
                            "seq_Id": "9001",
                            "symbol": "QUOTEBAD",
                            "cmName": "Quote Fail Co Ltd.",
                            "type": "Integrated Filing- Financials",
                            "type_Sub": "Original",
                            "consolidated": "Consolidated",
                            "qe_Date": "30-SEP-2026",
                            "broadcast_Date": "23-Oct-2026 16:00:00",
                            "xbrl": "",
                        }
                    ],
                },
            )
        return httpx.Response(200, json={"data": []} if ("pit" in url or "sast" in url) else [])

    with httpx.Client(transport=httpx.MockTransport(handler)) as http_client:
        client = NseDisclosuresClient(
            session=NseHttpSession(
                http_client=http_client,
                min_request_interval_seconds=0.0,
                max_retries=0,
            ),
            cache=DiskResponseCache(root=tmp_path / "cache"),
        )
        with PitStore(":memory:") as store:
            summary = sync_cohort(
                ("QUOTEBAD",),
                client=client,
                store=store,
                now_utc=_utc(2026, 12, 31, 12, 0, 0),
                index_key="midcap150",
            )
            res = summary.results[0]
            assert res.status == SyncStatus.PARTIAL_ERROR
            assert res.filings_count == 1
            assert res.error is None
            assert any("quote_metadata" in w for w in res.warnings)
            snap = store.query_as_of("QUOTEBAD", _utc(2026, 12, 31, 12, 0, 0))
            assert len(snap.filings) == 1
            assert snap.security is not None
            assert snap.security.current_isin == "INE000A01099"


def test_build_overlay_rejects_naive_as_of_and_blank_cohort_name_when_empty() -> None:
    naive = datetime(2026, 12, 31, 10, 0, 0)
    with PitStore(":memory:") as store:
        with pytest.raises(OverlayValidationError, match="timezone-aware"):
            build_cohort_overlay((), store=store, as_of_utc=naive, cohort_name="empty-ok")
        with pytest.raises(OverlayValidationError, match="cohort_name"):
            build_cohort_overlay(
                (),
                store=store,
                as_of_utc=_utc(2026, 12, 31, 10, 0, 0),
                cohort_name="   \t ",
            )


def test_format_triage_markdown_escapes_pipes_and_normalizes_control_chars() -> None:
    manifest = TriageManifest(
        cohort_name="Bad|Name\r\nInject\x00Title",
        as_of_utc=_utc(2026, 12, 31, 10, 0, 0),
        total_scanned=1,
        items=(
            TriageItem(
                symbol="SYM|A\nB",
                company_name="Comp|Ltd\r\n\x07",
                current_isin="INE000|A\x1b01",
                sector_regime="INDAS|CORP\nX",
                risk_codes=("FLAG|1\r\nLINE",),
                watch_codes=("WATCH\x00|2",),
                nearest_board_meeting=date(2027, 1, 5),
                suggested_skills=("bigdata-risk|custom\n",),
            ),
        ),
    )

    md = format_triage_markdown(manifest)
    lines = md.splitlines()
    # Exactly 1 header + 1 blank + 3 bullet lines + 1 blank + 2 table header lines + 1 row = 9
    assert len(lines) == 9
    assert "\r" not in md
    assert "\x00" not in md
    assert "\x07" not in md
    assert "\x1b" not in md
    assert lines[0] == r"# Bigdata.com Triage Queue: Bad\|Name Inject Title"
    row = lines[-1]
    assert r"SYM\|A B" in row
    assert r"INE000\|A 01" in row
    assert r"INDAS\|CORP X" in row
    assert r"FLAG\|1 LINE" in row
    assert r"WATCH \|2" in row
    assert r"bigdata-risk\|custom" in row
    # Every unescaped pipe count matches a 7-column Markdown table row (8 unescaped pipes)
    unescaped_pipes = len(row.replace(r"\|", "")) - len(row.replace(r"\|", "").replace("|", ""))
    assert unescaped_pipes == 8


def test_no_mcp_or_external_ai_imports_in_src() -> None:
    src_dir = Path(__file__).parent.parent / "src" / "catalyst_terminal"
    for py_file in src_dir.rglob("*.py"):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert alias.name.split(".")[0] not in {"mcp", "bigdata", "openai", "anthropic"}
            if isinstance(node, ast.ImportFrom) and node.module:
                assert node.module.split(".")[0] not in {"mcp", "bigdata", "openai", "anthropic"}


def test_sync_cohort_rotates_session_periodically_without_closing_injected(
    tmp_path: Path,
) -> None:
    warmups: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        if req.url.path.startswith("/companies-listing/"):
            warmups.append(url)
            return httpx.Response(200, text="<html>ok</html>", headers={"Set-Cookie": "nsit=1"})
        if "integrated-filing-results" in url:
            return httpx.Response(200, json={"size": 50, "page": 1, "totalCount": 0, "data": []})
        return httpx.Response(200, json={"data": []} if ("pit" in url or "sast" in url) else [])

    with httpx.Client(transport=httpx.MockTransport(handler)) as http_client:
        client = NseDisclosuresClient(
            session=NseHttpSession(
                http_client=http_client,
                min_request_interval_seconds=0.0,
                max_retries=0,
            ),
            cache=DiskResponseCache(root=tmp_path / "cache"),
        )
        with PitStore(":memory:") as store:
            with pytest.raises(ValueError, match="session_rotate_every"):
                sync_cohort(
                    ("S1",),
                    client=client,
                    store=store,
                    now_utc=_utc(2026, 12, 31, 12, 0, 0),
                    index_key=None,
                    session_rotate_every=0,
                )
            with pytest.raises(ValueError, match="session_rotate_every"):
                sync_cohort(
                    ("S1",),
                    client=client,
                    store=store,
                    now_utc=_utc(2026, 12, 31, 12, 0, 0),
                    index_key=None,
                    session_rotate_every=True,
                )
            sync_cohort(
                ("S1", "S2", "S3", "S4", "S5"),
                client=client,
                store=store,
                now_utc=_utc(2026, 12, 31, 12, 0, 0),
                index_key=None,
                session_rotate_every=2,
            )
            # Initial warmup (before batch pledge) + resets before S3 (idx=2) and S5 (idx=4) => 3!
            assert len(warmups) == 3
            assert http_client.is_closed is False


def test_v1_3_forge_loader_oversell_bom_header_spaces_and_junction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rec = tmp_path / "records"
    rec.mkdir()
    # UTF-8 BOM + spaces in header + comment
    (rec / "2026-10-06-seed.csv").write_text(
        "\ufeff# Forge seed\nsymbol, qty, entry_price\nAAA, 1.0, 100\n",
        encoding="utf-8",
    )
    (rec / "2026-10-10-rotation.csv").write_text(
        "date,symbol,side,qty,price\n2026-10-10,AAA,SELL,100.0,100\n",
        encoding="utf-8",
    )
    with pytest.raises(OverlayValidationError, match="oversells"):
        load_forge_active_holdings(rec)

    # Junction check
    rec_ok = tmp_path / "rec_ok"
    rec_ok.mkdir()
    orig_is_junction = Path.is_junction

    def fake_is_junction(self: Path) -> bool:
        if self == rec_ok:
            return True
        return orig_is_junction(self)

    monkeypatch.setattr(Path, "is_junction", fake_is_junction)
    with pytest.raises(OverlayValidationError, match=r"symlink|junction"):
        load_forge_active_holdings(rec_ok)


def test_v1_3_overlay_prefers_newer_standalone_and_sync_isolates_sqlite_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sqlite3

    from catalyst_terminal.nse_client.contracts import (
        AvailabilitySource,
        ConsolidationScope,
        FilingMetadata,
        FilingRevisionType,
        IntegratedFilingsBatch,
    )
    from catalyst_terminal.watchlist_overlay.overlay import format_triage_markdown

    consol_old = FilingMetadata(
        seq_id="c1",
        symbol="FRESH",
        company_name="Fresh Co",
        filing_category="financials",
        revision_type=FilingRevisionType.ORIGINAL,
        consolidation_scope=ConsolidationScope.CONSOLIDATED,
        period_end=date(2026, 6, 30),
        audited=False,
        broadcast_ts_utc=_utc(2026, 8, 1, 10, 0, 0),
        revised_ts_utc=None,
        creation_ts_utc=None,
        effective_available_at_utc=_utc(2026, 8, 1, 10, 0, 0),
        availability_source=AvailabilitySource.BROADCAST,
        xbrl_url=None,
        pdf_url=None,
        revision_remark=None,
        is_legacy=False,
    )
    sa_new = FilingMetadata(
        seq_id="s1",
        symbol="FRESH",
        company_name="Fresh Co",
        filing_category="financials",
        revision_type=FilingRevisionType.ORIGINAL,
        consolidation_scope=ConsolidationScope.STANDALONE,
        period_end=date(2026, 9, 30),
        audited=False,
        broadcast_ts_utc=_utc(2026, 11, 1, 10, 0, 0),
        revised_ts_utc=None,
        creation_ts_utc=None,
        effective_available_at_utc=_utc(2026, 11, 1, 10, 0, 0),
        availability_source=AvailabilitySource.BROADCAST,
        xbrl_url=None,
        pdf_url=None,
        revision_remark=None,
        is_legacy=False,
    )
    with PitStore(":memory:") as store:
        store.ingest_integrated_batch(
            IntegratedFilingsBatch("FRESH", (consol_old, sa_new), {}, (), 0, (), False),
            ingested_at_utc=_utc(2026, 12, 31, 10, 0, 0),
        )
        rep = build_cohort_overlay(
            ("FRESH",),
            store=store,
            as_of_utc=_utc(2026, 12, 31, 12, 0, 0),
            cohort_name="fresh-test",
        )
        assert rep.rows[0].report.primary_period_end == date(2026, 9, 30)
        assert rep.rows[0].report.consolidation_scope_used == "STANDALONE_NEWER_THAN_CONSOL"

    # Markdown backslash-pipe escape + C1 stripping
    manifest = TriageManifest(
        cohort_name="A\\|B\x85C",
        as_of_utc=_utc(2026, 12, 31, 10, 0, 0),
        total_scanned=1,
        items=(
            TriageItem("SYM", "Co", "INE1", "INDAS", ("R\\|1",), (), None, ("bigdata-risk",)),
        ),
    )
    md = format_triage_markdown(manifest)
    assert r"A\\\|B C" in md
    assert r"R\\\|1" in md
    assert "\x85" not in md

    # sqlite3.Error during single symbol sync yields SYNC_ERROR instead of aborting cohort
    def handler(req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        if req.url.path.startswith("/companies-listing/") or req.url.path.startswith(
            "/get-quotes/"
        ):
            return httpx.Response(200, text="<html>ok</html>")
        if "integrated-filing-results" in url:
            return httpx.Response(200, json={"size": 50, "page": 1, "totalCount": 0, "data": []})
        if "functionName=getSymbolData" in url:
            return httpx.Response(
                200,
                json={
                    "equityResponse": [
                        {
                            "metaData": {
                                "symbol": "GOOD",
                                "companyName": "Good Co",
                                "isinCode": "INE000A01001",
                                "closePrice": 100.0,
                            },
                            "lastUpdateTime": "31-Dec-2026 15:30:00",
                        }
                    ]
                },
            )
        if "pledge" in url or "pit" in url or "sast" in url:
            return httpx.Response(200, json={"data": []})
        return httpx.Response(200, json=[])

    with httpx.Client(transport=httpx.MockTransport(handler)) as http_client:
        client = NseDisclosuresClient(
            session=NseHttpSession(http_client=http_client, min_request_interval_seconds=0.0),
            cache=DiskResponseCache(root=tmp_path / "cache"),
        )
        with PitStore(":memory:") as store:
            orig_ingest = store.ingest_integrated_batch

            def boom_on_bad(batch: IntegratedFilingsBatch, **kw: object) -> None:
                if batch.symbol == "BAD":
                    raise sqlite3.OperationalError("database is locked")
                orig_ingest(batch, ingested_at_utc=_utc(2026, 12, 31, 12, 0, 0))

            monkeypatch.setattr(store, "ingest_integrated_batch", boom_on_bad)
            summary = sync_cohort(
                ("BAD", "GOOD"),
                client=client,
                store=store,
                now_utc=_utc(2026, 12, 31, 12, 0, 0),
                index_key=None,
            )
            statuses = {r.symbol: r.status for r in summary.results}
            assert statuses == {"BAD": SyncStatus.SYNC_ERROR, "GOOD": SyncStatus.OK}

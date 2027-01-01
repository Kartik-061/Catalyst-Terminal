"""RED->GREEN bitemporal tests for catalyst_terminal.pit_store (tmp_path & :memory: only)."""

from __future__ import annotations

import os
import sqlite3
from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from catalyst_terminal.nse_client.contracts import (
    AnnouncementRecord,
    AvailabilitySource,
    BoardMeetingRecord,
    ConsolidationScope,
    CorporateActionRecord,
    EventCalendarRecord,
    FilingMetadata,
    FilingRevisionType,
    FilingTaxonomy,
    IndexConstituentRecord,
    IntegratedFilingsBatch,
    ParsedXbrlFiling,
    PitInsiderRecord,
    PledgeRecord,
    QuoteMetadataRecord,
    SastRecord,
    ShareholdingRecord,
    XbrlFactRecord,
    normalize_company_name,
)
from catalyst_terminal.pit_store import (
    SCHEMA_VERSION,
    PitStore,
    PitStoreSchemaError,
    PitStoreValidationError,
)


def _utc(y: int, m: int, d: int, hh: int = 0, mm: int = 0, ss: int = 0) -> datetime:
    return datetime(y, m, d, hh, mm, ss, tzinfo=UTC)


def _make_filing(
    *,
    seq_id: str,
    symbol: str = "COFORGE",
    category: str = "financials",
    rev_type: FilingRevisionType = FilingRevisionType.ORIGINAL,
    scope: ConsolidationScope = ConsolidationScope.CONSOLIDATED,
    period_end: date = date(2026, 9, 30),
    avail_utc: datetime | None,
    is_legacy: bool = False,
) -> FilingMetadata:
    avail_src = (
        AvailabilitySource.REVISED
        if rev_type == FilingRevisionType.REVISION
        else AvailabilitySource.BROADCAST
    )
    if avail_utc is None:
        avail_src = AvailabilitySource.MISSING
    return FilingMetadata(
        seq_id=seq_id,
        symbol=symbol,
        company_name="Coforge Limited",
        filing_category="financials"
        if category == "financials"
        else ("governance" if category == "governance" else "other"),
        revision_type=rev_type,
        consolidation_scope=scope,
        period_end=period_end,
        audited=False,
        broadcast_ts_utc=avail_utc if rev_type != FilingRevisionType.REVISION else None,
        revised_ts_utc=avail_utc if rev_type == FilingRevisionType.REVISION else None,
        creation_ts_utc=avail_utc,
        effective_available_at_utc=avail_utc,
        availability_source=avail_src,
        xbrl_url=f"https://nsearchives.nseindia.in/corporate/xbrl/{seq_id}.xml",
        pdf_url=None,
        revision_remark="Revised note" if rev_type == FilingRevisionType.REVISION else None,
        is_legacy=is_legacy,
    )


def _make_xbrl(
    *,
    revenue_q2: float,
    revenue_h1: float,
    taxonomy: FilingTaxonomy = FilingTaxonomy.INDAS,
    scope: ConsolidationScope = ConsolidationScope.CONSOLIDATED,
    sha: str = "a" * 64,
) -> ParsedXbrlFiling:
    return ParsedXbrlFiling(
        taxonomy=taxonomy,
        symbol="COFORGE",
        isin="INE591G01025",
        scrip_code="532541",
        consolidation_scope=scope,
        period_start=date(2026, 4, 1),
        period_end=date(2026, 9, 30),
        board_meeting_approval_date=date(2026, 10, 23),
        reporting_quarter="Second quarter",
        level_of_rounding="Millions",
        audited=False,
        facts=(
            XbrlFactRecord(
                tag="RevenueFromOperations",
                period_start=date(2026, 7, 1),
                period_end=date(2026, 9, 30),
                instant=None,
                duration_days=92,
                unit="iso4217:INR",
                decimals="-6",
                numeric_value=revenue_q2,
                text_value=None,
            ),
            XbrlFactRecord(
                tag="RevenueFromOperations",
                period_start=date(2026, 4, 1),
                period_end=date(2026, 9, 30),
                instant=None,
                duration_days=183,
                unit="iso4217:INR",
                decimals="-6",
                numeric_value=revenue_h1,
                text_value=None,
            ),
            XbrlFactRecord(
                tag="Assets",
                period_start=None,
                period_end=None,
                instant=date(2026, 9, 30),
                duration_days=None,
                unit="iso4217:INR",
                decimals="-6",
                numeric_value=347_797_000_000.0,
                text_value=None,
            ),
            XbrlFactRecord(
                tag="Assets",
                period_start=None,
                period_end=None,
                instant=date(2026, 3, 31),
                duration_days=None,
                unit="iso4217:INR",
                decimals="-6",
                numeric_value=148_810_000_000.0,
                text_value=None,
            ),
        ),
        raw_sha256=sha,
    )


def test_schema_wal_version_guard_and_symlink_refusal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_file = tmp_path / "pit.db"
    with PitStore(db_file) as store:
        assert store.schema_version == SCHEMA_VERSION
        assert store.journal_mode.lower() == "wal"

    # Tamper schema_version upward -> must fail closed
    conn = sqlite3.connect(db_file)
    conn.execute("UPDATE schema_meta SET value = '999' WHERE key = 'schema_version'")
    conn.commit()
    conn.close()
    with pytest.raises(PitStoreSchemaError, match="999"):
        PitStore(db_file)

    # Reject empty / directory / symlink paths
    with pytest.raises(PitStoreValidationError):
        PitStore("   ")
    with pytest.raises(PitStoreValidationError):
        PitStore(tmp_path)

    sub = tmp_path / "sub"
    sub.mkdir()
    orig_is_symlink = Path.is_symlink

    def fake_symlink(self: Path) -> bool:
        return self == sub or orig_is_symlink(self)

    monkeypatch.setattr(Path, "is_symlink", fake_symlink)
    with pytest.raises(PitStoreValidationError, match="symlink"):
        PitStore(sub / "pit.db")

    real_dir = tmp_path / "real"
    real_dir.mkdir()
    link_dir = tmp_path / "link"
    try:
        os.symlink(real_dir, link_dir)
    except (OSError, NotImplementedError):
        return
    with pytest.raises(PitStoreValidationError, match="symlink"):
        PitStore(link_dir / "pit.db")


def test_coforge_original_vs_revision_governance_isolation_and_distinct_facts() -> None:
    orig = _make_filing(
        seq_id="205000",
        rev_type=FilingRevisionType.ORIGINAL,
        avail_utc=_utc(2026, 10, 23, 16, 1, 28),
    )
    rev = _make_filing(
        seq_id="208716",
        rev_type=FilingRevisionType.REVISION,
        avail_utc=_utc(2026, 11, 3, 10, 35, 30),
    )
    # Newer Governance filing must NEVER shadow financial results
    gov = _make_filing(
        seq_id="209999",
        category="governance",
        rev_type=FilingRevisionType.NEW,
        scope=ConsolidationScope.UNKNOWN,
        avail_utc=_utc(2026, 11, 10, 12, 0, 0),
    )
    batch = IntegratedFilingsBatch(
        symbol="COFORGE",
        filings=(orig, rev, gov),
        parsed_xbrl_by_seq_id={
            "205000": _make_xbrl(revenue_q2=60_000.0, revenue_h1=115_000.0, sha="1" * 64),
            "208716": _make_xbrl(revenue_q2=61_708.0, revenue_h1=116_985.0, sha="2" * 64),
        },
        legacy_filings=(),
        dropped_legacy_count=0,
        warnings=(),
        truncated=False,
    )

    with PitStore(":memory:") as store:
        store.ingest_integrated_batch(batch, ingested_at_utc=_utc(2026, 12, 31, 15, 0, 0))
        # Idempotent double ingest
        store.ingest_integrated_batch(batch, ingested_at_utc=_utc(2026, 12, 31, 16, 0, 0))
        assert store.list_archived_seq_ids("COFORGE") == frozenset({"205000", "208716"})

        before = store.query_as_of("COFORGE", _utc(2026, 10, 23, 16, 1, 27))
        assert before.filings == ()

        oct24 = store.query_as_of("COFORGE", _utc(2026, 10, 24, 0, 0, 0))
        assert len(oct24.filings) == 1
        assert oct24.filings[0].seq_id == "205000"
        assert len(oct24.filings[0].facts) == 4  # 3M, 6M, current instant, PY instant distinct

        just_before_rev = store.query_as_of("COFORGE", _utc(2026, 11, 3, 10, 35, 29))
        assert just_before_rev.filings[0].seq_id == "205000"

        after_rev = store.query_as_of("COFORGE", _utc(2026, 11, 3, 10, 35, 30))
        assert len(after_rev.filings) == 1
        assert after_rev.filings[0].seq_id == "208716"
        q2_rev = [
            f
            for f in after_rev.filings[0].facts
            if f.tag == "RevenueFromOperations" and f.duration_days == 92
        ]
        assert q2_rev[0].numeric_value == pytest.approx(61_708.0)

        hist = store.get_filing_history(
            "COFORGE",
            date(2026, 9, 30),
            consolidation_scope=ConsolidationScope.CONSOLIDATED,
        )
        assert [h.seq_id for h in hist] == ["205000", "208716"]


def test_xbrl_scope_taxonomy_override_tie_break_and_legacy_namespacing() -> None:
    # Raw JSON says UNKNOWN scope, but parsed XBRL explicitly says CONSOLIDATED + BANKING
    raw_f = _make_filing(
        seq_id="100",
        symbol="FEDERALBNK",
        scope=ConsolidationScope.UNKNOWN,
        rev_type=FilingRevisionType.ORIGINAL,
        avail_utc=_utc(2026, 10, 16, 14, 0, 0),
    )
    same_ts_rev = _make_filing(
        seq_id="9",
        symbol="FEDERALBNK",
        scope=ConsolidationScope.CONSOLIDATED,
        rev_type=FilingRevisionType.REVISION,
        avail_utc=_utc(2026, 10, 16, 14, 0, 0),
    )
    same_ts_rev_high_id = _make_filing(
        seq_id="10",
        symbol="FEDERALBNK",
        scope=ConsolidationScope.CONSOLIDATED,
        rev_type=FilingRevisionType.REVISION,
        avail_utc=_utc(2026, 10, 16, 14, 0, 0),
    )
    # Legacy row with colliding raw seq_id="10"
    legacy_row = _make_filing(
        seq_id="10",
        symbol="FEDERALBNK",
        scope=ConsolidationScope.CONSOLIDATED,
        period_end=date(2024, 12, 31),
        rev_type=FilingRevisionType.LEGACY,
        avail_utc=_utc(2025, 1, 20, 12, 0, 0),
        is_legacy=True,
    )
    batch = IntegratedFilingsBatch(
        symbol="FEDERALBNK",
        filings=(raw_f, same_ts_rev, same_ts_rev_high_id),
        parsed_xbrl_by_seq_id={
            "100": _make_xbrl(
                revenue_q2=1.0,
                revenue_h1=2.0,
                taxonomy=FilingTaxonomy.BANKING,
                scope=ConsolidationScope.CONSOLIDATED,
            )
        },
        legacy_filings=(legacy_row,),
        dropped_legacy_count=0,
        warnings=(),
        truncated=False,
    )
    with PitStore(":memory:") as store:
        store.ingest_integrated_batch(batch, ingested_at_utc=_utc(2026, 12, 31, 15, 0, 0))
        snap = store.query_as_of(
            "FEDERALBNK",
            _utc(2026, 12, 31, 15, 0, 0),
            consolidation_scope=ConsolidationScope.CONSOLIDATED,
            include_legacy=True,
        )
        by_end = {f.period_end: f for f in snap.filings}
        # Numeric CAST tie-break: "10" > "9" (lexicographic would have chosen "9"!)
        assert by_end[date(2026, 9, 30)].seq_id == "10"
        assert by_end[date(2024, 12, 31)].seq_id == "legacy::FEDERALBNK::10"
        assert by_end[date(2024, 12, 31)].is_legacy is True

        no_legacy = store.query_as_of(
            "FEDERALBNK",
            _utc(2026, 12, 31, 15, 0, 0),
            include_legacy=False,
        )
        assert [f.period_end for f in no_legacy.filings] == [date(2026, 9, 30)]

        standalone = store.query_as_of(
            "FEDERALBNK",
            _utc(2026, 12, 31, 15, 0, 0),
            consolidation_scope=ConsolidationScope.STANDALONE,
        )
        assert standalone.filings == ()

        hist = store.get_filing_history(
            "FEDERALBNK",
            date(2026, 9, 30),
            consolidation_scope=ConsolidationScope.CONSOLIDATED,
        )
        assert any(h.seq_id == "100" and h.taxonomy == FilingTaxonomy.BANKING for h in hist)


def test_order_independent_pledge_linking_ambiguity_and_latest_ordering() -> None:
    p_fed_old = PledgeRecord(
        company_name="The Federal Bank  Limited",
        shp_date=date(2026, 6, 30),
        broadcast_ts_utc=_utc(2026, 9, 15, 10, 0, 0),
        tot_issued_shares=100,
        tot_promoter_holding=1,
        perc_promoter_holding=1.0,
        perc_promoter_shares_pledged=0.0,
        num_shares_pledged=2,
        perc_total_shares_pledged=2.0,
        normalized_company_name=normalize_company_name("The Federal Bank  Limited"),
    )
    p_fed_new = PledgeRecord(
        company_name="The Federal Bank  Limited",
        shp_date=date(2026, 9, 30),
        broadcast_ts_utc=_utc(2026, 12, 31, 11, 0, 0),
        tot_issued_shares=100,
        tot_promoter_holding=1,
        perc_promoter_holding=1.0,
        perc_promoter_shares_pledged=0.0,
        num_shares_pledged=1,
        perc_total_shares_pledged=1.93,
        normalized_company_name=normalize_company_name("The Federal Bank  Limited"),
    )
    p_dup = PledgeRecord(
        company_name="Alpha Ltd.",
        shp_date=date(2026, 9, 30),
        broadcast_ts_utc=_utc(2026, 12, 31, 11, 0, 0),
        tot_issued_shares=100,
        tot_promoter_holding=50,
        perc_promoter_holding=50.0,
        perc_promoter_shares_pledged=5.0,
        num_shares_pledged=5,
        perc_total_shares_pledged=5.0,
        normalized_company_name=normalize_company_name("Alpha Ltd."),
    )
    with PitStore(":memory:") as store:
        # Ingest pledges BEFORE securities -> unmatched first
        _, unmatched, ambig = store.upsert_pledges((p_fed_old, p_fed_new, p_dup))
        assert unmatched == 3
        assert ambig == ()

        # Now upsert securities -> order-independent backfill resolves FEDERALBNK cleanly,
        # while ALPHA1/ALPHA2 collision leaves Alpha Ltd. unlinked (symbol=NULL)!
        backfilled = store.upsert_securities(
            (
                IndexConstituentRecord(
                    "FEDERALBNK",
                    "The Federal Bank Ltd.",
                    "Financial Services",
                    "EQ",
                    "INE171A01029",
                    "NIFTY MIDCAP 150",
                ),
                IndexConstituentRecord(
                    "ALPHA1", "Alpha Limited", "IT", "EQ", "INE000A01001", "CUSTOM"
                ),
                IndexConstituentRecord(
                    "ALPHA2", "Alpha Ltd.", "IT", "EQ", "INE000A01002", "CUSTOM"
                ),
            ),
            updated_at_utc=_utc(2026, 12, 31, 12, 0, 0),
        )
        assert backfilled == 2

        snap_oct = store.query_as_of("FEDERALBNK", _utc(2026, 10, 1, 0, 0, 0))
        assert snap_oct.latest_pledge is not None
        assert snap_oct.latest_pledge.perc_total_shares_pledged == pytest.approx(2.0)

        snap_dec = store.query_as_of("FEDERALBNK", _utc(2026, 12, 31, 12, 0, 0))
        assert snap_dec.latest_pledge is not None
        assert snap_dec.latest_pledge.perc_total_shares_pledged == pytest.approx(1.93)

        assert store.query_as_of("ALPHA1", _utc(2026, 12, 31, 12, 0, 0)).latest_pledge is None
        _, _, ambig_after = store.upsert_pledges((p_dup,))
        assert "ALPHA" in ambig_after


def test_isin_aliases_announcements_coalesce_board_meetings_and_full_roundtrip() -> None:
    with PitStore(":memory:") as store:
        store.upsert_securities(
            (
                IndexConstituentRecord(
                    "COFORGE",
                    "Coforge Ltd.",
                    "Information Technology",
                    "EQ",
                    "INE591G01025",
                    "NIFTY MIDCAP 150",
                ),
            ),
            updated_at_utc=_utc(2026, 12, 31, 10, 0, 0),
        )
        store.upsert_announcements(
            (
                AnnouncementRecord(
                    seq_id="a1",
                    symbol="COFORGE",
                    isin="INE591G01017",  # stale pre-split ISIN
                    company_name="Coforge Limited",
                    desc="Outcome",
                    text="Results",
                    announcement_ts_utc=_utc(2026, 10, 23, 10, 0, 0),
                    exchange_diss_ts_utc=_utc(2026, 10, 23, 11, 0, 0),
                    attachment_url=None,
                    has_xbrl=True,
                ),
                AnnouncementRecord(
                    seq_id="a2",
                    symbol="COFORGE",
                    isin="INE591G01025",
                    company_name="Coforge Limited",
                    desc="Press Release",
                    text="Only an_dt",
                    announcement_ts_utc=_utc(2026, 10, 23, 10, 30, 0),
                    exchange_diss_ts_utc=None,
                    attachment_url=None,
                    has_xbrl=False,
                ),
            ),
            seen_at_utc=_utc(2026, 12, 31, 10, 0, 0),
        )
        store.upsert_quote_metadata(
            QuoteMetadataRecord(
                "COFORGE", "Coforge Limited", "INE591G01025", 2290.0, _utc(2026, 12, 31, 10, 30, 0)
            ),
            seen_at_utc=_utc(2026, 12, 31, 10, 30, 0),
        )
        aliases = store.get_isin_aliases("COFORGE")
        by_isin = {a.isin: a for a in aliases}
        assert by_isin["INE591G01017"].is_current is False
        assert by_isin["INE591G01025"].is_current is True

        # COALESCE(exchange_diss_ts_utc, announcement_ts_utc) <= as_of_utc
        snap_1045 = store.query_as_of("COFORGE", _utc(2026, 10, 23, 10, 45, 0))
        assert [a.seq_id for a in snap_1045.announcements] == ["a2"]
        snap_1100 = store.query_as_of("COFORGE", _utc(2026, 10, 23, 11, 0, 0))
        assert {a.seq_id for a in snap_1100.announcements} == {"a1", "a2"}

        # Board meetings keep description in key (distinct rows);
        # event_calendar never leaks into upcoming BM query.
        store.upsert_board_meetings(
            (
                BoardMeetingRecord(
                    "COFORGE",
                    "INE591G01017",
                    "Coforge",
                    date(2027, 1, 22),
                    "Results",
                    "Original",
                    _utc(2026, 12, 5, 5, 0, 0),
                    None,
                ),
                BoardMeetingRecord(
                    "COFORGE",
                    "INE591G01017",
                    "Coforge",
                    date(2027, 1, 22),
                    "Results",
                    "Amended agenda",
                    _utc(2026, 12, 20, 5, 0, 0),
                    None,
                ),
                BoardMeetingRecord(
                    "COFORGE",
                    "INE591G01017",
                    "Coforge",
                    date(2027, 2, 10),
                    "Results",
                    "Future notice",
                    _utc(2027, 1, 5, 5, 0, 0),
                    None,
                ),
            ),
            seen_at_utc=_utc(2026, 12, 31, 10, 0, 0),
        )
        store.upsert_event_calendar(
            (
                EventCalendarRecord(
                    "COFORGE", "Coforge", "Results", "Calendar only", date(2027, 1, 15)
                ),
            ),
            fetched_at_utc=_utc(2026, 12, 31, 10, 0, 0),
        )
        upcoming = store.list_upcoming_board_meetings(
            ["COFORGE"],
            as_of_utc=_utc(2026, 12, 31, 10, 0, 0),
            window_end=date(2027, 2, 28),
        )
        assert [(u.meeting_date, u.description) for u in upcoming] == [
            (date(2027, 1, 22), "Original"),
            (date(2027, 1, 22), "Amended agenda"),
        ]

        store.upsert_corporate_actions(
            (
                CorporateActionRecord(
                    "COFORGE",
                    "INE591G01017",
                    "Coforge",
                    "Interim Dividend",
                    date(2026, 8, 3),
                    date(2026, 8, 3),
                    2.0,
                    _utc(2026, 7, 28, 10, 0, 0),
                ),
            )
        )
        store.upsert_shareholding(
            (
                ShareholdingRecord(
                    "sh1",
                    "COFORGE",
                    "INE591G01017",
                    date(2026, 9, 30),
                    0.0,
                    100.0,
                    0.0,
                    False,
                    _utc(2026, 10, 21, 17, 0, 0),
                    None,
                ),
            )
        )
        store.upsert_sast(
            (
                SastRecord(
                    "sa1",
                    "COFORGE",
                    "HDFC MF",
                    "N",
                    "Acquisition",
                    "Open Market",
                    "Reg29(2)",
                    100.0,
                    None,
                    1.0,
                    4.3,
                    _utc(2026, 10, 27, 10, 0, 0),
                ),
            )
        )
        store.upsert_pit_insiders(
            (
                PitInsiderRecord(
                    "p1",
                    "COFORGE",
                    "Insider",
                    "Employee",
                    "Market Sale",
                    "SELL",
                    909.0,
                    6_968_394.0,
                    date(2025, 3, 21),
                    date(2025, 3, 21),
                    _utc(2025, 3, 25, 12, 53, 0),
                    None,
                ),
            )
        )
        full = store.query_as_of("COFORGE", _utc(2026, 12, 31, 12, 0, 0))
        assert len(full.corporate_actions) == 1
        assert full.latest_shareholding is not None
        assert len(full.sast_filings) == 1
        assert len(full.pit_insiders) == 1


def test_store_rejects_naive_timestamps_missing_avail_and_non_finite_numbers() -> None:
    with PitStore(":memory:") as store:
        with pytest.raises(PitStoreValidationError, match="timezone-aware"):
            store.query_as_of("COFORGE", datetime(2026, 12, 31, 12, 0, 0))

        undated = IntegratedFilingsBatch(
            symbol="COFORGE",
            filings=(_make_filing(seq_id="u1", avail_utc=None),),
            parsed_xbrl_by_seq_id={},
            legacy_filings=(),
            dropped_legacy_count=0,
            warnings=(),
            truncated=False,
        )
        with pytest.raises(PitStoreValidationError, match="effective_available_at_utc"):
            store.ingest_integrated_batch(undated, ingested_at_utc=_utc(2026, 12, 31, 10, 0, 0))

        with pytest.raises(PitStoreValidationError, match="finite"):
            store.upsert_corporate_actions(
                (
                    CorporateActionRecord(
                        "COFORGE",
                        None,
                        "Coforge",
                        "Split",
                        date(2026, 1, 1),
                        None,
                        float("nan"),
                        _utc(2026, 1, 1),
                    ),
                )
            )
        with pytest.raises(PitStoreValidationError, match="finite"):
            store.upsert_pit_insiders(
                (
                    PitInsiderRecord(
                        "pbad",
                        "COFORGE",
                        "X",
                        "Emp",
                        "Buy",
                        "BUY",
                        float("inf"),
                        100.0,
                        None,
                        None,
                        _utc(2026, 1, 1),
                        None,
                    ),
                )
            )

        from catalyst_terminal.pit_store import require_finite_float, require_non_bool_int

        with pytest.raises(PitStoreValidationError, match="finite float/int"):
            require_finite_float(True, "flag_num")
        with pytest.raises(PitStoreValidationError, match="int"):
            require_non_bool_int(False, "flag_int")


def test_metadata_only_filing_upgrades_header_fields_on_xbrl_reingest() -> None:
    meta_only = FilingMetadata(
        seq_id="300001",
        symbol="COFORGE",
        company_name="Coforge Limited",
        filing_category="financials",
        revision_type=FilingRevisionType.ORIGINAL,
        consolidation_scope=ConsolidationScope.UNKNOWN,
        period_end=date(2026, 9, 29),  # intentionally stale pre-XBRL date
        audited=None,
        broadcast_ts_utc=_utc(2026, 10, 23, 16, 1, 28),
        revised_ts_utc=None,
        creation_ts_utc=_utc(2026, 10, 23, 16, 1, 28),
        effective_available_at_utc=_utc(2026, 10, 23, 16, 1, 28),
        availability_source=AvailabilitySource.BROADCAST,
        xbrl_url="https://nsearchives.nseindia.in/corporate/xbrl/300001.xml",
        pdf_url=None,
        revision_remark=None,
        is_legacy=False,
    )
    batch_meta = IntegratedFilingsBatch(
        symbol="COFORGE",
        filings=(meta_only,),
        parsed_xbrl_by_seq_id={},
        legacy_filings=(),
        dropped_legacy_count=0,
        warnings=(),
        truncated=False,
    )
    parsed = _make_xbrl(
        revenue_q2=61_708.0,
        revenue_h1=116_985.0,
        taxonomy=FilingTaxonomy.INDAS,
        scope=ConsolidationScope.CONSOLIDATED,
        sha="9" * 64,
    )
    batch_xbrl = IntegratedFilingsBatch(
        symbol="COFORGE",
        filings=(meta_only,),
        parsed_xbrl_by_seq_id={"300001": parsed},
        legacy_filings=(),
        dropped_legacy_count=0,
        warnings=(),
        truncated=False,
    )
    with PitStore(":memory:") as store:
        store.ingest_integrated_batch(batch_meta, ingested_at_utc=_utc(2026, 12, 31, 10, 0, 0))
        store.ingest_integrated_batch(
            batch_xbrl,
            ingested_at_utc=_utc(2026, 12, 31, 11, 0, 0),
            byte_size_by_seq_id={"300001": 92785},
        )
        snap = store.query_as_of("COFORGE", _utc(2026, 12, 31, 12, 0, 0))
        assert len(snap.filings) == 1
        f = snap.filings[0]
        assert f.taxonomy == FilingTaxonomy.INDAS
        assert f.consolidation_scope == ConsolidationScope.CONSOLIDATED
        assert f.period_start == date(2026, 4, 1)
        assert f.period_end == date(2026, 9, 30)
        assert f.board_meeting_approval_date == date(2026, 10, 23)
        assert f.reporting_quarter == "Second quarter"
        assert f.level_of_rounding == "Millions"
        assert f.audited is False
        assert f.raw_sha256 == "9" * 64
        assert len(f.facts) == 4
        assert store.get_archived_byte_size("300001") == 92785


def test_upsert_securities_preserves_existing_isin_industry_and_series_on_blanks() -> None:
    with PitStore(":memory:") as store:
        store.upsert_securities(
            (
                IndexConstituentRecord(
                    "COFORGE",
                    "Coforge Ltd.",
                    "Information Technology",
                    "EQ",
                    "INE591G01025",
                    "NIFTY MIDCAP 150",
                ),
            ),
            updated_at_utc=_utc(2026, 12, 31, 10, 0, 0),
        )
        store.upsert_securities(
            (
                IndexConstituentRecord(
                    "COFORGE",
                    "Coforge Ltd.",
                    "",
                    "",
                    "",
                    "CUSTOM",
                ),
            ),
            updated_at_utc=_utc(2026, 12, 31, 11, 0, 0),
        )
        sec = store.query_as_of("COFORGE", _utc(2026, 12, 31, 12, 0, 0)).security
        assert sec is not None
        assert sec.current_isin == "INE591G01025"
        assert sec.industry == "Information Technology"
        assert sec.series == "EQ"
        assert sec.index_names == ("CUSTOM", "NIFTY MIDCAP 150")


def test_get_prior_pledge_and_count_recent_revisions() -> None:
    p1 = PledgeRecord(
        company_name="Marico Limited",
        shp_date=date(2026, 6, 30),
        broadcast_ts_utc=_utc(2026, 9, 15, 10, 0, 0),
        tot_issued_shares=100,
        tot_promoter_holding=59,
        perc_promoter_holding=59.0,
        perc_promoter_shares_pledged=1.0,
        num_shares_pledged=1,
        perc_total_shares_pledged=1.0,
        symbol="MARICO",
        normalized_company_name="MARICO",
    )
    p2 = PledgeRecord(
        company_name="Marico Limited",
        shp_date=date(2026, 9, 30),
        broadcast_ts_utc=_utc(2026, 12, 31, 10, 0, 0),
        tot_issued_shares=100,
        tot_promoter_holding=59,
        perc_promoter_holding=59.0,
        perc_promoter_shares_pledged=2.02,
        num_shares_pledged=2,
        perc_total_shares_pledged=1.46,
        symbol="MARICO",
        normalized_company_name="MARICO",
    )
    r_old = _make_filing(
        seq_id="1",
        symbol="MARICO",
        rev_type=FilingRevisionType.REVISION,
        avail_utc=_utc(2026, 1, 10, 10, 0, 0),
    )
    r_recent_1 = _make_filing(
        seq_id="2",
        symbol="MARICO",
        rev_type=FilingRevisionType.REVISION,
        avail_utc=_utc(2026, 8, 1, 10, 0, 0),
    )
    r_recent_2 = _make_filing(
        seq_id="3",
        symbol="MARICO",
        rev_type=FilingRevisionType.REVISION,
        scope=ConsolidationScope.STANDALONE,
        avail_utc=_utc(2026, 11, 1, 10, 0, 0),
    )
    r_future = _make_filing(
        seq_id="4",
        symbol="MARICO",
        rev_type=FilingRevisionType.REVISION,
        avail_utc=_utc(2027, 1, 5, 10, 0, 0),
    )
    with PitStore(":memory:") as store:
        store.upsert_pledges((p1, p2))
        assert store.get_prior_pledge("MARICO", as_of_utc=_utc(2026, 9, 20)) is None
        prior = store.get_prior_pledge("MARICO", as_of_utc=_utc(2026, 12, 31, 12, 0, 0))
        assert prior is not None
        assert prior.shp_date == date(2026, 6, 30)

        store.ingest_integrated_batch(
            IntegratedFilingsBatch(
                symbol="MARICO",
                filings=(r_old, r_recent_1, r_recent_2, r_future),
                parsed_xbrl_by_seq_id={},
                legacy_filings=(),
                dropped_legacy_count=0,
                warnings=(),
                truncated=False,
            ),
            ingested_at_utc=_utc(2026, 12, 31, 12, 0, 0),
        )
        as_of = _utc(2026, 12, 31, 12, 0, 0)
        assert store.count_recent_revisions("MARICO", as_of_utc=as_of, lookback_days=180) == 2
        assert (
            store.count_recent_revisions(
                "MARICO",
                as_of_utc=as_of,
                lookback_days=180,
                consolidation_scope=ConsolidationScope.CONSOLIDATED,
            )
            == 1
        )
        with pytest.raises(PitStoreValidationError, match="lookback_days"):
            store.count_recent_revisions("MARICO", as_of_utc=as_of, lookback_days=0)


def test_list_financial_filings_filters_category_and_window() -> None:
    fin_before = _make_filing(
        seq_id="10",
        symbol="COFORGE",
        avail_utc=_utc(2026, 1, 10, 10, 0, 0),
    )
    fin_in = _make_filing(
        seq_id="11",
        symbol="COFORGE",
        avail_utc=_utc(2026, 5, 10, 10, 0, 0),
    )
    fin_in_sa = _make_filing(
        seq_id="12",
        symbol="COFORGE",
        scope=ConsolidationScope.STANDALONE,
        avail_utc=_utc(2026, 5, 10, 10, 5, 0),
    )
    gov_in = _make_filing(
        seq_id="13",
        symbol="COFORGE",
        category="governance",
        avail_utc=_utc(2026, 5, 11, 10, 0, 0),
    )
    other_sym = _make_filing(
        seq_id="14",
        symbol="MARICO",
        avail_utc=_utc(2026, 5, 12, 10, 0, 0),
    )
    fin_after = _make_filing(
        seq_id="15",
        symbol="COFORGE",
        avail_utc=_utc(2026, 10, 10, 10, 0, 0),
    )
    with PitStore(":memory:") as store:
        store.ingest_integrated_batch(
            IntegratedFilingsBatch(
                symbol="COFORGE",
                filings=(fin_before, fin_in, fin_in_sa, gov_in, fin_after),
                parsed_xbrl_by_seq_id={},
                legacy_filings=(),
                dropped_legacy_count=0,
                warnings=(),
                truncated=False,
            ),
            ingested_at_utc=_utc(2026, 12, 31, 10, 0, 0),
        )
        store.ingest_integrated_batch(
            IntegratedFilingsBatch(
                symbol="MARICO",
                filings=(other_sym,),
                parsed_xbrl_by_seq_id={},
                legacy_filings=(),
                dropped_legacy_count=0,
                warnings=(),
                truncated=False,
            ),
            ingested_at_utc=_utc(2026, 12, 31, 10, 0, 0),
        )
        rows = store.list_financial_filings(
            ("COFORGE",),
            start_utc=_utc(2026, 5, 1, 0, 0, 0),
            end_utc=_utc(2026, 6, 1, 0, 0, 0),
        )
        assert [r.seq_id for r in rows] == ["11", "12"]
        assert store.list_financial_filings(
            (),
            start_utc=_utc(2026, 5, 1, 0, 0, 0),
            end_utc=_utc(2026, 6, 1, 0, 0, 0),
        ) == ()
        with pytest.raises(PitStoreValidationError, match="start_utc"):
            store.list_financial_filings(
                ("COFORGE",),
                start_utc=_utc(2026, 6, 2, 0, 0, 0),
                end_utc=_utc(2026, 6, 1, 0, 0, 0),
            )


def test_read_indexes_added_idempotently_and_used_by_announcements_query(tmp_path: Path) -> None:
    import sqlite3

    db_path = tmp_path / "v1_upgrade.db"
    # Simulate an existing V1 DB lacking the 6 new indexes
    raw = sqlite3.connect(db_path)
    raw.execute("CREATE TABLE schema_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    raw.execute("INSERT INTO schema_meta (key, value) VALUES ('schema_version', '1')")
    raw.commit()
    raw.close()

    with PitStore(db_path) as store:
        assert store.schema_version == "1"

    conn = sqlite3.connect(db_path)
    try:
        idx_names = {
            str(r[0])
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()
        }
        expected = {
            "idx_announcements_lookup",
            "idx_board_meetings_lookup",
            "idx_corporate_actions_lookup",
            "idx_shareholding_lookup",
            "idx_sast_lookup",
            "idx_pit_insiders_lookup",
        }
        assert expected.issubset(idx_names)

        plan = conn.execute(
            "EXPLAIN QUERY PLAN "
            "SELECT seq_id FROM announcements "
            "WHERE symbol = ? "
            "AND COALESCE(exchange_diss_ts_utc, announcement_ts_utc) IS NOT NULL "
            "AND COALESCE(exchange_diss_ts_utc, announcement_ts_utc) <= ?",
            ("COFORGE", "2026-12-31T00:00:00Z"),
        ).fetchall()
        plan_text = " ".join(str(r[3]) for r in plan)
        assert "USING COVERING INDEX" in plan_text or "USING INDEX" in plan_text
        assert "idx_announcements_lookup" in plan_text
    finally:
        conn.close()


def test_conflicting_raw_sha256_rejected_without_mixing_xbrl_facts() -> None:
    from catalyst_terminal.nse_client.contracts import (
        FilingTaxonomy,
        ParsedXbrlFiling,
        XbrlFactRecord,
    )

    filing = _make_filing(
        seq_id="208716",
        symbol="COFORGE",
        avail_utc=_utc(2026, 10, 23, 16, 0, 0),
    )
    xbrl_a = ParsedXbrlFiling(
        taxonomy=FilingTaxonomy.INDAS,
        symbol="COFORGE",
        isin="INE591G01025",
        scrip_code="532541",
        consolidation_scope=ConsolidationScope.CONSOLIDATED,
        period_start=date(2026, 4, 1),
        period_end=date(2026, 9, 30),
        board_meeting_approval_date=date(2026, 10, 23),
        reporting_quarter="Second quarter",
        level_of_rounding="Millions",
        audited=False,
        facts=(
            XbrlFactRecord(
                tag="RevenueFromOperations",
                period_start=date(2026, 4, 1),
                period_end=date(2026, 9, 30),
                instant=None,
                duration_days=183,
                unit="iso4217:INR",
                decimals="-6",
                numeric_value=100.0,
                text_value=None,
            ),
        ),
        raw_sha256="1" * 64,
    )
    xbrl_b = ParsedXbrlFiling(
        taxonomy=FilingTaxonomy.INDAS,
        symbol="COFORGE",
        isin="INE591G01025",
        scrip_code="532541",
        consolidation_scope=ConsolidationScope.CONSOLIDATED,
        period_start=date(2026, 4, 1),
        period_end=date(2026, 9, 30),
        board_meeting_approval_date=date(2026, 10, 23),
        reporting_quarter="Second quarter",
        level_of_rounding="Millions",
        audited=False,
        facts=(
            XbrlFactRecord(
                tag="Assets",
                period_start=None,
                period_end=None,
                instant=date(2026, 9, 30),
                duration_days=None,
                unit="iso4217:INR",
                decimals="-6",
                numeric_value=555.0,
                text_value=None,
            ),
        ),
        raw_sha256="2" * 64,
    )
    with PitStore(":memory:") as store:
        store.ingest_integrated_batch(
            IntegratedFilingsBatch(
                symbol="COFORGE",
                filings=(filing,),
                parsed_xbrl_by_seq_id={"208716": xbrl_a},
                legacy_filings=(),
                dropped_legacy_count=0,
                warnings=(),
                truncated=False,
            ),
            ingested_at_utc=_utc(2026, 12, 31, 10, 0, 0),
        )
        with pytest.raises(PitStoreValidationError, match="raw_sha256"):
            store.ingest_integrated_batch(
                IntegratedFilingsBatch(
                    symbol="COFORGE",
                    filings=(filing,),
                    parsed_xbrl_by_seq_id={"208716": xbrl_b},
                    legacy_filings=(),
                    dropped_legacy_count=0,
                    warnings=(),
                    truncated=False,
                ),
                ingested_at_utc=_utc(2026, 12, 31, 11, 0, 0),
            )
        snap = store.query_as_of("COFORGE", _utc(2026, 12, 31, 12, 0, 0))
        assert [f.tag for f in snap.filings[0].facts] == ["RevenueFromOperations"]


def test_pledge_explicit_symbol_preserved_and_colliding_companies_distinct() -> None:
    from catalyst_terminal.nse_client.contracts import IndexConstituentRecord

    sec1 = IndexConstituentRecord("ALPHA1", "Alpha Limited", "IT", "EQ", "INE000A01001", "M150")
    sec2 = IndexConstituentRecord("ALPHA2", "Alpha Pvt. Ltd.", "IT", "EQ", "INE000A01002", "M150")
    p1 = PledgeRecord(
        company_name="Alpha Limited",
        shp_date=date(2026, 9, 30),
        broadcast_ts_utc=_utc(2026, 10, 20, 10, 0, 0),
        tot_issued_shares=100,
        tot_promoter_holding=50,
        perc_promoter_holding=50.0,
        perc_promoter_shares_pledged=10.0,
        num_shares_pledged=5,
        perc_total_shares_pledged=5.0,
        symbol="ALPHA1",
        isin="INE000A01001",
        normalized_company_name="ALPHA",
    )
    p2 = PledgeRecord(
        company_name="Alpha Pvt. Ltd.",
        shp_date=date(2026, 9, 30),
        broadcast_ts_utc=_utc(2026, 10, 20, 10, 0, 0),
        tot_issued_shares=100,
        tot_promoter_holding=50,
        perc_promoter_holding=50.0,
        perc_promoter_shares_pledged=40.0,
        num_shares_pledged=20,
        perc_total_shares_pledged=20.0,
        symbol="ALPHA2",
        isin="INE000A01002",
        normalized_company_name="ALPHA",
    )
    with PitStore(":memory:") as store:
        store.upsert_pledges((p1, p2))
        store.upsert_securities((sec1, sec2), updated_at_utc=_utc(2026, 12, 31, 10, 0, 0))
        snap1 = store.query_as_of("ALPHA1", _utc(2026, 12, 31, 12, 0, 0))
        snap2 = store.query_as_of("ALPHA2", _utc(2026, 12, 31, 12, 0, 0))
        assert snap1.latest_pledge is not None
        assert snap1.latest_pledge.symbol == "ALPHA1"
        assert snap1.latest_pledge.perc_promoter_shares_pledged == pytest.approx(10.0)
        assert snap2.latest_pledge is not None
        assert snap2.latest_pledge.symbol == "ALPHA2"
        assert snap2.latest_pledge.perc_promoter_shares_pledged == pytest.approx(40.0)


def test_pit_store_upgrade_preserves_scope_aliases_corp_actions_sast_and_prior_pledge() -> None:
    from catalyst_terminal.nse_client.contracts import (
        AnnouncementRecord,
        CorporateActionRecord,
        FilingTaxonomy,
        IndexConstituentRecord,
        ParsedXbrlFiling,
        QuoteMetadataRecord,
        SastRecord,
    )
    from catalyst_terminal.pit_store.queries import _parse_opt_iso_dt

    # 1. Upgrade with UNKNOWN scope preserves existing CONSOLIDATED
    meta_filing = _make_filing(
        seq_id="UPG1",
        symbol="COFORGE",
        scope=ConsolidationScope.CONSOLIDATED,
        avail_utc=_utc(2026, 10, 23, 16, 0, 0),
    )
    xbrl_unk = ParsedXbrlFiling(
        taxonomy=FilingTaxonomy.OTHER,
        symbol="COFORGE",
        isin="INE591G01025",
        scrip_code="532541",
        consolidation_scope=ConsolidationScope.UNKNOWN,
        period_start=date(2026, 4, 1),
        period_end=date(2026, 9, 30),
        board_meeting_approval_date=date(2026, 10, 23),
        reporting_quarter="Second quarter",
        level_of_rounding="Millions",
        audited=False,
        facts=(),
        raw_sha256="a" * 64,
    )
    # 2. Prior pledge ignores late re-broadcast of older shp_date
    p_old_rebroadcast = PledgeRecord(
        company_name="Marico Limited",
        shp_date=date(2026, 6, 30),
        broadcast_ts_utc=_utc(2026, 12, 20, 10, 0, 0),
        tot_issued_shares=100,
        tot_promoter_holding=50,
        perc_promoter_holding=50.0,
        perc_promoter_shares_pledged=2.0,
        num_shares_pledged=1,
        perc_total_shares_pledged=1.0,
        symbol="MARICO",
        normalized_company_name="MARICO",
    )
    p_new = PledgeRecord(
        company_name="Marico Limited",
        shp_date=date(2026, 9, 30),
        broadcast_ts_utc=_utc(2026, 10, 20, 10, 0, 0),
        tot_issued_shares=100,
        tot_promoter_holding=50,
        perc_promoter_holding=50.0,
        perc_promoter_shares_pledged=5.0,
        num_shares_pledged=2,
        perc_total_shares_pledged=2.5,
        symbol="MARICO",
        normalized_company_name="MARICO",
    )
    with PitStore(":memory:") as store:
        store.ingest_integrated_batch(
            IntegratedFilingsBatch(
                symbol="COFORGE",
                filings=(meta_filing,),
                parsed_xbrl_by_seq_id={},
                legacy_filings=(),
                dropped_legacy_count=0,
                warnings=(),
                truncated=False,
            ),
            ingested_at_utc=_utc(2026, 12, 31, 10, 0, 0),
        )
        store.ingest_integrated_batch(
            IntegratedFilingsBatch(
                symbol="COFORGE",
                filings=(meta_filing,),
                parsed_xbrl_by_seq_id={"UPG1": xbrl_unk},
                legacy_filings=(),
                dropped_legacy_count=0,
                warnings=(),
                truncated=False,
            ),
            ingested_at_utc=_utc(2026, 12, 31, 11, 0, 0),
        )
        snap = store.query_as_of("COFORGE", _utc(2026, 12, 31, 12, 0, 0))
        assert len(snap.filings) == 1
        assert snap.filings[0].consolidation_scope == ConsolidationScope.CONSOLIDATED

        # ISIN alias monotonic last_seen_utc and authoritative source preservation
        store.upsert_quote_metadata(
            QuoteMetadataRecord("COFORGE", "Coforge Ltd", "INE591G01025", 100.0, None),
            seen_at_utc=_utc(2026, 12, 31, 11, 30, 0),
        )
        store.upsert_announcements(
            (
                AnnouncementRecord(
                    seq_id="ANN1",
                    symbol="COFORGE",
                    isin="INE591G01025",
                    company_name="Coforge Ltd",
                    desc="Info",
                    text="Info",
                    announcement_ts_utc=_utc(2026, 12, 31, 9, 0, 0),
                    exchange_diss_ts_utc=_utc(2026, 12, 31, 9, 0, 0),
                    attachment_url=None,
                    has_xbrl=False,
                ),
            ),
            seen_at_utc=_utc(2026, 12, 31, 9, 0, 0),
        )
        store.upsert_securities(
            (
                IndexConstituentRecord(
                    "COFORGE", "Coforge Ltd", "IT", "EQ", "INE591G01017", "M150"
                ),
            ),
            updated_at_utc=_utc(2026, 12, 31, 9, 30, 0),
        )
        aliases = {a.isin: a for a in store.get_isin_aliases("COFORGE")}
        assert aliases["INE591G01025"].source == "quote_meta"
        assert aliases["INE591G01025"].last_seen_utc == _utc(2026, 12, 31, 11, 30, 0)
        assert aliases["INE591G01025"].is_current is True

        # Corporate action backfills broadcast_ts_utc when previously NULL
        ca_null = CorporateActionRecord(
            "COFORGE", "INE591G01025", "Coforge", "Div", date(2026, 8, 3), date(2026, 8, 3), 2.0,
            None,
        )
        ca_ts = CorporateActionRecord(
            "COFORGE", "INE591G01025", "Coforge", "Div", date(2026, 8, 3), date(2026, 8, 3), 2.0,
            _utc(2026, 7, 25, 10, 0, 0),
        )
        store.upsert_corporate_actions((ca_null,))
        store.upsert_corporate_actions((ca_ts,))
        snap_ca = store.query_as_of("COFORGE", _utc(2026, 12, 31, 12, 0, 0))
        assert len(snap_ca.corporate_actions) == 1

        # SAST pct_sold round-trip
        store.upsert_sast(
            (
                SastRecord(
                    application_no="SAST1",
                    symbol="COFORGE",
                    acquirer_name="LIC",
                    promoter_type="N",
                    acq_sale_type="Sale",
                    acquisition_mode="Market Sale",
                    reg_type="29(2)",
                    shares_acquired=None,
                    shares_sold=1000.0,
                    pct_acquired=None,
                    pct_after=3.0,
                    reported_ts_utc=_utc(2026, 11, 1, 10, 0, 0),
                    pct_sold=2.0,
                ),
            )
        )
        snap_sast = store.query_as_of("COFORGE", _utc(2026, 12, 31, 12, 0, 0))
        assert snap_sast.sast_filings[0].pct_sold == pytest.approx(2.0)

        # Prior pledge uses shp_date ordering
        store.upsert_pledges((p_old_rebroadcast, p_new))
        snap_m = store.query_as_of("MARICO", _utc(2026, 12, 31, 12, 0, 0))
        prior = store.get_prior_pledge("MARICO", as_of_utc=_utc(2026, 12, 31, 12, 0, 0))
        assert snap_m.latest_pledge is not None
        assert snap_m.latest_pledge.shp_date == date(2026, 9, 30)
        assert prior is not None
        assert prior.shp_date == date(2026, 6, 30)

    with pytest.raises(ValueError, match="timezone"):
        _parse_opt_iso_dt("2026-12-31T10:00:00")


def test_validate_db_path_rejects_wal_symlink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from catalyst_terminal.pit_store.schema import validate_db_path

    db = tmp_path / "pit.db"
    wal = tmp_path / "pit.db-wal"
    orig_is_symlink = Path.is_symlink

    def fake_is_symlink(self: Path) -> bool:
        if self == wal:
            return True
        return orig_is_symlink(self)

    monkeypatch.setattr(Path, "is_symlink", fake_is_symlink)
    with pytest.raises(PitStoreValidationError, match="symlink"):
        validate_db_path(db)

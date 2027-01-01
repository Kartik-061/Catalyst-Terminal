"""RED->GREEN unit & real-fixture tests for pure catalyst_terminal.forensics_engine."""

from __future__ import annotations

import ast
from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from catalyst_terminal.forensics_engine import (
    CostModel,
    ForensicFlagSeverity,
    ForensicsThresholds,
    ForensicsValidationError,
    MetricAvailability,
    SectorRegime,
    align_filing_to_nse_bars,
    classify_sector_regime,
    estimate_net_equity_pnl,
    evaluate_company_snapshot,
)
from catalyst_terminal.nse_client import (
    AnnouncementRecord,
    AvailabilitySource,
    BoardMeetingRecord,
    ConsolidationScope,
    FilingMetadata,
    FilingRevisionType,
    FilingTaxonomy,
    IndexConstituentRecord,
    IntegratedFilingsBatch,
    PitInsiderRecord,
    PledgeRecord,
    SastRecord,
    XbrlFactRecord,
    normalize_company_name,
    parse_xbrl_filing,
)
from catalyst_terminal.pit_store import PitStore, StoredFiling
from catalyst_terminal.pit_store.queries import AsOfSnapshot, SecurityRecord


def _utc(y: int, m: int, d: int, hh: int = 0, mm: int = 0, ss: int = 0) -> datetime:
    return datetime(y, m, d, hh, mm, ss, tzinfo=UTC)


def _fact(
    tag: str,
    val: float,
    *,
    start: date | None = None,
    end: date | None = None,
    instant: date | None = None,
    unit: str = "iso4217:INR",
) -> XbrlFactRecord:
    dur = (end - start).days + 1 if (start is not None and end is not None) else None
    return XbrlFactRecord(
        tag=tag,
        period_start=start,
        period_end=end,
        instant=instant,
        duration_days=dur,
        unit=unit,
        decimals="-6",
        numeric_value=val,
        text_value=None,
    )


def _stored_filing(
    *,
    seq_id: str,
    symbol: str,
    period_start: date | None,
    period_end: date,
    facts: tuple[XbrlFactRecord, ...],
    taxonomy: FilingTaxonomy = FilingTaxonomy.INDAS,
    scope: ConsolidationScope = ConsolidationScope.CONSOLIDATED,
    reporting_quarter: str | None = "Second quarter",
    rev_type: FilingRevisionType = FilingRevisionType.ORIGINAL,
) -> StoredFiling:
    return StoredFiling(
        seq_id=seq_id,
        raw_seq_id=seq_id,
        symbol=symbol,
        company_name=f"{symbol} Limited",
        filing_category="financials",
        revision_type=rev_type,
        consolidation_scope=scope,
        taxonomy=taxonomy,
        period_start=period_start,
        period_end=period_end,
        board_meeting_approval_date=period_end,
        reporting_quarter=reporting_quarter,
        level_of_rounding="Millions",
        audited=False,
        effective_available_at_utc=_utc(2026, 10, 23, 16, 0, 0),
        availability_source=AvailabilitySource.BROADCAST,
        raw_sha256="a" * 64,
        revision_remark=None,
        is_legacy=False,
        facts=facts,
    )


def _snapshot(
    *,
    symbol: str,
    filings: tuple[StoredFiling, ...],
    industry: str | None = "Information Technology",
    scope: ConsolidationScope = ConsolidationScope.CONSOLIDATED,
    as_of_utc: datetime | None = None,
    pledge: PledgeRecord | None = None,
    announcements: tuple[AnnouncementRecord, ...] = (),
    board_meetings: tuple[BoardMeetingRecord, ...] = (),
    sast_filings: tuple[SastRecord, ...] = (),
    pit_insiders: tuple[PitInsiderRecord, ...] = (),
) -> AsOfSnapshot:
    ts = as_of_utc or _utc(2026, 12, 31, 12, 0, 0)
    sec = SecurityRecord(
        symbol=symbol,
        company_name=f"{symbol} Ltd.",
        normalized_company_name=normalize_company_name(f"{symbol} Ltd."),
        industry=industry,
        series="EQ",
        current_isin="INE000A01001",
        index_names=("NIFTY MIDCAP 150",),
        updated_at_utc=ts,
    )
    return AsOfSnapshot(
        symbol=symbol,
        as_of_utc=ts,
        consolidation_scope=scope,
        security=sec,
        filings=filings,
        latest_pledge=pledge,
        latest_shareholding=None,
        announcements=announcements,
        board_meetings=board_meetings,
        corporate_actions=(),
        sast_filings=sast_filings,
        pit_insiders=pit_insiders,
    )


def test_coforge_real_xbrl_roundtrip_single_vs_two_filing_accruals_and_divergence(
    nse_fixtures_dir: Path,
) -> None:
    parsed = parse_xbrl_filing(
        (nse_fixtures_dir / "coforge_q2fy27.xml").read_bytes(),
        source_url="https://nsearchives.nseindia.in/corporate/xbrl/INTEGRATED_FILING_INDAS_1.xml",
    )
    meta = FilingMetadata(
        seq_id="208716",
        symbol="COFORGE",
        company_name="Coforge Limited",
        filing_category="financials",
        revision_type=FilingRevisionType.REVISION,
        consolidation_scope=ConsolidationScope.CONSOLIDATED,
        period_end=date(2026, 9, 30),
        audited=False,
        broadcast_ts_utc=None,
        revised_ts_utc=_utc(2026, 11, 3, 10, 35, 30),
        creation_ts_utc=_utc(2026, 11, 3, 10, 36, 20),
        effective_available_at_utc=_utc(2026, 11, 3, 10, 35, 30),
        availability_source=AvailabilitySource.REVISED,
        xbrl_url="https://nsearchives.nseindia.in/corporate/xbrl/208716.xml",
        pdf_url=None,
        revision_remark="Revised",
        is_legacy=False,
    )
    pledge = PledgeRecord(
        company_name="Coforge Limited",
        shp_date=date(2026, 9, 30),
        broadcast_ts_utc=_utc(2026, 12, 31, 11, 0, 0),
        tot_issued_shares=443_038_622,
        tot_promoter_holding=0,
        perc_promoter_holding=0.0,
        perc_promoter_shares_pledged=None,
        num_shares_pledged=15_658_539,
        perc_total_shares_pledged=3.54,
        symbol="COFORGE",
        normalized_company_name="COFORGE",
    )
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
        store.ingest_integrated_batch(
            IntegratedFilingsBatch(
                symbol="COFORGE",
                filings=(meta,),
                parsed_xbrl_by_seq_id={"208716": parsed},
                legacy_filings=(),
                dropped_legacy_count=0,
                warnings=(),
                truncated=False,
            ),
            ingested_at_utc=_utc(2026, 12, 31, 10, 0, 0),
        )
        store.upsert_pledges((pledge,))
        snap = store.query_as_of("COFORGE", _utc(2026, 12, 31, 12, 0, 0))

    # Standalone H1 CFO negative (-300.6 Cr) vs Consolidated (+1,081.1 Cr)
    sa_filing = _stored_filing(
        seq_id="208715",
        symbol="COFORGE",
        period_start=date(2026, 4, 1),
        period_end=date(2026, 9, 30),
        scope=ConsolidationScope.STANDALONE,
        facts=(
            _fact(
                "CashFlowsFromUsedInOperatingActivities",
                -3_006_000_000.0,
                start=date(2026, 4, 1),
                end=date(2026, 9, 30),
            ),
        ),
    )
    sa_snap = _snapshot(
        symbol="COFORGE",
        filings=(sa_filing,),
        scope=ConsolidationScope.STANDALONE,
    )

    report = evaluate_company_snapshot(snap, standalone_snapshot=sa_snap)
    assert report.sector_regime == SectorRegime.INDAS_CORPORATE
    assert report.consolidation_scope_used == "CONSOLIDATED"

    assert report.cfo_to_pat.availability == MetricAvailability.AVAILABLE
    assert report.cfo_to_pat.duration_days == 183
    assert report.cfo_to_pat.value == pytest.approx(10_811 / 11_366, rel=1e-4)

    # Single-filing coforge_q2fy27.xml lacks 2026-03-31 Assets -> MUST degrade cleanly
    assert report.cash_flow_accrual_ratio.value is None
    assert (
        report.cash_flow_accrual_ratio.availability == MetricAvailability.UNAVAILABLE_MISSING_FACT
    )

    # DSO and ICR prefer standalone 92d quarter when present
    assert report.dso_days.duration_days == 92
    assert report.dso_days.value == pytest.approx((54_915 / 61_708) * 92, rel=1e-4)
    assert report.interest_coverage.duration_days == 92
    assert report.interest_coverage.value == pytest.approx((7_989 + 1_080) / 1_080, rel=1e-4)

    # Computed D/E ignores broken XBRL DebtEquityRatio=0
    assert report.debt_to_equity.value == pytest.approx((14_036 + 42_421) / 225_367, rel=1e-4)

    # Inventories intentionally UNAVAILABLE_MISSING_FACT in V1
    assert report.inventory_days.value is None
    assert report.inventory_days.availability == MetricAvailability.UNAVAILABLE_MISSING_FACT

    codes = {f.code for f in report.flags}
    assert "NON_PROMOTER_ENCUMBRANCE_PRESENT" in codes
    assert "PROMOTER_PLEDGE_HIGH" not in codes
    assert "PROMOTER_PLEDGE_WATCH" not in codes
    assert "CONSOL_STANDALONE_CFO_DIVERGENCE" in codes
    assert "FILING_REVISION_PRESENT" in codes

    # Two-filing test (FY26 closing Assets 2026-03-31 + H1 FY27 Assets 2026-09-30)
    fy26 = _stored_filing(
        seq_id="190000",
        symbol="COFORGE",
        period_start=date(2025, 4, 1),
        period_end=date(2026, 3, 31),
        reporting_quarter="Fourth quarter",
        facts=(_fact("Assets", 148_810_000_000.0, instant=date(2026, 3, 31)),),
    )
    snap_two = _snapshot(symbol="COFORGE", filings=(snap.filings[0], fy26))
    rep_two = evaluate_company_snapshot(snap_two)
    avg_assets = (148_810_000_000.0 + 347_797_000_000.0) / 2.0
    raw_accrual = (11_366_000_000.0 - 10_811_000_000.0) / avg_assets
    expected_ann = raw_accrual * (365.0 / 183.0)
    assert rep_two.cash_flow_accrual_ratio.availability == MetricAvailability.AVAILABLE
    assert rep_two.cash_flow_accrual_ratio.value == pytest.approx(expected_ann, rel=1e-4)


def test_federalbnk_real_banking_xbrl_exempt_and_dual_sector_classification(
    nse_fixtures_dir: Path,
) -> None:
    parsed = parse_xbrl_filing(
        (nse_fixtures_dir / "federalbnk_latest.xml").read_bytes(),
        source_url="https://nsearchives.nseindia.in/corporate/xbrl/INTEGRATED_FILING_BANKING_1.xml",
    )
    meta = FilingMetadata(
        seq_id="204000",
        symbol="FEDERALBNK",
        company_name="The Federal Bank Limited",
        filing_category="financials",
        revision_type=FilingRevisionType.ORIGINAL,
        consolidation_scope=ConsolidationScope.CONSOLIDATED,
        period_end=date(2026, 9, 30),
        audited=False,
        broadcast_ts_utc=_utc(2026, 10, 16, 14, 0, 0),
        revised_ts_utc=None,
        creation_ts_utc=_utc(2026, 10, 16, 14, 0, 0),
        effective_available_at_utc=_utc(2026, 10, 16, 14, 0, 0),
        availability_source=AvailabilitySource.BROADCAST,
        xbrl_url="https://nsearchives.nseindia.in/corporate/xbrl/204000.xml",
        pdf_url=None,
        revision_remark=None,
        is_legacy=False,
    )
    with PitStore(":memory:") as store:
        store.upsert_securities(
            (
                IndexConstituentRecord(
                    "FEDERALBNK",
                    "The Federal Bank Ltd.",
                    "Financial Services",
                    "EQ",
                    "INE171A01029",
                    "NIFTY MIDCAP 150",
                ),
            ),
            updated_at_utc=_utc(2026, 12, 31, 10, 0, 0),
        )
        store.ingest_integrated_batch(
            IntegratedFilingsBatch(
                symbol="FEDERALBNK",
                filings=(meta,),
                parsed_xbrl_by_seq_id={"204000": parsed},
                legacy_filings=(),
                dropped_legacy_count=0,
                warnings=(),
                truncated=False,
            ),
            ingested_at_utc=_utc(2026, 12, 31, 10, 0, 0),
        )
        snap = store.query_as_of("FEDERALBNK", _utc(2026, 12, 31, 12, 0, 0))

    rep = evaluate_company_snapshot(snap)
    assert rep.sector_regime == SectorRegime.SECTOR_EXEMPT_BANKING
    assert rep.cfo_to_pat.availability == MetricAvailability.EXEMPT_SECTOR
    assert rep.dso_days.availability == MetricAvailability.EXEMPT_SECTOR
    assert rep.debt_to_equity.availability == MetricAvailability.EXEMPT_SECTOR
    assert rep.gross_npa_ratio.value == pytest.approx(0.0132)
    # Prefers standalone 92d quarter (0.0033) over 183d cumulative (0.0064)
    assert rep.return_on_assets.duration_days == 92
    assert rep.return_on_assets.value == pytest.approx(0.0033)
    assert any(f.code == "SECTOR_EXEMPT_BANKING" for f in rep.flags)

    # Industry-only exemptions + explicit override symbol set
    sec_fin = SecurityRecord(
        "MOTILALOFS", "Motilal", "MOTILAL", "Financial Services", "EQ", None, (), _utc(2026, 12, 31)
    )
    sec_ins = SecurityRecord(
        "SBILIFE", "SBI Life", "SBI LIFE", "Life Insurance", "EQ", None, (), _utc(2026, 12, 31)
    )
    sec_it = SecurityRecord(
        "PAYTM", "Paytm", "PAYTM", "Information Technology", "EQ", None, (), _utc(2026, 12, 31)
    )
    assert classify_sector_regime(sec_fin, None) == SectorRegime.SECTOR_EXEMPT_FINANCIALS
    assert classify_sector_regime(sec_ins, None) == SectorRegime.SECTOR_EXEMPT_INSURANCE
    assert (
        classify_sector_regime(
            sec_it,
            None,
            ForensicsThresholds(extra_financial_exempt_symbols=frozenset({"PAYTM"})),
        )
        == SectorRegime.SECTOR_EXEMPT_FINANCIALS
    )


def test_q3_9m_ytd_still_tags_q1_q3_omitted_and_blocks_mid_period_opening_assets() -> None:
    # NSE Q3 carries ~275d 9M YTD span -> MUST detect reporting_quarter FIRST!
    q3 = _stored_filing(
        seq_id="q3",
        symbol="TESTCO",
        period_start=date(2026, 4, 1),
        period_end=date(2026, 12, 31),
        reporting_quarter="Third quarter",
        facts=(
            _fact(
                "RevenueFromOperations",
                100.0,
                start=date(2026, 4, 1),
                end=date(2026, 12, 31),
            ),
            _fact(
                "ProfitLossForPeriod",
                20.0,
                start=date(2026, 4, 1),
                end=date(2026, 12, 31),
            ),
        ),
    )
    rep_q3 = evaluate_company_snapshot(_snapshot(symbol="TESTCO", filings=(q3,)))
    assert rep_q3.cfo_to_pat.availability == MetricAvailability.UNAVAILABLE_Q1_Q3_OMITTED
    assert (
        rep_q3.cash_flow_accrual_ratio.availability == MetricAvailability.UNAVAILABLE_Q1_Q3_OMITTED
    )

    # Mid-period Q1 Assets (2026-06-30) MUST NOT be H1 opening Assets
    q1_assets = _stored_filing(
        seq_id="q1",
        symbol="TESTCO",
        period_start=date(2026, 4, 1),
        period_end=date(2026, 6, 30),
        reporting_quarter="First quarter",
        facts=(_fact("Assets", 500.0, instant=date(2026, 6, 30)),),
    )
    h1_with_equity_parent = _stored_filing(
        seq_id="h1",
        symbol="TESTCO",
        period_start=date(2026, 4, 1),
        period_end=date(2026, 9, 30),
        reporting_quarter="Second quarter",
        facts=(
            _fact("ProfitLossForPeriod", 50.0, start=date(2026, 4, 1), end=date(2026, 9, 30)),
            _fact(
                "CashFlowsFromUsedInOperatingActivities",
                10.0,
                start=date(2026, 4, 1),
                end=date(2026, 9, 30),
            ),
            _fact("Assets", 1000.0, instant=date(2026, 9, 30)),
            _fact("BorrowingsCurrent", 300.0, instant=date(2026, 9, 30)),
            _fact("BorrowingsNoncurrent", 200.0, instant=date(2026, 9, 30)),
            _fact("EquityAttributableToOwnersOfParent", 400.0, instant=date(2026, 9, 30)),
        ),
    )
    rep = evaluate_company_snapshot(
        _snapshot(symbol="TESTCO", filings=(h1_with_equity_parent, q1_assets))
    )
    assert rep.cash_flow_accrual_ratio.value is None
    assert rep.cash_flow_accrual_ratio.availability == MetricAvailability.UNAVAILABLE_MISSING_FACT
    # Equity fallback works cleanly when Equity tag is absent
    assert rep.debt_to_equity.value == pytest.approx(500.0 / 400.0)
    assert "EquityAttributableToOwnersOfParent" in rep.debt_to_equity.detail


def test_governance_and_event_flags_cover_pledge_insider_sast_revision_and_keywords() -> None:
    pledge_curr = PledgeRecord(
        company_name="RiskCo Ltd.",
        shp_date=date(2026, 9, 30),
        broadcast_ts_utc=_utc(2026, 12, 20),
        tot_issued_shares=1000,
        tot_promoter_holding=500,
        perc_promoter_holding=50.0,
        perc_promoter_shares_pledged=28.0,
        num_shares_pledged=140,
        perc_total_shares_pledged=14.0,
        symbol="RISKCO",
        normalized_company_name="RISKCO",
    )
    pledge_prev = PledgeRecord(
        company_name="RiskCo Ltd.",
        shp_date=date(2026, 6, 30),
        broadcast_ts_utc=_utc(2026, 9, 20),
        tot_issued_shares=1000,
        tot_promoter_holding=500,
        perc_promoter_holding=50.0,
        perc_promoter_shares_pledged=18.0,
        num_shares_pledged=90,
        perc_total_shares_pledged=9.0,
        symbol="RISKCO",
        normalized_company_name="RISKCO",
    )
    pit = (
        PitInsiderRecord(
            "1",
            "RISKCO",
            "A",
            "Promoter",
            "Market Sale",
            "SELL",
            100.0,
            30_000_000.0,
            None,
            None,
            _utc(2026, 12, 1),
            None,
        ),
        PitInsiderRecord(
            "2",
            "RISKCO",
            "B",
            "Director",
            "Sale",
            "SELL",
            100.0,
            25_000_000.0,
            None,
            None,
            _utc(2026, 12, 10),
            None,
        ),
    )
    sast = (
        SastRecord(
            "s1",
            "RISKCO",
            "BigHolder",
            "Y",
            "Sale",
            "Open Market",
            "Reg29(2)",
            None,
            100.0,
            2.0,
            8.0,
            _utc(2026, 12, 15),
        ),
    )
    anns = (
        AnnouncementRecord(
            "a1",
            "RISKCO",
            None,
            "RiskCo",
            "Resignation",
            "Statutory auditor has resigned",
            _utc(2026, 12, 10),
            _utc(2026, 12, 10),
            None,
            False,
        ),
        AnnouncementRecord(
            "a2",
            "RISKCO",
            None,
            "RiskCo",
            "Credit Rating",
            "Rating downgraded to BB",
            _utc(2026, 12, 12),
            _utc(2026, 12, 12),
            None,
            False,
        ),
    )
    bms = (
        BoardMeetingRecord(
            "RISKCO",
            None,
            "RiskCo",
            date(2027, 1, 5),
            "Financial Results",
            "Q3",
            _utc(2026, 12, 20),
            None,
        ),
    )
    snap = _snapshot(
        symbol="RISKCO",
        filings=(),
        pledge=pledge_curr,
        announcements=anns,
        board_meetings=bms,
        sast_filings=sast,
        pit_insiders=pit,
        as_of_utc=_utc(2026, 12, 31, 10, 0, 0),
    )
    rep = evaluate_company_snapshot(snap, prior_pledge=pledge_prev, revision_count_180d=2)
    codes = {f.code for f in rep.flags}
    assert "PROMOTER_PLEDGE_HIGH" in codes
    assert "PROMOTER_PLEDGE_SPIKE" in codes
    assert "INSIDER_CLUSTER_SELLING" in codes
    assert "SAST_SUBSTANTIAL_SALE" in codes
    assert "REVISION_CHURN_HIGH" in codes
    assert "PRE_EARNINGS_BINARY_RISK" in codes
    assert "AUDITOR_RESIGNATION" in codes
    assert "CREDIT_RATING_DOWNGRADE" in codes
    assert rep.flags[0].severity == ForensicFlagSeverity.RISK


def test_bar_alignment_1530_ist_and_conservative_loss_trade_tax() -> None:
    cal = [
        date(2026, 10, 22),
        date(2026, 10, 23),  # Fri
        date(2026, 10, 26),  # Mon
        date(2026, 10, 27),  # Tue
    ]
    # 15:29:59 IST on Friday -> 09:59:59 UTC
    pre_close = align_filing_to_nse_bars(_utc(2026, 10, 23, 9, 59, 59), cal)
    assert pre_close.is_after_market_close is False
    assert pre_close.event_reaction_date == date(2026, 10, 23)
    assert pre_close.actionable_entry_date == date(2026, 10, 26)
    assert pre_close.actionable_entry_bar_type == "NEXT_OPEN"

    # Exactly 15:30:00 IST on Friday -> 10:00:00 UTC
    at_close = align_filing_to_nse_bars(_utc(2026, 10, 23, 10, 0, 0), cal)
    assert at_close.is_after_market_close is True
    assert at_close.event_reaction_date == date(2026, 10, 26)
    assert at_close.actionable_entry_date == date(2026, 10, 26)

    # Saturday -> Monday
    weekend = align_filing_to_nse_bars(_utc(2026, 10, 24, 6, 0, 0), cal)
    assert weekend.is_after_market_close is True
    assert weekend.event_reaction_date == date(2026, 10, 26)
    assert weekend.actionable_entry_date == date(2026, 10, 26)

    with pytest.raises(ForensicsValidationError, match="timezone-aware"):
        align_filing_to_nse_bars(datetime(2026, 10, 23, 10, 0, 0), cal)
    with pytest.raises(ForensicsValidationError, match="trading session"):
        align_filing_to_nse_bars(_utc(2026, 10, 27, 10, 0, 0), cal)

    cost = CostModel()
    win = estimate_net_equity_pnl(
        buy_notional_inr=100_000.0,
        sell_notional_inr=110_000.0,
        is_ltcg=False,
        cost_model=cost,
    )
    assert win.gross_pnl_inr == pytest.approx(10_000.0)
    assert win.tax_inr == pytest.approx(2_080.0)
    assert win.charges_inr == pytest.approx(100.0 + 110.0 + 15.0 + 17.70)
    assert win.net_pnl_inr == pytest.approx(10_000.0 - 242.70 - 2_080.0)

    loss = estimate_net_equity_pnl(
        buy_notional_inr=100_000.0,
        sell_notional_inr=90_000.0,
        is_ltcg=False,
        cost_model=cost,
    )
    assert loss.tax_inr == 0.0  # conservative floor: zero negative-tax rebate
    assert loss.charges_inr == pytest.approx(100.0 + 90.0 + 15.0 + 17.70)
    assert loss.net_pnl_inr == pytest.approx(-10_000.0 - 222.70)


def test_forensics_engine_has_zero_sqlite_or_httpx_imports() -> None:
    pkg_dir = Path(__file__).parent.parent / "src" / "catalyst_terminal" / "forensics_engine"
    for py_file in pkg_dir.glob("*.py"):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert alias.name.split(".")[0] not in {"sqlite3", "httpx", "requests"}
            if isinstance(node, ast.ImportFrom) and node.module:
                assert node.module.split(".")[0] not in {"sqlite3", "httpx", "requests"}


def test_quality_risk_watch_flags_deltas_and_edge_degradations() -> None:
    fy_prev = _stored_filing(
        seq_id="p0",
        symbol="STRESS",
        period_start=date(2026, 4, 1),
        period_end=date(2026, 6, 30),
        reporting_quarter="First quarter",
        facts=(
            _fact("Assets", 1_000.0, instant=date(2026, 3, 31)),
            _fact("RevenueFromOperations", 100.0, start=date(2026, 4, 1), end=date(2026, 6, 30)),
            _fact("TradeReceivablesCurrent", 100.0, instant=date(2026, 6, 30)),
        ),
    )
    h1_stress = _stored_filing(
        seq_id="c1",
        symbol="STRESS",
        period_start=date(2026, 4, 1),
        period_end=date(2026, 9, 30),
        reporting_quarter="Second quarter",
        facts=(
            _fact("ProfitLossForPeriod", 200.0, start=date(2026, 4, 1), end=date(2026, 9, 30)),
            _fact(
                "CashFlowsFromUsedInOperatingActivities",
                20.0,
                start=date(2026, 4, 1),
                end=date(2026, 9, 30),
            ),
            _fact("Assets", 1_000.0, instant=date(2026, 9, 30)),
            _fact("RevenueFromOperations", 100.0, start=date(2026, 7, 1), end=date(2026, 9, 30)),
            _fact("TradeReceivablesCurrent", 150.0, instant=date(2026, 9, 30)),
            _fact("BorrowingsCurrent", 1_500.0, instant=date(2026, 9, 30)),
            _fact("BorrowingsNoncurrent", 1_000.0, instant=date(2026, 9, 30)),
            _fact("Equity", 1_000.0, instant=date(2026, 9, 30)),
            _fact("ProfitBeforeTax", 10.0, start=date(2026, 7, 1), end=date(2026, 9, 30)),
            _fact("FinanceCosts", 100.0, start=date(2026, 7, 1), end=date(2026, 9, 30)),
        ),
    )
    sa_watch = _stored_filing(
        seq_id="sa1",
        symbol="STRESS",
        period_start=date(2026, 4, 1),
        period_end=date(2026, 9, 30),
        scope=ConsolidationScope.STANDALONE,
        facts=(
            _fact(
                "CashFlowsFromUsedInOperatingActivities",
                2_000_000_000.0,
                start=date(2026, 4, 1),
                end=date(2026, 9, 30),
            ),
        ),
    )
    h1_stress_big_cfo = _stored_filing(
        seq_id="c1",
        symbol="STRESS",
        period_start=date(2026, 4, 1),
        period_end=date(2026, 9, 30),
        reporting_quarter="Second quarter",
        facts=(
            *h1_stress.facts[:1],
            _fact(
                "CashFlowsFromUsedInOperatingActivities",
                600_000_000.0,
                start=date(2026, 4, 1),
                end=date(2026, 9, 30),
            ),
            *h1_stress.facts[2:],
        ),
    )
    rep = evaluate_company_snapshot(_snapshot(symbol="STRESS", filings=(h1_stress, fy_prev)))
    codes = {f.code for f in rep.flags}
    assert "LOW_CFO_TO_PAT" in codes
    assert "HIGH_ACCRUALS" in codes
    assert "HIGH_DSO" in codes
    assert "DSO_SPIKE" in codes
    assert "HIGH_DEBT_TO_EQUITY" in codes
    assert "LOW_INTEREST_COVERAGE" in codes

    rep_watch = evaluate_company_snapshot(
        _snapshot(symbol="STRESS", filings=(h1_stress_big_cfo,)),
        standalone_snapshot=_snapshot(
            symbol="STRESS",
            filings=(sa_watch,),
            scope=ConsolidationScope.STANDALONE,
        ),
    )
    assert any(
        f.code == "CONSOL_STANDALONE_CFO_DIVERGENCE" and f.severity == ForensicFlagSeverity.WATCH
        for f in rep_watch.flags
    )

    # Duration mismatch: 183d CFO with only 92d PAT -> UNAVAILABLE_DURATION_MISMATCH
    mismatch = _stored_filing(
        seq_id="mm",
        symbol="MM",
        period_start=date(2026, 4, 1),
        period_end=date(2026, 9, 30),
        facts=(
            _fact(
                "CashFlowsFromUsedInOperatingActivities",
                100.0,
                start=date(2026, 4, 1),
                end=date(2026, 9, 30),
            ),
            _fact("ProfitLossForPeriod", 50.0, start=date(2026, 7, 1), end=date(2026, 9, 30)),
            _fact("BorrowingsCurrent", 10.0, instant=date(2026, 9, 30)),
            _fact("BorrowingsNoncurrent", 10.0, instant=date(2026, 9, 30)),
            _fact("Equity", 0.0, instant=date(2026, 9, 30)),
            _fact("ProfitBeforeTax", 10.0, start=date(2026, 7, 1), end=date(2026, 9, 30)),
            _fact("FinanceCosts", 0.0, start=date(2026, 7, 1), end=date(2026, 9, 30)),
        ),
    )
    rep_mm = evaluate_company_snapshot(_snapshot(symbol="MM", filings=(mismatch,)))
    assert rep_mm.cfo_to_pat.availability == MetricAvailability.UNAVAILABLE_DURATION_MISMATCH
    assert rep_mm.debt_to_equity.availability == MetricAvailability.UNAVAILABLE_ZERO_DENOMINATOR
    assert rep_mm.interest_coverage.availability == MetricAvailability.UNAVAILABLE_ZERO_DENOMINATOR

    # Banking GNPA high + rising across comparable 92d spans
    b_prev = _stored_filing(
        seq_id="b0",
        symbol="BADBNK",
        period_start=date(2026, 4, 1),
        period_end=date(2026, 6, 30),
        taxonomy=FilingTaxonomy.BANKING,
        facts=(
            _fact(
                "PercentageOfGrossNpa",
                0.04,
                start=date(2026, 4, 1),
                end=date(2026, 6, 30),
                unit="xbrli:pure",
            ),
        ),
    )
    b_curr = _stored_filing(
        seq_id="b1",
        symbol="BADBNK",
        period_start=date(2026, 7, 1),
        period_end=date(2026, 9, 30),
        taxonomy=FilingTaxonomy.BANKING,
        facts=(
            _fact(
                "PercentageOfGrossNpa",
                0.06,
                start=date(2026, 7, 1),
                end=date(2026, 9, 30),
                unit="xbrli:pure",
            ),
        ),
    )
    rep_bnk = evaluate_company_snapshot(
        _snapshot(symbol="BADBNK", filings=(b_curr, b_prev), industry="Banks")
    )
    b_codes = {f.code for f in rep_bnk.flags}
    assert "GNPA_HIGH" in b_codes
    assert "GNPA_RISING" in b_codes

    # Empty filings snapshot degrades cleanly
    rep_empty = evaluate_company_snapshot(_snapshot(symbol="EMPTY", filings=()))
    assert rep_empty.consolidation_scope_used == "NONE"
    assert rep_empty.cfo_to_pat.availability == MetricAvailability.UNAVAILABLE_MISSING_FACT


def test_dso_spike_and_gnpa_rising_skip_intervening_q1_q3_filings() -> None:
    # filings[1] is a Q1 filing lacking TradeReceivablesCurrent; filings[2] is comparable 92d Q2!
    q2_curr = _stored_filing(
        seq_id="q2c",
        symbol="SCAN",
        period_start=date(2026, 7, 1),
        period_end=date(2026, 9, 30),
        facts=(
            _fact("RevenueFromOperations", 100.0, start=date(2026, 7, 1), end=date(2026, 9, 30)),
            _fact("TradeReceivablesCurrent", 150.0, instant=date(2026, 9, 30)),
        ),
    )
    q1_gap = _stored_filing(
        seq_id="q1g",
        symbol="SCAN",
        period_start=date(2026, 4, 1),
        period_end=date(2026, 6, 30),
        reporting_quarter="First quarter",
        facts=(
            _fact("RevenueFromOperations", 90.0, start=date(2026, 4, 1), end=date(2026, 6, 30)),
        ),
    )
    q2_prev = _stored_filing(
        seq_id="q2p",
        symbol="SCAN",
        period_start=date(2025, 7, 1),
        period_end=date(2025, 9, 30),
        facts=(
            _fact("RevenueFromOperations", 100.0, start=date(2025, 7, 1), end=date(2025, 9, 30)),
            _fact("TradeReceivablesCurrent", 100.0, instant=date(2025, 9, 30)),
        ),
    )
    rep = evaluate_company_snapshot(_snapshot(symbol="SCAN", filings=(q2_curr, q1_gap, q2_prev)))
    assert any(f.code == "DSO_SPIKE" for f in rep.flags)

    b_curr = _stored_filing(
        seq_id="bc",
        symbol="SCANBNK",
        period_start=date(2026, 7, 1),
        period_end=date(2026, 9, 30),
        taxonomy=FilingTaxonomy.BANKING,
        facts=(
            _fact(
                "PercentageOfGrossNpa",
                0.04,
                start=date(2026, 7, 1),
                end=date(2026, 9, 30),
                unit="xbrli:pure",
            ),
        ),
    )
    b_gap = _stored_filing(
        seq_id="bg",
        symbol="SCANBNK",
        period_start=date(2026, 4, 1),
        period_end=date(2026, 6, 30),
        taxonomy=FilingTaxonomy.BANKING,
        facts=(),
    )
    b_prev = _stored_filing(
        seq_id="bp",
        symbol="SCANBNK",
        period_start=date(2025, 7, 1),
        period_end=date(2025, 9, 30),
        taxonomy=FilingTaxonomy.BANKING,
        facts=(
            _fact(
                "PercentageOfGrossNpa",
                0.03,
                start=date(2025, 7, 1),
                end=date(2025, 9, 30),
                unit="xbrli:pure",
            ),
        ),
    )
    rep_b = evaluate_company_snapshot(
        _snapshot(symbol="SCANBNK", filings=(b_curr, b_gap, b_prev), industry="Banks")
    )
    assert any(f.code == "GNPA_RISING" for f in rep_b.flags)


def test_one_sided_borrowings_on_full_bs_and_missing_assets_guard() -> None:
    full_bs_one_sided = _stored_filing(
        seq_id="os1",
        symbol="ONESIDE",
        period_start=date(2026, 4, 1),
        period_end=date(2026, 9, 30),
        facts=(
            _fact("Assets", 2_000.0, instant=date(2026, 9, 30)),
            _fact("Equity", 1_000.0, instant=date(2026, 9, 30)),
            _fact("BorrowingsCurrent", 250.0, instant=date(2026, 9, 30)),
        ),
    )
    rep_ok = evaluate_company_snapshot(_snapshot(symbol="ONESIDE", filings=(full_bs_one_sided,)))
    assert rep_ok.debt_to_equity.availability == MetricAvailability.AVAILABLE
    assert rep_ok.debt_to_equity.value == pytest.approx(0.25)

    # Without Assets instant, one-sided borrowing MUST remain UNAVAILABLE_MISSING_FACT
    partial_bs = _stored_filing(
        seq_id="os2",
        symbol="ONESIDE",
        period_start=date(2026, 4, 1),
        period_end=date(2026, 9, 30),
        facts=(
            _fact("Equity", 1_000.0, instant=date(2026, 9, 30)),
            _fact("BorrowingsCurrent", 250.0, instant=date(2026, 9, 30)),
        ),
    )
    rep_miss = evaluate_company_snapshot(_snapshot(symbol="ONESIDE", filings=(partial_bs,)))
    assert rep_miss.debt_to_equity.availability == MetricAvailability.UNAVAILABLE_MISSING_FACT

    # Both borrowing tags omitted even with Assets+Equity -> UNAVAILABLE_MISSING_FACT
    no_borr = _stored_filing(
        seq_id="os3",
        symbol="ONESIDE",
        period_start=date(2026, 4, 1),
        period_end=date(2026, 9, 30),
        facts=(
            _fact("Assets", 2_000.0, instant=date(2026, 9, 30)),
            _fact("Equity", 1_000.0, instant=date(2026, 9, 30)),
        ),
    )
    rep_none = evaluate_company_snapshot(_snapshot(symbol="ONESIDE", filings=(no_borr,)))
    assert rep_none.debt_to_equity.availability == MetricAvailability.UNAVAILABLE_MISSING_FACT


def test_self_defending_pit_upper_bounds_scope_guard_and_scorer_validation() -> None:
    as_of = _utc(2026, 12, 31, 10, 0, 0)
    future_ts = _utc(2027, 1, 10, 10, 0, 0)
    pit = (
        PitInsiderRecord(
            "f1",
            "DEF",
            "X",
            "Promoter",
            "Sale",
            "SELL",
            10.0,
            40_000_000.0,
            None,
            None,
            future_ts,
            None,
        ),
        PitInsiderRecord(
            "f2",
            "DEF",
            "Y",
            "Director",
            "Sale",
            "SELL",
            10.0,
            40_000_000.0,
            None,
            None,
            future_ts,
            None,
        ),
    )
    sast = (
        SastRecord(
            "s1",
            "DEF",
            "Z",
            "Y",
            "Sale",
            "Open Market",
            "Reg29(2)",
            None,
            10.0,
            1.0,
            5.0,
            future_ts,
        ),
    )
    anns = (
        AnnouncementRecord(
            "a1",
            "DEF",
            None,
            "Def",
            "Resign",
            "auditor resigned",
            future_ts,
            future_ts,
            None,
            False,
        ),
    )
    bms = (
        BoardMeetingRecord(
            "DEF", None, "Def", date(2027, 1, 3), "Results", "Future", future_ts, None
        ),
    )
    consol_f = _stored_filing(
        seq_id="cf",
        symbol="DEF",
        period_start=date(2026, 4, 1),
        period_end=date(2026, 9, 30),
        scope=ConsolidationScope.CONSOLIDATED,
        facts=(
            _fact(
                "CashFlowsFromUsedInOperatingActivities",
                1_000_000_000.0,
                start=date(2026, 4, 1),
                end=date(2026, 9, 30),
            ),
        ),
    )
    snap = _snapshot(
        symbol="DEF",
        filings=(consol_f,),
        as_of_utc=as_of,
        announcements=anns,
        board_meetings=bms,
        sast_filings=sast,
        pit_insiders=pit,
    )
    # Passing a CONSOLIDATED snapshot into standalone_snapshot must NOT self-compare to 0.0
    rep = evaluate_company_snapshot(snap, standalone_snapshot=snap)
    codes = {f.code for f in rep.flags}
    assert "INSIDER_CLUSTER_SELLING" not in codes
    assert "SAST_SUBSTANTIAL_SALE" not in codes
    assert "AUDITOR_RESIGNATION" not in codes
    assert "PRE_EARNINGS_BINARY_RISK" not in codes
    assert rep.consol_standalone_cfo_gap_inr.value is None
    assert (
        rep.consol_standalone_cfo_gap_inr.availability
        == MetricAvailability.UNAVAILABLE_MISSING_FACT
    )

    naive_snap = _snapshot(symbol="DEF", filings=(), as_of_utc=datetime(2026, 12, 31, 10, 0, 0))
    with pytest.raises(ForensicsValidationError, match="timezone-aware"):
        evaluate_company_snapshot(naive_snap)
    with pytest.raises(ForensicsValidationError, match="revision_count_180d"):
        evaluate_company_snapshot(snap, revision_count_180d=-1)
    with pytest.raises(ForensicsValidationError, match="revision_count_180d"):
        evaluate_company_snapshot(snap, revision_count_180d=True)


def test_thresholds_validate_all_fields_and_monotonic_ordering() -> None:
    with pytest.raises(ForensicsValidationError):
        ForensicsThresholds(accrual_watch_ratio=0.15, accrual_risk_ratio=0.10)
    with pytest.raises(ForensicsValidationError):
        ForensicsThresholds(cfo_pat_risk_min=0.80, cfo_pat_watch_min=0.60)
    with pytest.raises(ForensicsValidationError):
        ForensicsThresholds(de_watch_ratio=3.0, de_risk_ratio=2.0)
    with pytest.raises(ForensicsValidationError):
        ForensicsThresholds(icr_risk_min=5.0, icr_watch_min=3.0)
    with pytest.raises(ForensicsValidationError):
        ForensicsThresholds(gnpa_watch_ratio=0.06, gnpa_risk_ratio=0.05)
    with pytest.raises(ForensicsValidationError):
        ForensicsThresholds(promoter_pledge_watch_pct=30.0, promoter_pledge_risk_pct=25.0)
    with pytest.raises(ForensicsValidationError):
        ForensicsThresholds(pre_earnings_risk_days=20, pre_earnings_watch_days=14)
    with pytest.raises(ForensicsValidationError):
        ForensicsThresholds(insider_sell_min_txns=0)
    with pytest.raises(ForensicsValidationError):
        ForensicsThresholds(revision_churn_lookback_days=0)


def test_v1_1_regulatory_regex_filters_boilerplate_and_keeps_enforcement() -> None:
    as_of = _utc(2026, 12, 31, 10, 0, 0)
    ts = _utc(2026, 12, 10, 10, 0, 0)
    boilerplate = (
        ("b1", "Trading Window", "Closure pursuant to SEBI (Prohibition of Insider Trading)"),
        ("b2", "Certificate", "Certificate under SEBI (Depositories and Participants) Reg 2018"),
        ("b3", "Updates", "Director is not debarred by any SEBI order"),
        ("b4", "Updates", "Regulation 30 Reconstitution of Board Committees under SEBI LODR"),
        ("b5", "Certificate", "Compliance under Regulation 74(5) of SEBI"),
        ("b6", "Disclosure", "Disclosure under SEBI Takeover Regulations 31(4)"),
    )
    anns_neg = tuple(
        AnnouncementRecord(sid, "CO", None, "Co", desc, txt, ts, ts, None, False)
        for sid, desc, txt in boilerplate
    )
    rep_neg = evaluate_company_snapshot(_snapshot(symbol="CO", filings=(), announcements=anns_neg))
    codes_neg = {f.code for f in rep_neg.flags}
    assert "REGULATORY_OR_TAX_NOTICE" not in codes_neg
    assert any(
        f.code == "NO_NSE_FILINGS_AVAILABLE" and f.severity == ForensicFlagSeverity.INFO
        for f in rep_neg.flags
    )

    for desc, txt in (
        ("General Updates", "SEBI penalty under Regulation 30 paid for non-compliance"),
        ("General Updates", "Stay on GST demand order received by subsidiary"),
        ("Updates", "Income tax search and seizure raid conducted at office"),
    ):
        ann = AnnouncementRecord("p1", "CO", None, "Co", desc, txt, ts, ts, None, False)
        rep_pos = evaluate_company_snapshot(
            _snapshot(symbol="CO", filings=(), as_of_utc=as_of, announcements=(ann,))
        )
        assert "REGULATORY_OR_TAX_NOTICE" in {f.code for f in rep_pos.flags}


def test_v1_1_directional_consol_standalone_cfo_divergence_suppresses_positive_watch() -> None:
    consol_higher = _stored_filing(
        seq_id="ch",
        symbol="GLOB",
        period_start=date(2026, 4, 1),
        period_end=date(2026, 9, 30),
        scope=ConsolidationScope.CONSOLIDATED,
        facts=(
            _fact(
                "CashFlowsFromUsedInOperatingActivities",
                2_000_000_000.0,
                start=date(2026, 4, 1),
                end=date(2026, 9, 30),
            ),
        ),
    )
    sa_lower = _stored_filing(
        seq_id="sl",
        symbol="GLOB",
        period_start=date(2026, 4, 1),
        period_end=date(2026, 9, 30),
        scope=ConsolidationScope.STANDALONE,
        facts=(
            _fact(
                "CashFlowsFromUsedInOperatingActivities",
                600_000_000.0,
                start=date(2026, 4, 1),
                end=date(2026, 9, 30),
            ),
        ),
    )
    rep = evaluate_company_snapshot(
        _snapshot(symbol="GLOB", filings=(consol_higher,)),
        standalone_snapshot=_snapshot(
            symbol="GLOB", filings=(sa_lower,), scope=ConsolidationScope.STANDALONE
        ),
    )
    assert rep.consol_standalone_cfo_gap_inr.value == pytest.approx(1_400_000_000.0)
    assert "CONSOL_STANDALONE_CFO_DIVERGENCE" not in {f.code for f in rep.flags}


def test_v1_3_regulatory_it_pronoun_boilerplate_override_and_bounded_dotall() -> None:
    import time

    as_of = _utc(2026, 12, 31, 10, 0, 0)
    ts = _utc(2026, 12, 10, 10, 0, 0)
    false_positives = (
        ("fp1", "Update", "The company conducted an internal investigation and it found no issue."),
        ("fp2", "Update", "Clarification: no fine was levied and it has no impact on operations."),
        ("fp3", "Update", "Board reviewed penalty clause; it applies only to delayed vendors."),
        ("fp4", "Debt", "Clarification: there has been no default on any loan or interest."),
        ("fp5", "Rating", "Credit rating reaffirmed at AA; no downgrade."),
        ("fp6", "Key Change", "CFO resignation noted; statutory auditor appointed for FY27."),
    )
    for sid, desc, txt in false_positives:
        ann = AnnouncementRecord(sid, "CO", None, "Co", desc, txt, ts, ts, None, False)
        rep = evaluate_company_snapshot(
            _snapshot(symbol="CO", filings=(), as_of_utc=as_of, announcements=(ann,))
        )
        codes = {f.code for f in rep.flags}
        assert "REGULATORY_OR_TAX_NOTICE" not in codes, txt
        assert "DEFAULT_OR_DEBT_STRESS" not in codes, txt
        assert "CREDIT_RATING_DOWNGRADE" not in codes, txt
        assert "AUDITOR_RESIGNATION" not in codes, txt

    true_positives = (
        (
            "tp1",
            "Order",
            "SEBI adjudication order imposing penalty of Rs 25 lakh for "
            "violation of trading window closure norms.",
        ),
        ("tp2", "Order", "SEBI imposed penalty under Takeover Regulations for delayed disclosure."),
        ("tp3", "SCN", "SEBI show-cause notice issued; director is not debarred pending order."),
        ("tp4", "Order", "Order received from SEBI\n imposing penalty of Rs 10 lakh."),
        ("tp5", "Tax", "IT department search conducted at Mumbai office."),
    )
    for sid, desc, txt in true_positives:
        ann = AnnouncementRecord(sid, "CO", None, "Co", desc, txt, ts, ts, None, False)
        rep = evaluate_company_snapshot(
            _snapshot(symbol="CO", filings=(), as_of_utc=as_of, announcements=(ann,))
        )
        assert "REGULATORY_OR_TAX_NOTICE" in {f.code for f in rep.flags}, txt

    # Quadratic backtracking check: 40 KB repeated keywords must evaluate rapidly (< 0.25s)
    evil = "default " * 5000 + "x"
    ann_evil = AnnouncementRecord("ev", "CO", None, "Co", "Evil", evil, ts, ts, None, False)
    t0 = time.perf_counter()
    evaluate_company_snapshot(
        _snapshot(symbol="CO", filings=(), as_of_utc=as_of, announcements=(ann_evil,))
    )
    assert time.perf_counter() - t0 < 0.25


def test_v1_3_direct_caller_pit_finiteness_duration_sector_and_scope_guards() -> None:
    from catalyst_terminal.forensics_engine.events import align_filing_to_nse_bars
    from catalyst_terminal.forensics_engine.sector import classify_sector_regime

    as_of = _utc(2026, 12, 31, 10, 0, 0)
    future_ts = _utc(2027, 1, 5, 10, 0, 0)

    # Undated board meeting fails closed; future pledge & future filing filtered out
    bm_none = BoardMeetingRecord("G", None, "G", date(2027, 1, 2), "Results", "Undated", None, None)
    future_pledge = PledgeRecord(
        "G", date(2026, 12, 31), future_ts, 100, 50, 50.0, 40.0, 20, 20.0, "G", None, "G"
    )
    nan_filing = _stored_filing(
        seq_id="nan1",
        symbol="G",
        period_start=date(2026, 4, 1),
        period_end=date(2026, 9, 30),
        facts=(
            _fact("CashFlowsFromUsedInOperatingActivities", float("nan"),
                  start=date(2026, 4, 1), end=date(2026, 9, 30)),
            _fact("ProfitLossForPeriod", 100.0, start=date(2026, 4, 1), end=date(2026, 9, 30)),
            _fact("RevenueFromOperations", 1000.0, start=date(2026, 9, 30), end=date(2026, 4, 1)),
        ),
    )
    snap = _snapshot(
        symbol="G",
        filings=(nan_filing,),
        as_of_utc=as_of,
        board_meetings=(bm_none,),
        pledge=future_pledge,
    )
    rep = evaluate_company_snapshot(snap)
    codes = {f.code for f in rep.flags}
    assert "PRE_EARNINGS_BINARY_RISK" not in codes
    assert "PROMOTER_PLEDGE_HIGH" not in codes
    assert rep.cfo_to_pat.value is None

    # Non-matching period_end in standalone_snapshot must NOT compare CFO
    consol_h1 = _stored_filing(
        seq_id="c1",
        symbol="G",
        period_start=date(2026, 4, 1),
        period_end=date(2026, 9, 30),
        scope=ConsolidationScope.CONSOLIDATED,
        facts=(
            _fact("CashFlowsFromUsedInOperatingActivities", 500_000_000.0,
                  start=date(2026, 4, 1), end=date(2026, 9, 30)),
        ),
    )
    sa_unk = _stored_filing(
        seq_id="u1",
        symbol="G",
        period_start=date(2026, 4, 1),
        period_end=date(2026, 9, 30),
        scope=ConsolidationScope.UNKNOWN,
        facts=(
            _fact("CashFlowsFromUsedInOperatingActivities", -900_000_000.0,
                  start=date(2026, 4, 1), end=date(2026, 9, 30)),
        ),
    )
    rep_unk = evaluate_company_snapshot(
        _snapshot(symbol="G", filings=(consol_h1,), as_of_utc=as_of),
        standalone_snapshot=_snapshot(
            symbol="G", filings=(sa_unk,), as_of_utc=as_of, scope=ConsolidationScope.UNKNOWN
        ),
    )
    assert rep_unk.consol_standalone_cfo_gap_inr.value is None

    # Sector: Non-Banking Finance Company -> SECTOR_EXEMPT_FINANCIALS, normalized exemption
    nbfc_sec = SecurityRecord(
        "NB", "NB", "NB", "Non-Banking Finance Company", "EQ", None, (), as_of
    )
    assert classify_sector_regime(nbfc_sec, None) == SectorRegime.SECTOR_EXEMPT_FINANCIALS
    it_sec = SecurityRecord("FOO", "Foo", "FOO", "IT", "EQ", None, (), as_of)
    th = ForensicsThresholds(extra_financial_exempt_symbols=frozenset({"FOO.NS"}))
    assert classify_sector_regime(it_sec, None, th) == SectorRegime.SECTOR_EXEMPT_FINANCIALS

    # "First half" must NOT classify as UNAVAILABLE_Q1_Q3_OMITTED
    h1_missing = _stored_filing(
        seq_id="h1m",
        symbol="G",
        period_start=date(2026, 4, 1),
        period_end=date(2026, 9, 30),
        reporting_quarter="First half",
        facts=(
            _fact("RevenueFromOperations", 100.0, start=date(2026, 4, 1), end=date(2026, 9, 30)),
        ),
    )
    rep_h1 = evaluate_company_snapshot(
        _snapshot(symbol="G", filings=(h1_missing,), as_of_utc=as_of)
    )
    assert rep_h1.cfo_to_pat.availability == MetricAvailability.UNAVAILABLE_MISSING_FACT

    # Non-UTC offset normalized to UTC in align_filing_to_nse_bars
    from datetime import timedelta, timezone

    ist_tz = timezone(timedelta(hours=5, minutes=30))
    aligned = align_filing_to_nse_bars(
        datetime(2026, 10, 23, 14, 0, 0, tzinfo=ist_tz),
        (date(2026, 10, 23), date(2026, 10, 26)),
    )
    assert aligned.effective_available_at_utc.utcoffset() == timedelta(0)

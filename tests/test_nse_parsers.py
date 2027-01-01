"""RED->GREEN unit tests for catalyst_terminal.nse_client.parsers using 2026-12-31 fixtures."""

from __future__ import annotations

from datetime import date
from pathlib import Path

import pytest

from catalyst_terminal.nse_client.contracts import (
    AvailabilitySource,
    ConsolidationScope,
    ExternalPayloadError,
    FilingRevisionType,
)
from catalyst_terminal.nse_client.parsers import (
    parse_board_meetings,
    parse_corporate_actions,
    parse_corporate_announcements,
    parse_event_calendar,
    parse_index_constituents_csv,
    parse_integrated_filings,
    parse_legacy_financial_results,
    parse_nextapi_financial_status,
    parse_nextapi_quote_metadata,
    parse_pit_insider,
    parse_pledge_data,
    parse_sast_reg29,
    parse_shareholding_master,
)


def test_parse_integrated_filings_handles_revision_null_broadcast_and_null_pdf(
    nse_fixtures_dir: Path,
) -> None:
    raw = (nse_fixtures_dir / "integrated_filing_coforge.json").read_text(encoding="utf-8")
    rows, total = parse_integrated_filings(raw, default_symbol="COFORGE")
    assert total == 24
    assert len(rows) == 6

    rev = rows[0]
    assert rev.seq_id == "208716"
    assert rev.revision_type == FilingRevisionType.REVISION
    assert rev.consolidation_scope == ConsolidationScope.CONSOLIDATED
    assert rev.period_end == date(2026, 9, 30)
    assert rev.broadcast_ts_utc is None
    assert rev.revised_ts_utc is not None
    assert rev.availability_source == AvailabilitySource.REVISED
    assert rev.effective_available_at_utc == rev.revised_ts_utc
    assert rev.pdf_url is None  # .../corporate/null must be normalized to None
    assert rev.xbrl_url is not None
    assert rev.xbrl_url.endswith(".xml")

    orig = rows[2]
    assert orig.revision_type == FilingRevisionType.ORIGINAL
    assert orig.availability_source == AvailabilitySource.BROADCAST
    assert orig.effective_available_at_utc == orig.broadcast_ts_utc


def test_parse_legacy_financial_results_drops_null_broadcast_date(
    nse_fixtures_dir: Path,
) -> None:
    raw = (nse_fixtures_dir / "legacy_fin_results_coforge.json").read_text(encoding="utf-8")
    kept, dropped = parse_legacy_financial_results(raw, default_symbol="COFORGE")
    assert len(kept) == 2
    assert dropped == 1  # 31-Mar-2005 has broadCastDate=None
    assert kept[0].is_legacy is True
    assert kept[0].consolidation_scope == ConsolidationScope.CONSOLIDATED
    assert kept[1].consolidation_scope == ConsolidationScope.STANDALONE
    assert all(r.effective_available_at_utc is not None for r in kept)


def test_parse_nextapi_quote_and_financial_status(nse_fixtures_dir: Path) -> None:
    quote_raw = (nse_fixtures_dir / "nextapi_quote_coforge.json").read_text(encoding="utf-8")
    meta = parse_nextapi_quote_metadata(quote_raw)
    assert meta.symbol == "COFORGE"
    assert meta.isin == "INE591G01025"
    assert meta.close_price == pytest.approx(2290.0)
    assert meta.last_update_utc is not None

    status_raw = (nse_fixtures_dir / "nextapi_financial_status_coforge.json").read_text(
        encoding="utf-8"
    )
    status_rows = parse_nextapi_financial_status(status_raw, symbol="COFORGE")
    assert len(status_rows) == 5
    assert status_rows[0].period_end == date(2026, 9, 30)
    assert status_rows[0].total_income_lakhs == pytest.approx(388440.0)
    assert status_rows[0].rebroadcast_ts_utc is not None


def test_parse_pledge_data_trims_whitespace_and_separates_promoter_fields(
    nse_fixtures_dir: Path,
) -> None:
    raw = (nse_fixtures_dir / "pledge_data_coforge.json").read_text(encoding="utf-8")
    rows = parse_pledge_data(raw)
    assert len(rows) == 1
    p = rows[0]
    assert p.company_name == "Coforge Limited"
    assert p.tot_promoter_holding == 0
    assert p.perc_promoter_holding == pytest.approx(0.0)
    assert p.perc_promoter_shares_pledged is None
    assert p.perc_total_shares_pledged == pytest.approx(3.54)
    assert p.num_shares_pledged == 15658539
    assert p.tot_issued_shares == 443038622
    assert p.shp_date == date(2026, 9, 30)
    assert p.broadcast_ts_utc is not None


def test_parse_pit_insider_fixes_sell_in_sec_acq_bug(nse_fixtures_dir: Path) -> None:
    raw = (nse_fixtures_dir / "pit_insider_coforge.json").read_text(encoding="utf-8")
    rows = parse_pit_insider(raw, default_symbol="COFORGE")
    assert len(rows) == 2
    sell = rows[0]
    assert sell.transaction_type == "Sell"
    assert sell.normalized_side == "SELL"
    assert sell.normalized_qty == pytest.approx(909.0)
    assert sell.normalized_value_inr == pytest.approx(6968394.0)
    assert sell.reported_ts_utc is not None


def test_parse_announcements_board_meetings_calendar_shareholding_sast_actions(
    nse_fixtures_dir: Path,
) -> None:
    anns = parse_corporate_announcements(
        (nse_fixtures_dir / "corp_announcements_coforge.json").read_text(encoding="utf-8"),
        default_symbol="COFORGE",
    )
    assert len(anns) == 3
    assert anns[0].isin == "INE591G01017"  # stale pre-split ISIN preserved honestly
    assert anns[0].announcement_ts_utc is not None

    bms = parse_board_meetings(
        (nse_fixtures_dir / "board_meetings_coforge.json").read_text(encoding="utf-8"),
        default_symbol="COFORGE",
    )
    assert len(bms) == 3
    assert bms[0].meeting_date == date(2027, 1, 22)
    assert bms[0].symbol == "COFORGE"

    cal = parse_event_calendar(
        (nse_fixtures_dir / "event_calendar_sample.json").read_text(encoding="utf-8")
    )
    assert len(cal) == 3
    assert cal[0].symbol == "HEGAM"
    assert cal[0].event_date == date(2027, 1, 1)

    shp = parse_shareholding_master(
        (nse_fixtures_dir / "shareholding_coforge.json").read_text(encoding="utf-8"),
        default_symbol="COFORGE",
    )
    assert len(shp) == 2
    assert shp[0].period_end == date(2026, 9, 30)
    assert shp[0].promoter_pct == pytest.approx(0.0)
    assert shp[0].public_pct == pytest.approx(100.0)

    sast = parse_sast_reg29(
        (nse_fixtures_dir / "sast_reg29_coforge.json").read_text(encoding="utf-8"),
        default_symbol="COFORGE",
    )
    assert len(sast) == 2
    assert sast[0].acquirer_name == "HDFC Mutual Fund"
    assert sast[0].shares_acquired == pytest.approx(15182944.0)
    assert sast[0].pct_after == pytest.approx(4.3)

    actions_json = (
        '[{"symbol":"COFORGE","isin":"INE591G01017","exDate":"03-Aug-2026",'
        '"recDate":"03-Aug-2026","subject":"Interim Dividend - Rs 4 Per Share",'
        '"faceVal":"2","caBroadcastDate":null}]'
    )
    actions = parse_corporate_actions(actions_json, default_symbol="COFORGE")
    assert len(actions) == 1
    assert actions[0].ex_date == date(2026, 8, 3)
    assert actions[0].broadcast_ts_utc is None


def test_parse_index_constituents_csv() -> None:
    csv_text = (
        "Company Name,Industry,Symbol,Series,ISIN Code\n"
        "Coforge Ltd.,Information Technology,COFORGE,EQ,INE591G01025\n"
        "The Federal Bank Ltd.,Financial Services,FEDERALBNK,EQ,INE171A01029\n"
    )
    rows = parse_index_constituents_csv(csv_text, index_name="NIFTY MIDCAP 150")
    assert len(rows) == 2
    assert rows[0].symbol == "COFORGE"
    assert rows[1].industry == "Financial Services"
    assert rows[1].index_name == "NIFTY MIDCAP 150"


def test_parsers_fail_closed_on_malformed_json_and_missing_csv_headers() -> None:
    with pytest.raises(ExternalPayloadError):
        parse_integrated_filings("{not json", default_symbol="COFORGE")
    with pytest.raises(ExternalPayloadError):
        parse_pledge_data("[]")
    with pytest.raises(ExternalPayloadError):
        parse_event_calendar("{}")
    with pytest.raises(ExternalPayloadError):
        parse_nextapi_quote_metadata('{"equityResponse":[]}')
    with pytest.raises(ExternalPayloadError):
        parse_index_constituents_csv("Bad,Headers\n1,2\n", index_name="BAD")


def test_parse_pit_buy_pledge_other_and_pledge_with_promoter_holding() -> None:
    pit_raw = (
        '{"data":['
        '{"did":"1","symbol":"ABC","tdpTransactionType":"Buy","buyQuantity":"0","buyValue":"0",'
        '"secAcq":"100","secVal":"50000","date":"01-Nov-2026 10:00"},'
        '{"did":"2","symbol":"ABC","tdpTransactionType":"Pledge","secAcq":"50","secVal":"25000"},'
        '{"did":"3","symbol":"ABC","tdpTransactionType":"Gift","secAcq":"10","secVal":"5000"}'
        "]}"
    )
    rows = parse_pit_insider(pit_raw, default_symbol="ABC")
    assert [r.normalized_side for r in rows] == ["BUY", "PLEDGE", "OTHER"]
    assert rows[0].normalized_qty == pytest.approx(100.0)
    assert rows[0].normalized_value_inr == pytest.approx(50000.0)

    pledge_raw = (
        '{"data":[{"comName":"PromoterCo","shp":"30-Sep-2026",'
        '"broadcastDt":"31-Dec-2026 16:31:09","totIssuedShares":"1000",'
        '"totPromoterHolding":"500","percPromoterHolding":"  50.00",'
        '"percPromoterShares":" 12.50","numSharesPledged":"62","percSharesPledged":"6.25"}]}'
    )
    pledge = parse_pledge_data(pledge_raw)
    assert pledge[0].tot_promoter_holding == 500
    assert pledge[0].perc_promoter_shares_pledged == pytest.approx(12.50)
    assert pledge[0].perc_total_shares_pledged == pytest.approx(6.25)


def test_pledge_preserves_symbol_isin_and_normalizes_company_name() -> None:
    from catalyst_terminal.nse_client.contracts import normalize_company_name

    assert normalize_company_name("Coforge Limited") == "COFORGE"
    assert normalize_company_name("Coforge Ltd.") == "COFORGE"
    assert normalize_company_name("The Federal Bank  Limited") == "FEDERAL BANK"
    assert normalize_company_name("360 ONE WAM Ltd.") == "360 ONE WAM"
    assert (
        normalize_company_name("M&M Financial Services Pvt. Ltd.") == "M AND M FINANCIAL SERVICES"
    )

    raw = (
        '{"data":[{"comName":"The Federal Bank  Limited","symbol":"FEDERALBNK",'
        '"isin":"INE171A01029","shp":"30-Sep-2026","broadcastDt":"31-Dec-2026 16:31:09",'
        '"totIssuedShares":"100","totPromoterHolding":"0","percPromoterHolding":"0",'
        '"percPromoterShares":null,"numSharesPledged":"0","percSharesPledged":"0"}]}'
    )
    rows = parse_pledge_data(raw)
    assert rows[0].symbol == "FEDERALBNK"
    assert rows[0].isin == "INE171A01029"
    assert rows[0].normalized_company_name == "FEDERAL BANK"

    # Single-symbol default_symbol fallback when upstream omits symbol/isin
    raw_no_sym = (
        '{"data":[{"comName":"Coforge Limited","shp":"30-Sep-2026",'
        '"broadcastDt":"31-Dec-2026 16:31:09","totIssuedShares":"100",'
        '"totPromoterHolding":"0","percPromoterHolding":"0",'
        '"percPromoterShares":null,"numSharesPledged":"0","percSharesPledged":"0"}]}'
    )
    single = parse_pledge_data(raw_no_sym, default_symbol="COFORGE")
    assert single[0].symbol == "COFORGE"
    assert single[0].isin is None
    assert single[0].normalized_company_name == "COFORGE"


def test_announcements_has_xbrl_string_bool_and_pit_side_variants() -> None:
    ann_raw = (
        '[{"seq_id":"1","symbol":"ABC","hasXbrl":"false"},'
        '{"seq_id":"2","symbol":"ABC","hasXbrl":"N"},'
        '{"seq_id":"3","symbol":"ABC","hasXbrl":"true"},'
        '{"seq_id":"4","symbol":"ABC","hasXbrl":"Y"},'
        '{"seq_id":"5","symbol":"ABC","hasXbrl":false},'
        '{"seq_id":"6","symbol":"ABC","hasXbrl":1}]'
    )
    anns = parse_corporate_announcements(ann_raw, default_symbol="ABC")
    assert [a.has_xbrl for a in anns] == [False, False, True, True, False, True]

    pit_raw = (
        '{"data":['
        '{"did":"1","symbol":"ABC","tdpTransactionType":"Market Sale",'
        '"secAcq":"10","secVal":"100"},'
        '{"did":"2","symbol":"ABC","tdpTransactionType":"Sale","secAcq":"20","secVal":"200"},'
        '{"did":"3","symbol":"ABC","tdpTransactionType":"Disposal","secAcq":"30","secVal":"300"},'
        '{"did":"4","symbol":"ABC","tdpTransactionType":"Market Purchase",'
        '"secAcq":"40","secVal":"400"},'
        '{"did":"5","symbol":"ABC","tdpTransactionType":"Acquisition",'
        '"secAcq":"50","secVal":"500"},'
        '{"did":"6","symbol":"ABC","tdpTransactionType":"Revocation of Pledge",'
        '"secAcq":"60","secVal":"600"}'
        "]}"
    )
    rows = parse_pit_insider(pit_raw, default_symbol="ABC")
    assert [r.normalized_side for r in rows] == [
        "SELL",
        "SELL",
        "SELL",
        "BUY",
        "BUY",
        "PLEDGE",
    ]


def test_parse_shareholding_revised_legacy_bad_date_and_sast_pct_sold(
    nse_fixtures_dir: Path,
) -> None:
    shp = parse_shareholding_master(
        (nse_fixtures_dir / "shareholding_coforge.json").read_text(encoding="utf-8"),
        default_symbol="COFORGE",
    )
    assert shp[1].revised_data is True
    assert shp[1].xbrl_url is None  # .../xbrl/- must normalize to None

    bad_legacy = '[{"symbol":"COFORGE","seqNumber":"1","broadCastDate":"31/03/2005"}]'
    kept, dropped = parse_legacy_financial_results(bad_legacy, default_symbol="COFORGE")
    assert kept == ()
    assert dropped == 1

    sast = parse_sast_reg29(
        (nse_fixtures_dir / "sast_reg29_coforge.json").read_text(encoding="utf-8"),
        default_symbol="COFORGE",
    )
    assert sast[1].pct_sold == pytest.approx(2.0)

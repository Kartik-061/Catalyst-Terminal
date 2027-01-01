"""RED->GREEN unit tests for catalyst_terminal.nse_client.contracts."""

from __future__ import annotations

from datetime import UTC, date, datetime

import pytest

from catalyst_terminal.nse_client.contracts import (
    IST,
    AvailabilitySource,
    ExternalPayloadError,
    NseValidationError,
    format_utc_iso,
    normalize_nse_symbol,
    parse_nse_date,
    parse_nse_timestamp_to_utc,
    resolve_filing_availability_utc,
    validate_nsearchives_url,
)


def test_normalize_nse_symbol_valid_and_suffixes() -> None:
    assert normalize_nse_symbol(" coforge ") == "COFORGE"
    assert normalize_nse_symbol("coforge.ns") == "COFORGE"
    assert normalize_nse_symbol("COFORGE-EQ") == "COFORGE"
    assert normalize_nse_symbol("gvt&d") == "GVT&D"
    assert normalize_nse_symbol("NAM-INDIA") == "NAM-INDIA"


@pytest.mark.parametrize(
    "bad_symbol",
    [
        "",
        "   ",
        "COFORGE.NS.NS",
        "COFORGE-EQ-EQ",
        "COFORGE&x=1",
        "../COFORGE",
        "TOO LONG SYMBOL",
        "A" * 21,
    ],
)
def test_normalize_nse_symbol_rejects_invalid(bad_symbol: str) -> None:
    with pytest.raises(NseValidationError):
        normalize_nse_symbol(bad_symbol)


def test_validate_nsearchives_url_accepts_xml_and_pdf() -> None:
    xml_url = (
        "https://nsearchives.nseindia.in/corporate/xbrl/"
        "INTEGRATED_FILING_INDAS_1751793_03112026040619_WEB.xml"
    )
    pdf_url = "https://nsearchives.nseindia.com/corporate/COFORGE_report.pdf"
    csv_url = "https://nsearchives.nseindia.com/content/indices/ind_niftymidcap150list.csv"
    assert validate_nsearchives_url(xml_url) == xml_url
    assert validate_nsearchives_url(pdf_url) == pdf_url
    assert validate_nsearchives_url(csv_url) == csv_url


@pytest.mark.parametrize(
    "bad_url",
    [
        "",
        "   ",
        "http://nsearchives.nseindia.in/corporate/a.xml",
        "https://evil.example.com/corporate/a.xml",
        "https://nsearchives.nseindia.in/corporate/null",
        "https://nsearchives.nseindia.in/corporate/NULL",
        "https://user:pass@nsearchives.nseindia.in/corporate/a.xml",
        "https://nsearchives.nseindia.in/corporate/../secret.xml",
        "https://nsearchives.nseindia.in/corporate/a.xml#frag",
        "https://nsearchives.nseindia.in/corporate/a.xml\nX-Injected: 1",
        "https://nsearchives.nseindia.in/corporate/xbrl/-",
        "https://nsearchives.nseindia.in/corporate/%2e%2e/secret.xml",
        "https://nsearchives.nseindia.in/corporate/a\x01.xml",
    ],
)
def test_validate_nsearchives_url_rejects_unsafe_or_null(bad_url: str) -> None:
    with pytest.raises(NseValidationError):
        validate_nsearchives_url(bad_url)


def test_format_utc_iso_rejects_naive_datetime() -> None:
    with pytest.raises(NseValidationError, match="timezone"):
        format_utc_iso(datetime(2026, 12, 31, 10, 0, 0))


@pytest.mark.parametrize(
    ("raw", "expected_utc"),
    [
        ("23-Oct-2026 21:31:28", datetime(2026, 10, 23, 16, 1, 28, tzinfo=UTC)),
        ("03-NOV-2026 16:05:30", datetime(2026, 11, 3, 10, 35, 30, tzinfo=UTC)),
        ("03-NOV-2026 16:05", datetime(2026, 11, 3, 10, 35, 0, tzinfo=UTC)),
        ("30-Sept-2026 09:15:00", datetime(2026, 9, 30, 3, 45, 0, tzinfo=UTC)),
        ("2026-12-30 11:42:40", datetime(2026, 12, 30, 6, 12, 40, tzinfo=UTC)),
        ("30-SEP-2026", datetime(2026, 9, 29, 18, 30, 0, tzinfo=UTC)),
        ("22-Jan-2027", datetime(2027, 1, 21, 18, 30, 0, tzinfo=UTC)),
        ("2026-10-23", datetime(2026, 10, 22, 18, 30, 0, tzinfo=UTC)),
        ("27-05-2019", datetime(2019, 5, 26, 18, 30, 0, tzinfo=UTC)),
    ],
)
def test_parse_nse_timestamp_to_utc_mixed_case_ist(raw: str, expected_utc: datetime) -> None:
    parsed = parse_nse_timestamp_to_utc(raw)
    assert parsed == expected_utc
    assert parsed is not None
    assert parsed.tzinfo == UTC


def test_parse_nse_timestamp_date_only_eod_and_all_months() -> None:
    eod = parse_nse_timestamp_to_utc("30-SEP-2026", date_only_eod=True)
    assert eod == datetime(2026, 9, 30, 23, 59, 59, tzinfo=IST).astimezone(UTC)
    assert format_utc_iso(eod) == "2026-09-30T18:29:59Z"

    for month_idx, token in enumerate(
        ("JAN", "feb", "Mar", "APR", "may", "Jun", "JUL", "aug", "Sept", "OCT", "nov", "Dec"),
        start=1,
    ):
        assert parse_nse_date(f"05-{token}-2026") == date(2026, month_idx, 5)


@pytest.mark.parametrize("empty_val", [None, "", "   ", "-", "NA", "null", "NULL"])
def test_parse_nse_timestamp_and_date_return_none_for_sentinels(empty_val: str | None) -> None:
    assert parse_nse_timestamp_to_utc(empty_val) is None
    assert parse_nse_date(empty_val) is None


@pytest.mark.parametrize("garbage", ["32-Jan-2026", "not-a-date", "23-FOO-2026 10:00:00"])
def test_parse_nse_timestamp_raises_on_garbage(garbage: str) -> None:
    with pytest.raises(ExternalPayloadError):
        parse_nse_timestamp_to_utc(garbage)
    with pytest.raises(ExternalPayloadError):
        parse_nse_date(garbage)


def test_resolve_filing_availability_utc_precedence() -> None:
    ts, src = resolve_filing_availability_utc(
        "23-Oct-2026 21:31:28",
        "03-NOV-2026 16:05:30",
        "03-Nov-2026 16:06:20",
    )
    assert src == AvailabilitySource.BROADCAST
    assert format_utc_iso(ts) == "2026-10-23T16:01:28Z"

    ts_rev, src_rev = resolve_filing_availability_utc(
        None,
        "03-NOV-2026 16:05:30",
        "03-Nov-2026 16:06:20",
    )
    assert src_rev == AvailabilitySource.REVISED
    assert format_utc_iso(ts_rev) == "2026-11-03T10:35:30Z"

    ts_cr, src_cr = resolve_filing_availability_utc(None, "-", "03-Nov-2026 16:06:20")
    assert src_cr == AvailabilitySource.CREATION
    assert format_utc_iso(ts_cr) == "2026-11-03T10:36:20Z"

    ts_miss, src_miss = resolve_filing_availability_utc(None, "", "null")
    assert src_miss == AvailabilitySource.MISSING
    assert ts_miss is None

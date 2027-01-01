"""RED->GREEN unit tests for defusedxml XBRL parsing (Ind-AS & Banking)."""

from __future__ import annotations

from datetime import date
from pathlib import Path

import pytest

from catalyst_terminal.nse_client.contracts import (
    MAX_XBRL_BYTES,
    ConsolidationScope,
    ExternalPayloadError,
    FilingTaxonomy,
)
from catalyst_terminal.nse_client.xbrl import detect_taxonomy, parse_xbrl_filing


def test_parse_coforge_indas_xbrl_exact_inr_eps_and_distinct_contexts(
    nse_fixtures_dir: Path,
) -> None:
    raw = (nse_fixtures_dir / "coforge_q2fy27.xml").read_bytes()
    parsed = parse_xbrl_filing(
        raw,
        source_url=(
            "https://nsearchives.nseindia.in/corporate/xbrl/"
            "INTEGRATED_FILING_INDAS_1751793_03112026040619_WEB.xml"
        ),
    )
    assert parsed.taxonomy == FilingTaxonomy.INDAS
    assert parsed.symbol == "COFORGE"
    assert parsed.isin == "INE591G01025"
    assert parsed.consolidation_scope == ConsolidationScope.CONSOLIDATED
    assert parsed.board_meeting_approval_date == date(2026, 10, 23)
    assert parsed.level_of_rounding == "Millions"
    assert parsed.audited is False
    assert parsed.reporting_quarter == "Second quarter"

    # Non-dimensional 3M vs 6M duration contexts preserved distinctly
    rev_facts = [f for f in parsed.facts if f.tag == "RevenueFromOperations"]
    assert len(rev_facts) == 2
    by_days = {f.duration_days: f for f in rev_facts}
    assert by_days[92].numeric_value == pytest.approx(61_708_000_000.0)
    assert by_days[183].numeric_value == pytest.approx(116_985_000_000.0)

    # H1 CFO preserved; borrowings raw INR preserved; DebtEquityRatio excluded
    cfo = [f for f in parsed.facts if f.tag == "CashFlowsFromUsedInOperatingActivities"]
    assert len(cfo) == 1
    assert cfo[0].duration_days == 183
    assert cfo[0].numeric_value == pytest.approx(10_811_000_000.0)

    borr_curr = [f for f in parsed.facts if f.tag == "BorrowingsCurrent"]
    borr_non = [f for f in parsed.facts if f.tag == "BorrowingsNoncurrent"]
    assert borr_curr[0].numeric_value == pytest.approx(14_036_000_000.0)
    assert borr_non[0].numeric_value == pytest.approx(42_421_000_000.0)
    assert not any(f.tag == "DebtEquityRatio" for f in parsed.facts)

    # EPS with INRPerShare unit MUST NOT be dropped by monetary INR checks
    eps_facts = [
        f
        for f in parsed.facts
        if f.tag == "BasicEarningsLossPerShareFromContinuingAndDiscontinuedOperations"
    ]
    assert len(eps_facts) == 2
    eps_by_days = {f.duration_days: f for f in eps_facts}
    assert eps_by_days[92].numeric_value == pytest.approx(13.27)
    assert eps_by_days[92].unit == "iso4217:INR/xbrli:shares"
    assert eps_by_days[183].numeric_value == pytest.approx(25.63)

    # Segment dimensional facts must NOT pollute top-level Revenue/Profit
    assert all(f.period_start in {None, date(2026, 7, 1), date(2026, 4, 1)} for f in rev_facts)


def test_parse_federalbnk_banking_xbrl_preserves_ratios_and_eps(
    nse_fixtures_dir: Path,
) -> None:
    raw = (nse_fixtures_dir / "federalbnk_latest.xml").read_bytes()
    parsed = parse_xbrl_filing(
        raw,
        source_url=(
            "https://nsearchives.nseindia.in/corporate/xbrl/"
            "INTEGRATED_FILING_BANKING_1740407_16102026072427_WEB.xml"
        ),
    )
    assert parsed.taxonomy == FilingTaxonomy.BANKING
    assert parsed.symbol == "FEDERALBNK"
    assert parsed.isin == "INE171A01029"
    assert parsed.consolidation_scope == ConsolidationScope.CONSOLIDATED
    assert parsed.level_of_rounding == "Lakhs"

    ie = {f.duration_days: f for f in parsed.facts if f.tag == "InterestEarned"}
    assert ie[92].numeric_value == pytest.approx(83_828_400_000.0)
    assert ie[183].numeric_value == pytest.approx(162_444_200_000.0)

    gnpa = [f for f in parsed.facts if f.tag == "PercentageOfGrossNpa"]
    assert len(gnpa) == 2
    assert gnpa[0].numeric_value == pytest.approx(0.0132)
    assert gnpa[0].unit == "xbrli:pure"

    eps = {
        f.duration_days: f
        for f in parsed.facts
        if f.tag == "BasicEarningsPerShareAfterExtraordinaryItems"
    }
    assert eps[92].numeric_value == pytest.approx(6.07)
    assert eps[183].numeric_value == pytest.approx(11.16)


def test_detect_taxonomy_url_and_tag_fallback() -> None:
    assert detect_taxonomy("https://nsearchives.nseindia.in/x/GOVERNANCE_1.xml", set()) == (
        FilingTaxonomy.GOVERNANCE
    )
    assert detect_taxonomy("https://nsearchives.nseindia.in/x/NBFC_1.xml", set()) == (
        FilingTaxonomy.NBFC
    )
    assert detect_taxonomy("https://nsearchives.nseindia.in/x/INSURANCE_1.xml", set()) == (
        FilingTaxonomy.INSURANCE
    )
    assert detect_taxonomy("https://nsearchives.nseindia.in/x/unknown.xml", {"InterestEarned"}) == (
        FilingTaxonomy.BANKING
    )
    assert detect_taxonomy(
        "https://nsearchives.nseindia.in/x/unknown.xml", {"RevenueFromOperations"}
    ) == FilingTaxonomy.INDAS
    assert detect_taxonomy("https://nsearchives.nseindia.in/x/unknown.xml", set()) == (
        FilingTaxonomy.OTHER
    )


def test_xbrl_parser_rejects_oversized_malformed_and_xxe() -> None:
    with pytest.raises(ExternalPayloadError, match="exceeds"):
        parse_xbrl_filing(b"<x/>" + b" " * MAX_XBRL_BYTES)
    with pytest.raises(ExternalPayloadError):
        parse_xbrl_filing(b"<not-closed>")
    xxe = (
        b'<?xml version="1.0"?>'
        b'<!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>'
        b"<xbrl>&xxe;</xbrl>"
    )
    with pytest.raises(ExternalPayloadError):
        parse_xbrl_filing(xxe)


def test_xbrl_parser_handles_alternate_unit_ids_and_rejects_wrong_unit_measure() -> None:
    xml = b"""<?xml version="1.0" encoding="UTF-8"?>
    <xbrli:xbrl xmlns:xbrli="http://www.xbrl.org/2003/instance"
                xmlns:iso4217="http://www.xbrl.org/2003/iso4217"
                xmlns:in-bse-fin="http://www.bseindia.com/xbrl/fin/2020-03-31/in-bse-fin">
      <xbrli:context id="c1">
        <xbrli:entity><xbrli:identifier scheme="x">TEST</xbrli:identifier></xbrli:entity>
        <xbrli:period>
          <xbrli:startDate>2026-07-01</xbrli:startDate>
          <xbrli:endDate>2026-09-30</xbrli:endDate>
        </xbrli:period>
      </xbrli:context>
      <xbrli:unit id="u_inr"><xbrli:measure>iso4217:INR</xbrli:measure></xbrli:unit>
      <xbrli:unit id="u_usd"><xbrli:measure>iso4217:USD</xbrli:measure></xbrli:unit>
      <in-bse-fin:Symbol contextRef="c1">TESTCO</in-bse-fin:Symbol>
      <in-bse-fin:NatureOfReportStandaloneConsolidated contextRef="c1">
        Standalone
      </in-bse-fin:NatureOfReportStandaloneConsolidated>
      <in-bse-fin:RevenueFromOperations contextRef="c1" unitRef="u_inr">
        1000
      </in-bse-fin:RevenueFromOperations>
      <in-bse-fin:ProfitBeforeTax contextRef="c1" unitRef="u_usd">500</in-bse-fin:ProfitBeforeTax>
    </xbrli:xbrl>"""
    parsed = parse_xbrl_filing(xml)
    assert parsed.consolidation_scope == ConsolidationScope.STANDALONE
    tags = [f.tag for f in parsed.facts]
    assert "RevenueFromOperations" in tags
    assert "ProfitBeforeTax" not in tags  # USD rejected for INR-expected monetary fact


def test_xbrl_period_start_end_uses_explicit_reporting_period_tags() -> None:
    xml = b"""<?xml version="1.0" encoding="UTF-8"?>
    <xbrli:xbrl xmlns:xbrli="http://www.xbrl.org/2003/instance"
                xmlns:in-bse-fin="http://www.bseindia.com/xbrl/fin/2020-03-31/in-bse-fin">
      <xbrli:context id="older_ctx">
        <xbrli:entity><xbrli:identifier scheme="x">TEST</xbrli:identifier></xbrli:entity>
        <xbrli:period>
          <xbrli:startDate>2025-07-01</xbrli:startDate>
          <xbrli:endDate>2025-09-30</xbrli:endDate>
        </xbrli:period>
      </xbrli:context>
      <xbrli:context id="curr_q_ctx">
        <xbrli:entity><xbrli:identifier scheme="x">TEST</xbrli:identifier></xbrli:entity>
        <xbrli:period>
          <xbrli:startDate>2026-07-01</xbrli:startDate>
          <xbrli:endDate>2026-09-30</xbrli:endDate>
        </xbrli:period>
      </xbrli:context>
      <in-bse-fin:Symbol contextRef="older_ctx">TESTCO</in-bse-fin:Symbol>
      <in-bse-fin:DateOfStartOfReportingPeriod contextRef="curr_q_ctx">
        2026-07-01
      </in-bse-fin:DateOfStartOfReportingPeriod>
      <in-bse-fin:DateOfEndOfReportingPeriod contextRef="curr_q_ctx">
        2026-09-30
      </in-bse-fin:DateOfEndOfReportingPeriod>
    </xbrli:xbrl>"""
    parsed = parse_xbrl_filing(xml)
    assert parsed.period_start == date(2026, 7, 1)
    assert parsed.period_end == date(2026, 9, 30)


def test_xbrl_period_start_end_falls_back_to_latest_longest_span_without_meta_tags() -> None:
    xml = b"""<?xml version="1.0" encoding="UTF-8"?>
    <xbrli:xbrl xmlns:xbrli="http://www.xbrl.org/2003/instance"
                xmlns:iso4217="http://www.xbrl.org/2003/iso4217"
                xmlns:in-bse-fin="http://www.bseindia.com/xbrl/fin/2020-03-31/in-bse-fin">
      <xbrli:context id="prior_y">
        <xbrli:entity><xbrli:identifier scheme="x">TEST</xbrli:identifier></xbrli:entity>
        <xbrli:period>
          <xbrli:startDate>2025-07-01</xbrli:startDate>
          <xbrli:endDate>2025-09-30</xbrli:endDate>
        </xbrli:period>
      </xbrli:context>
      <xbrli:context id="q2_3m">
        <xbrli:entity><xbrli:identifier scheme="x">TEST</xbrli:identifier></xbrli:entity>
        <xbrli:period>
          <xbrli:startDate>2026-07-01</xbrli:startDate>
          <xbrli:endDate>2026-09-30</xbrli:endDate>
        </xbrli:period>
      </xbrli:context>
      <xbrli:context id="h1_6m">
        <xbrli:entity><xbrli:identifier scheme="x">TEST</xbrli:identifier></xbrli:entity>
        <xbrli:period>
          <xbrli:startDate>2026-04-01</xbrli:startDate>
          <xbrli:endDate>2026-09-30</xbrli:endDate>
        </xbrli:period>
      </xbrli:context>
      <xbrli:unit id="INR"><xbrli:measure>iso4217:INR</xbrli:measure></xbrli:unit>
      <in-bse-fin:RevenueFromOperations contextRef="prior_y" unitRef="INR">
        10
      </in-bse-fin:RevenueFromOperations>
      <in-bse-fin:RevenueFromOperations contextRef="q2_3m" unitRef="INR">
        20
      </in-bse-fin:RevenueFromOperations>
      <in-bse-fin:RevenueFromOperations contextRef="h1_6m" unitRef="INR">
        35
      </in-bse-fin:RevenueFromOperations>
    </xbrli:xbrl>"""
    parsed = parse_xbrl_filing(xml)
    assert parsed.period_start == date(2026, 4, 1)
    assert parsed.period_end == date(2026, 9, 30)


def test_xbrl_parser_resolves_custom_unit_prefixes_and_drops_reversed_contexts() -> None:
    xml = b"""<?xml version="1.0" encoding="UTF-8"?>
    <xbrli:xbrl xmlns:xbrli="http://www.xbrl.org/2003/instance"
                xmlns:c="http://www.xbrl.org/2003/iso4217"
                xmlns:in-bse-fin="http://www.bseindia.com/xbrl/fin/2020-03-31/in-bse-fin">
      <xbrli:context id="good">
        <xbrli:entity><xbrli:identifier scheme="x">TEST</xbrli:identifier></xbrli:entity>
        <xbrli:period>
          <xbrli:startDate>2026-07-01</xbrli:startDate>
          <xbrli:endDate>2026-09-30</xbrli:endDate>
        </xbrli:period>
      </xbrli:context>
      <xbrli:context id="reversed">
        <xbrli:entity><xbrli:identifier scheme="x">TEST</xbrli:identifier></xbrli:entity>
        <xbrli:period>
          <xbrli:startDate>2026-09-30</xbrli:startDate>
          <xbrli:endDate>2026-04-01</xbrli:endDate>
        </xbrli:period>
      </xbrli:context>
      <xbrli:unit id="u_inr"><xbrli:measure>c:INR</xbrli:measure></xbrli:unit>
      <in-bse-fin:RevenueFromOperations contextRef="good" unitRef="u_inr">
        1234
      </in-bse-fin:RevenueFromOperations>
      <in-bse-fin:ProfitBeforeTax contextRef="reversed" unitRef="u_inr">
        999
      </in-bse-fin:ProfitBeforeTax>
    </xbrli:xbrl>"""
    parsed = parse_xbrl_filing(xml)
    tags = [f.tag for f in parsed.facts]
    assert tags == ["RevenueFromOperations"]
    assert parsed.facts[0].unit == "iso4217:INR"

"""defusedxml-based safe NSE Integrated Filing XBRL extractor (Ind-AS & Banking)."""

from __future__ import annotations

import hashlib
import io
import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date
from typing import Protocol

from defusedxml import ElementTree as DefusedET
from defusedxml.common import DefusedXmlException

from catalyst_terminal.nse_client.contracts import (
    MAX_XBRL_BYTES,
    ConsolidationScope,
    ExternalPayloadError,
    FilingTaxonomy,
    ParsedXbrlFiling,
    XbrlFactRecord,
    parse_nse_date,
)


class _XmlElement(Protocol):
    @property
    def tag(self) -> str: ...

    @property
    def attrib(self) -> Mapping[str, str]: ...

    @property
    def text(self) -> str | None: ...

    def iter(self) -> Iterable[_XmlElement]: ...

_UNIT_INR = "iso4217:INR"
_UNIT_PER_SHARE = "iso4217:INR/xbrli:shares"
_UNIT_PURE = "xbrli:pure"
_CANONICAL_NS_PREFIXES: dict[str, str] = {
    "http://www.xbrl.org/2003/iso4217": "iso4217",
    "http://www.xbrl.org/2003/instance": "xbrli",
}

# Untrusted self-reported ratio tags (e.g. COFORGE DebtEquityRatio=0) are intentionally excluded.
CURATED_TAG_UNITS: dict[str, str] = {
    # Ind-AS monetary line items (raw INR)
    "RevenueFromOperations": _UNIT_INR,
    "OtherIncome": _UNIT_INR,
    "Income": _UNIT_INR,
    "ProfitBeforeTax": _UNIT_INR,
    "ProfitLossForPeriod": _UNIT_INR,
    "FinanceCosts": _UNIT_INR,
    "DepreciationDepletionAndAmortisationExpense": _UNIT_INR,
    "CashFlowsFromUsedInOperatingActivities": _UNIT_INR,
    "AdjustmentsForDecreaseIncreaseInTradeReceivablesCurrent": _UNIT_INR,
    "AdjustmentsForIncreaseDecreaseInTradePayablesCurrent": _UNIT_INR,
    "TradeReceivablesCurrent": _UNIT_INR,
    "TradeReceivablesNoncurrent": _UNIT_INR,
    "TradePayablesCurrent": _UNIT_INR,
    "OtherCurrentFinancialLiabilities": _UNIT_INR,
    "BorrowingsCurrent": _UNIT_INR,
    "BorrowingsNoncurrent": _UNIT_INR,
    "Assets": _UNIT_INR,
    "CurrentAssets": _UNIT_INR,
    "NoncurrentAssets": _UNIT_INR,
    "CurrentLiabilities": _UNIT_INR,
    "Equity": _UNIT_INR,
    "EquityAttributableToOwnersOfParent": _UNIT_INR,
    "CashAndCashEquivalents": _UNIT_INR,
    # Ind-AS per-share items
    "BasicEarningsLossPerShareFromContinuingAndDiscontinuedOperations": _UNIT_PER_SHARE,
    "DilutedEarningsLossPerShareFromContinuingAndDiscontinuedOperations": _UNIT_PER_SHARE,
    # Banking monetary line items (raw INR)
    "InterestEarned": _UNIT_INR,
    "InterestExpended": _UNIT_INR,
    "OperatingProfitBeforeProvisionAndContingencies": _UNIT_INR,
    "ProfitLossFromOrdinaryActivitiesBeforeTax": _UNIT_INR,
    "ProfitLossForThePeriod": _UNIT_INR,
    "ProfitLossAfterTaxesMinorityInterestAndShareOfProfitLossOfAssociates": _UNIT_INR,
    "Borrowings": _UNIT_INR,
    # Banking per-share and pure-ratio items
    "BasicEarningsPerShareAfterExtraordinaryItems": _UNIT_PER_SHARE,
    "DilutedEarningsPerShareAfterExtraordinaryItems": _UNIT_PER_SHARE,
    "PercentageOfGrossNpa": _UNIT_PURE,
    "PercentageOfNpa": _UNIT_PURE,
    "ReturnOnAssets": _UNIT_PURE,
}


@dataclass(frozen=True, slots=True)
class _ContextSpan:
    start_date: date | None
    end_date: date | None
    instant: date | None
    has_dimensions: bool

    @property
    def duration_days(self) -> int | None:
        if self.start_date is not None and self.end_date is not None:
            return (self.end_date - self.start_date).days + 1
        return None


def _local_tag(tag: str) -> str:
    if "}" in tag:
        return tag.split("}", 1)[1]
    return tag


def detect_taxonomy(source_url: str | None, local_tags: set[str]) -> FilingTaxonomy:
    """Detect NSE XBRL taxonomy deterministically via source URL then distinctive tags."""
    upper_url = (source_url or "").upper()
    if "GOVERNANCE" in upper_url:
        return FilingTaxonomy.GOVERNANCE
    if "BANKING" in upper_url:
        return FilingTaxonomy.BANKING
    if "NBFC" in upper_url:
        return FilingTaxonomy.NBFC
    if "INSURANCE" in upper_url:
        return FilingTaxonomy.INSURANCE
    if "INDAS" in upper_url:
        return FilingTaxonomy.INDAS
    if "InterestEarned" in local_tags or "PercentageOfGrossNpa" in local_tags:
        return FilingTaxonomy.BANKING
    if "RevenueFromOperations" in local_tags:
        return FilingTaxonomy.INDAS
    return FilingTaxonomy.OTHER


def _canonicalize_measure(raw_measure: str, ns_map: Mapping[str, str]) -> str:
    if ":" not in raw_measure:
        return raw_measure
    prefix, local = raw_measure.split(":", 1)
    uri = ns_map.get(prefix)
    canon_prefix = _CANONICAL_NS_PREFIXES.get(uri or "", prefix)
    return f"{canon_prefix}:{local}"


def _parse_units(root: _XmlElement, ns_map: Mapping[str, str]) -> dict[str, str]:
    units: dict[str, str] = {}
    for elem in root.iter():
        if _local_tag(elem.tag) != "unit":
            continue
        unit_id = elem.attrib.get("id")
        if not unit_id:
            continue
        measures = [
            _canonicalize_measure(child.text.strip(), ns_map)
            for child in elem.iter()
            if _local_tag(child.tag) == "measure" and child.text and child.text.strip()
        ]
        if measures:
            units[unit_id] = "/".join(measures)
    return units


def _parse_contexts(root: _XmlElement) -> dict[str, _ContextSpan]:
    contexts: dict[str, _ContextSpan] = {}
    for elem in root.iter():
        if _local_tag(elem.tag) != "context":
            continue
        ctx_id = elem.attrib.get("id")
        if not ctx_id:
            continue
        start_d: date | None = None
        end_d: date | None = None
        inst_d: date | None = None
        has_dim = False
        for child in elem.iter():
            lt = _local_tag(child.tag)
            if lt in {"explicitMember", "typedMember"}:
                has_dim = True
            elif lt == "startDate" and child.text:
                start_d = parse_nse_date(child.text)
            elif lt == "endDate" and child.text:
                end_d = parse_nse_date(child.text)
            elif lt == "instant" and child.text:
                inst_d = parse_nse_date(child.text)
        if start_d is not None and end_d is not None and start_d > end_d:
            continue
        contexts[ctx_id] = _ContextSpan(
            start_date=start_d,
            end_date=end_d,
            instant=inst_d,
            has_dimensions=has_dim,
        )
    return contexts


def _parse_scope_text(raw: str | None) -> ConsolidationScope:
    if raw is None:
        return ConsolidationScope.UNKNOWN
    lowered = raw.strip().lower()
    if lowered == "consolidated":
        return ConsolidationScope.CONSOLIDATED
    if lowered in {"standalone", "non-consolidated", "non consolidated"}:
        return ConsolidationScope.STANDALONE
    return ConsolidationScope.UNKNOWN


def _parse_audited_text(raw: str | None) -> bool | None:
    if raw is None:
        return None
    lowered = raw.strip().lower()
    if lowered == "audited":
        return True
    if lowered in {"un-audited", "unaudited"}:
        return False
    return None


def _parse_finite_float(raw: str) -> float | None:
    cleaned = raw.replace(",", "").strip()
    try:
        num = float(cleaned)
    except ValueError:
        return None
    return num if math.isfinite(num) else None


def parse_xbrl_filing(
    xml_bytes: bytes,
    *,
    source_url: str | None = None,
    max_bytes: int = MAX_XBRL_BYTES,
) -> ParsedXbrlFiling:
    """Safely parse NSE XBRL XML via defusedxml keeping distinct non-dimensional contexts."""
    if len(xml_bytes) > max_bytes:
        raise ExternalPayloadError(f"XBRL payload size {len(xml_bytes)} exceeds {max_bytes} bytes")
    ns_map: dict[str, str] = {}
    root: _XmlElement | None = None
    try:
        for event, payload in DefusedET.iterparse(
            io.BytesIO(xml_bytes),
            events=("start-ns", "end"),
        ):
            if event == "start-ns":
                prefix, uri = payload
                ns_map[str(prefix)] = str(uri)
            else:
                root = payload
    except (DefusedXmlException, SyntaxError, ValueError, DefusedET.ParseError) as exc:
        raise ExternalPayloadError(f"Unsafe or malformed XBRL XML: {exc}") from exc
    if root is None:
        raise ExternalPayloadError("Empty XBRL XML document")

    units = _parse_units(root, ns_map)
    contexts = _parse_contexts(root)

    local_tags: set[str] = set()
    meta_text: dict[str, str] = {}
    report_starts_by_ctx: dict[str, date] = {}
    report_ends_by_ctx: dict[str, date] = {}
    fact_spans: list[tuple[date, date]] = []
    facts: list[XbrlFactRecord] = []
    seen_keys: set[tuple[str, date | None, date | None, date | None]] = set()

    for elem in root.iter():
        ctx_id = elem.attrib.get("contextRef")
        if not ctx_id:
            continue
        ctx = contexts.get(ctx_id)
        if ctx is None or ctx.has_dimensions:
            continue
        text = (elem.text or "").strip()
        if not text:
            continue
        tag = _local_tag(elem.tag)
        local_tags.add(tag)

        if tag == "DateOfStartOfReportingPeriod":
            parsed_d = parse_nse_date(text)
            if parsed_d is not None:
                report_starts_by_ctx[ctx_id] = parsed_d
            continue
        if tag == "DateOfEndOfReportingPeriod":
            parsed_d = parse_nse_date(text)
            if parsed_d is not None:
                report_ends_by_ctx[ctx_id] = parsed_d
            continue

        if tag in {
            "Symbol",
            "ISIN",
            "ScripCode",
            "NatureOfReportStandaloneConsolidated",
            "DateOfBoardMeetingWhenFinancialResultsWereApproved",
            "ReportingQuarter",
            "LevelOfRounding",
            "WhetherResultsAreAuditedOrUnaudited",
        }:
            meta_text.setdefault(tag, text)
            continue

        expected_unit = CURATED_TAG_UNITS.get(tag)
        if expected_unit is None:
            continue
        unit_ref = elem.attrib.get("unitRef")
        if unit_ref is None:
            continue
        resolved_unit = units.get(unit_ref, unit_ref)
        if resolved_unit != expected_unit:
            continue
        num = _parse_finite_float(text)
        if num is None:
            continue

        dedup_key = (tag, ctx.start_date, ctx.end_date, ctx.instant)
        if dedup_key in seen_keys:
            continue
        seen_keys.add(dedup_key)
        if ctx.start_date is not None and ctx.end_date is not None:
            fact_spans.append((ctx.start_date, ctx.end_date))
        facts.append(
            XbrlFactRecord(
                tag=tag,
                period_start=ctx.start_date,
                period_end=ctx.end_date,
                instant=ctx.instant,
                duration_days=ctx.duration_days,
                unit=resolved_unit,
                decimals=elem.attrib.get("decimals"),
                numeric_value=num,
                text_value=None,
            )
        )

    explicit_spans = [
        (report_starts_by_ctx[cid], report_ends_by_ctx[cid])
        for cid in report_starts_by_ctx.keys() & report_ends_by_ctx.keys()
    ]
    candidate_spans = explicit_spans or fact_spans
    if not candidate_spans:
        candidate_spans = [
            (ctx.start_date, ctx.end_date)
            for ctx in contexts.values()
            if not ctx.has_dimensions and ctx.start_date is not None and ctx.end_date is not None
        ]
    if candidate_spans:
        primary_start, primary_end = max(
            candidate_spans,
            key=lambda pair: (pair[1], (pair[1] - pair[0]).days),
        )
    else:
        primary_start, primary_end = None, None

    taxonomy = detect_taxonomy(source_url, local_tags)
    return ParsedXbrlFiling(
        taxonomy=taxonomy,
        symbol=meta_text.get("Symbol"),
        isin=meta_text.get("ISIN"),
        scrip_code=meta_text.get("ScripCode"),
        consolidation_scope=_parse_scope_text(meta_text.get("NatureOfReportStandaloneConsolidated")),
        period_start=primary_start,
        period_end=primary_end,
        board_meeting_approval_date=parse_nse_date(
            meta_text.get("DateOfBoardMeetingWhenFinancialResultsWereApproved")
        ),
        reporting_quarter=meta_text.get("ReportingQuarter"),
        level_of_rounding=meta_text.get("LevelOfRounding"),
        audited=_parse_audited_text(meta_text.get("WhetherResultsAreAuditedOrUnaudited")),
        facts=tuple(facts),
        raw_sha256=hashlib.sha256(xml_bytes).hexdigest(),
    )

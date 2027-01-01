"""Strict unit-validated parsers for NSE JSON endpoints and nsearchives index CSVs."""

from __future__ import annotations

import csv
import io
import json
import math
from collections.abc import Mapping
from typing import Literal

from catalyst_terminal.nse_client.contracts import (
    AnnouncementRecord,
    BoardMeetingRecord,
    ConsolidationScope,
    CorporateActionRecord,
    EventCalendarRecord,
    ExternalPayloadError,
    FilingMetadata,
    FilingRevisionType,
    FinancialStatusRecord,
    IndexConstituentRecord,
    NseValidationError,
    PitInsiderRecord,
    PledgeRecord,
    QuoteMetadataRecord,
    SastRecord,
    ShareholdingRecord,
    normalize_company_name,
    normalize_nse_symbol,
    parse_nse_date,
    parse_nse_timestamp_to_utc,
    resolve_filing_availability_utc,
    validate_nsearchives_url,
)

_REQUIRED_INDEX_CSV_COLUMNS: frozenset[str] = frozenset(
    {"Company Name", "Industry", "Symbol", "Series", "ISIN Code"}
)
_NULL_TEXTS: frozenset[str] = frozenset({"", "-", "na", "n/a", "null", "none"})


def _load_json(raw_text: str, context: str) -> object:
    try:
        return json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise ExternalPayloadError(f"Malformed JSON in {context}: {exc}") from exc


def _as_str(val: object) -> str | None:
    if val is None or isinstance(val, bool):
        return None
    cleaned = str(val).strip()
    if cleaned.lower() in _NULL_TEXTS:
        return None
    return cleaned


def _parse_float(val: object) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        num = float(val)
        return num if math.isfinite(num) else None
    cleaned = str(val).replace(",", "").strip()
    if cleaned.lower() in _NULL_TEXTS:
        return None
    try:
        num = float(cleaned)
    except ValueError:
        return None
    return num if math.isfinite(num) else None


def _parse_int(val: object) -> int | None:
    num = _parse_float(val)
    if num is None:
        return None
    return round(num)


def _parse_bool_flag(val: object) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, int):
        return val == 1
    if val is None:
        return False
    return str(val).strip().lower() in {"true", "1", "yes", "y"}


def _parse_audited(val: object) -> bool | None:
    text = _as_str(val)
    if text is None:
        return None
    lowered = text.lower()
    if lowered == "audited":
        return True
    if lowered in {"un-audited", "unaudited"}:
        return False
    return None


def _parse_scope(val: object) -> ConsolidationScope:
    text = _as_str(val)
    if text is None:
        return ConsolidationScope.UNKNOWN
    lowered = text.lower()
    if lowered == "consolidated":
        return ConsolidationScope.CONSOLIDATED
    if lowered in {"standalone", "non-consolidated", "non consolidated"}:
        return ConsolidationScope.STANDALONE
    return ConsolidationScope.UNKNOWN


def _parse_revision_type(val: object) -> FilingRevisionType:
    text = _as_str(val)
    if text is None:
        return FilingRevisionType.UNKNOWN
    lowered = text.lower()
    if lowered == "original":
        return FilingRevisionType.ORIGINAL
    if lowered == "revision":
        return FilingRevisionType.REVISION
    if lowered == "new":
        return FilingRevisionType.NEW
    return FilingRevisionType.UNKNOWN


def _parse_filing_category(val: object) -> Literal["financials", "governance", "other"]:
    text = _as_str(val)
    if text is None:
        return "other"
    lowered = text.lower()
    if "financial" in lowered:
        return "financials"
    if "governance" in lowered:
        return "governance"
    return "other"


def _safe_archive_url(val: object) -> str | None:
    text = _as_str(val)
    if text is None:
        return None
    try:
        return validate_nsearchives_url(text)
    except NseValidationError:
        return None


def _safe_symbol(val: object, fallback: str) -> str:
    text = _as_str(val)
    if text is None:
        return fallback
    try:
        return normalize_nse_symbol(text)
    except NseValidationError:
        return fallback


def parse_integrated_filings(
    raw_text: str,
    *,
    default_symbol: str,
) -> tuple[tuple[FilingMetadata, ...], int]:
    """Parse one page of /api/integrated-filing-results returning (rows, total_count)."""
    fallback_sym = normalize_nse_symbol(default_symbol)
    payload = _load_json(raw_text, "integrated-filing-results")
    if not isinstance(payload, Mapping):
        raise ExternalPayloadError("Expected object from integrated-filing-results")
    data = payload.get("data")
    if not isinstance(data, list):
        raise ExternalPayloadError("Expected list 'data' in integrated-filing-results")
    total_raw = _parse_int(payload.get("totalCount"))
    total_count = total_raw if total_raw is not None and total_raw >= 0 else len(data)

    rows: list[FilingMetadata] = []
    for entry in data:
        if not isinstance(entry, Mapping):
            continue
        seq_id = _as_str(entry.get("seq_Id"))
        if seq_id is None:
            continue
        b_raw = _as_str(entry.get("broadcast_Date"))
        r_raw = _as_str(entry.get("revised_Date"))
        c_raw = _as_str(entry.get("creation_Date"))
        eff_ts, eff_src = resolve_filing_availability_utc(b_raw, r_raw, c_raw)
        rows.append(
            FilingMetadata(
                seq_id=seq_id,
                symbol=_safe_symbol(entry.get("symbol"), fallback_sym),
                company_name=_as_str(entry.get("cmName")) or _as_str(entry.get("smName")) or "",
                filing_category=_parse_filing_category(entry.get("type")),
                revision_type=_parse_revision_type(entry.get("type_Sub")),
                consolidation_scope=_parse_scope(entry.get("consolidated")),
                period_end=parse_nse_date(_as_str(entry.get("qe_Date"))),
                audited=_parse_audited(entry.get("audited")),
                broadcast_ts_utc=parse_nse_timestamp_to_utc(b_raw),
                revised_ts_utc=parse_nse_timestamp_to_utc(r_raw),
                creation_ts_utc=parse_nse_timestamp_to_utc(c_raw),
                effective_available_at_utc=eff_ts,
                availability_source=eff_src,
                xbrl_url=_safe_archive_url(entry.get("xbrl")),
                pdf_url=_safe_archive_url(entry.get("pdf_attach")),
                revision_remark=_as_str(entry.get("revision_Remark")),
                is_legacy=False,
            )
        )
    return tuple(rows), total_count


def parse_legacy_financial_results(
    raw_text: str,
    *,
    default_symbol: str,
) -> tuple[tuple[FilingMetadata, ...], int]:
    """Parse legacy /api/corporates-financial-results dropping rows lacking broadCastDate."""
    fallback_sym = normalize_nse_symbol(default_symbol)
    payload = _load_json(raw_text, "corporates-financial-results")
    if not isinstance(payload, list):
        raise ExternalPayloadError("Expected list from corporates-financial-results")

    kept: list[FilingMetadata] = []
    dropped = 0
    for entry in payload:
        if not isinstance(entry, Mapping):
            continue
        b_raw = _as_str(entry.get("broadCastDate"))
        try:
            b_ts = parse_nse_timestamp_to_utc(b_raw)
        except ExternalPayloadError:
            dropped += 1
            continue
        if b_ts is None:
            dropped += 1
            continue
        seq_id = _as_str(entry.get("seqNumber")) or f"legacy-{b_ts.strftime('%Y%m%d%H%M%S')}"
        eff_ts, eff_src = resolve_filing_availability_utc(b_raw, None, None)
        kept.append(
            FilingMetadata(
                seq_id=seq_id,
                symbol=_safe_symbol(entry.get("symbol"), fallback_sym),
                company_name=_as_str(entry.get("companyName")) or "",
                filing_category="financials",
                revision_type=FilingRevisionType.LEGACY,
                consolidation_scope=_parse_scope(entry.get("consolidated")),
                period_end=parse_nse_date(_as_str(entry.get("toDate"))),
                audited=_parse_audited(entry.get("audited")),
                broadcast_ts_utc=b_ts,
                revised_ts_utc=None,
                creation_ts_utc=parse_nse_timestamp_to_utc(_as_str(entry.get("exchdisstime"))),
                effective_available_at_utc=eff_ts,
                availability_source=eff_src,
                xbrl_url=_safe_archive_url(entry.get("xbrl")),
                pdf_url=_safe_archive_url(entry.get("resultDetailedDataLink")),
                revision_remark=None,
                is_legacy=True,
            )
        )
    return tuple(kept), dropped


def parse_nextapi_quote_metadata(raw_text: str) -> QuoteMetadataRecord:
    """Parse NextApi getSymbolData metadata for current symbol ISIN and close price."""
    payload = _load_json(raw_text, "NextApi getSymbolData")
    if not isinstance(payload, Mapping):
        raise ExternalPayloadError("Expected object from NextApi getSymbolData")
    eq_resp = payload.get("equityResponse")
    if not isinstance(eq_resp, list) or not eq_resp or not isinstance(eq_resp[0], Mapping):
        raise ExternalPayloadError("Missing equityResponse[0] in NextApi getSymbolData")
    item = eq_resp[0]
    meta = item.get("metaData")
    if not isinstance(meta, Mapping):
        raise ExternalPayloadError("Missing metaData in NextApi getSymbolData")
    sym_raw = _as_str(meta.get("symbol"))
    if sym_raw is None:
        raise ExternalPayloadError("Missing symbol in NextApi metaData")
    return QuoteMetadataRecord(
        symbol=normalize_nse_symbol(sym_raw),
        company_name=_as_str(meta.get("companyName")) or "",
        isin=_as_str(meta.get("isinCode")),
        close_price=_parse_float(meta.get("closePrice")),
        last_update_utc=parse_nse_timestamp_to_utc(_as_str(item.get("lastUpdateTime"))),
    )


def parse_nextapi_financial_status(
    raw_text: str,
    *,
    symbol: str,
) -> tuple[FinancialStatusRecord, ...]:
    """Parse NextApi getFinancialStatus standalone summary rows (INR Lakhs)."""
    norm_sym = normalize_nse_symbol(symbol)
    payload = _load_json(raw_text, "NextApi getFinancialStatus")
    if not isinstance(payload, list):
        raise ExternalPayloadError("Expected list from NextApi getFinancialStatus")
    rows: list[FinancialStatusRecord] = []
    for entry in payload:
        if not isinstance(entry, Mapping):
            continue
        rows.append(
            FinancialStatusRecord(
                symbol=norm_sym,
                period_end=parse_nse_date(_as_str(entry.get("to_date"))),
                total_income_lakhs=_parse_float(entry.get("totalIncome")),
                pbt_lakhs=_parse_float(entry.get("reProLossBefTax")),
                pat_lakhs=_parse_float(entry.get("netProLossAftTax")),
                eps=_parse_float(entry.get("eps")),
                audited=_parse_audited(entry.get("audited")),
                rebroadcast_ts_utc=parse_nse_timestamp_to_utc(
                    _as_str(entry.get("re_broadcast_timestamp"))
                ),
            )
        )
    return tuple(rows)


def parse_corporate_announcements(
    raw_text: str,
    *,
    default_symbol: str | None = None,
) -> tuple[AnnouncementRecord, ...]:
    """Parse /api/corporate-announcements preserving raw sm_isin (may be pre-split)."""
    fallback_sym = normalize_nse_symbol(default_symbol) if default_symbol is not None else "UNKNOWN"
    payload = _load_json(raw_text, "corporate-announcements")
    if not isinstance(payload, list):
        raise ExternalPayloadError("Expected list from corporate-announcements")
    rows: list[AnnouncementRecord] = []
    for entry in payload:
        if not isinstance(entry, Mapping):
            continue
        seq_id = _as_str(entry.get("seq_id"))
        if seq_id is None:
            continue
        rows.append(
            AnnouncementRecord(
                seq_id=seq_id,
                symbol=_safe_symbol(entry.get("symbol"), fallback_sym),
                isin=_as_str(entry.get("sm_isin")),
                company_name=_as_str(entry.get("sm_name")) or "",
                desc=_as_str(entry.get("desc")) or "",
                text=_as_str(entry.get("attchmntText")) or "",
                announcement_ts_utc=parse_nse_timestamp_to_utc(_as_str(entry.get("an_dt"))),
                exchange_diss_ts_utc=parse_nse_timestamp_to_utc(
                    _as_str(entry.get("exchdisstime"))
                ),
                attachment_url=_safe_archive_url(entry.get("attchmntFile")),
                has_xbrl=_parse_bool_flag(entry.get("hasXbrl")),
            )
        )
    return tuple(rows)


def parse_board_meetings(
    raw_text: str,
    *,
    default_symbol: str,
) -> tuple[BoardMeetingRecord, ...]:
    """Parse /api/corporate-board-meetings."""
    fallback_sym = normalize_nse_symbol(default_symbol)
    payload = _load_json(raw_text, "corporate-board-meetings")
    if not isinstance(payload, list):
        raise ExternalPayloadError("Expected list from corporate-board-meetings")
    rows: list[BoardMeetingRecord] = []
    for entry in payload:
        if not isinstance(entry, Mapping):
            continue
        rows.append(
            BoardMeetingRecord(
                symbol=_safe_symbol(entry.get("bm_symbol"), fallback_sym),
                isin=_as_str(entry.get("sm_isin")),
                company_name=_as_str(entry.get("sm_name")) or "",
                meeting_date=parse_nse_date(_as_str(entry.get("bm_date"))),
                purpose=_as_str(entry.get("bm_purpose")) or "",
                description=_as_str(entry.get("bm_desc")) or "",
                announced_ts_utc=parse_nse_timestamp_to_utc(
                    _as_str(entry.get("bm_timestamp")) or _as_str(entry.get("sysTime"))
                ),
                attachment_url=_safe_archive_url(entry.get("attachment")),
            )
        )
    return tuple(rows)


def parse_event_calendar(raw_text: str) -> tuple[EventCalendarRecord, ...]:
    """Parse market-wide /api/event-calendar."""
    payload = _load_json(raw_text, "event-calendar")
    if not isinstance(payload, list):
        raise ExternalPayloadError("Expected list from event-calendar")
    rows: list[EventCalendarRecord] = []
    for entry in payload:
        if not isinstance(entry, Mapping):
            continue
        sym_raw = _as_str(entry.get("symbol"))
        if sym_raw is None:
            continue
        try:
            sym = normalize_nse_symbol(sym_raw)
        except NseValidationError:
            continue
        rows.append(
            EventCalendarRecord(
                symbol=sym,
                company_name=_as_str(entry.get("company")) or "",
                purpose=_as_str(entry.get("purpose")) or "",
                description=_as_str(entry.get("bm_desc")) or "",
                event_date=parse_nse_date(_as_str(entry.get("date"))),
            )
        )
    return tuple(rows)


def parse_corporate_actions(
    raw_text: str,
    *,
    default_symbol: str,
) -> tuple[CorporateActionRecord, ...]:
    """Parse /api/corporates-corporateActions."""
    fallback_sym = normalize_nse_symbol(default_symbol)
    payload = _load_json(raw_text, "corporates-corporateActions")
    if not isinstance(payload, list):
        raise ExternalPayloadError("Expected list from corporates-corporateActions")
    rows: list[CorporateActionRecord] = []
    for entry in payload:
        if not isinstance(entry, Mapping):
            continue
        rows.append(
            CorporateActionRecord(
                symbol=_safe_symbol(entry.get("symbol"), fallback_sym),
                isin=_as_str(entry.get("isin")),
                company_name=_as_str(entry.get("comp")) or "",
                subject=_as_str(entry.get("subject")) or "",
                ex_date=parse_nse_date(_as_str(entry.get("exDate"))),
                record_date=parse_nse_date(_as_str(entry.get("recDate"))),
                face_value=_parse_float(entry.get("faceVal")),
                broadcast_ts_utc=parse_nse_timestamp_to_utc(
                    _as_str(entry.get("caBroadcastDate"))
                ),
            )
        )
    return tuple(rows)


def parse_shareholding_master(
    raw_text: str,
    *,
    default_symbol: str,
) -> tuple[ShareholdingRecord, ...]:
    """Parse /api/corporate-share-holdings-master."""
    fallback_sym = normalize_nse_symbol(default_symbol)
    payload = _load_json(raw_text, "corporate-share-holdings-master")
    if not isinstance(payload, list):
        raise ExternalPayloadError("Expected list from corporate-share-holdings-master")
    rows: list[ShareholdingRecord] = []
    for entry in payload:
        if not isinstance(entry, Mapping):
            continue
        record_id = _as_str(entry.get("recordId"))
        if record_id is None:
            continue
        revised_flag = (_as_str(entry.get("revisedData")) or "").upper() in {
            "Y",
            "YES",
            "TRUE",
            "1",
            "REVISED",
        } or (_as_str(entry.get("revisedStatus")) or "").upper() == "REVISED"
        rows.append(
            ShareholdingRecord(
                record_id=record_id,
                symbol=_safe_symbol(entry.get("symbol"), fallback_sym),
                isin=_as_str(entry.get("isin")),
                period_end=parse_nse_date(_as_str(entry.get("date"))),
                promoter_pct=_parse_float(entry.get("pr_and_prgrp")),
                public_pct=_parse_float(entry.get("public_val")),
                employee_trusts_pct=_parse_float(entry.get("employeeTrusts")),
                revised_data=revised_flag,
                broadcast_ts_utc=parse_nse_timestamp_to_utc(_as_str(entry.get("broadcastDate"))),
                xbrl_url=_safe_archive_url(entry.get("xbrl")),
            )
        )
    return tuple(rows)


def parse_pledge_data(
    raw_text: str,
    *,
    default_symbol: str | None = None,
) -> tuple[PledgeRecord, ...]:
    """Parse /api/corporate-pledgedata keeping promoter and total-share pledges separated."""
    fallback_sym = normalize_nse_symbol(default_symbol) if default_symbol is not None else None
    payload = _load_json(raw_text, "corporate-pledgedata")
    if not isinstance(payload, Mapping):
        raise ExternalPayloadError("Expected object from corporate-pledgedata")
    data = payload.get("data")
    if not isinstance(data, list):
        raise ExternalPayloadError("Expected list 'data' in corporate-pledgedata")
    rows: list[PledgeRecord] = []
    for entry in data:
        if not isinstance(entry, Mapping):
            continue
        company_name = _as_str(entry.get("comName"))
        if company_name is None:
            continue
        tot_promoter = _parse_int(entry.get("totPromoterHolding"))
        raw_promo_pledged = _parse_float(entry.get("percPromoterShares"))
        promo_pledged = (
            raw_promo_pledged if (tot_promoter is not None and tot_promoter > 0) else None
        )
        raw_sym = _as_str(entry.get("symbol"))
        sym: str | None = fallback_sym
        if raw_sym is not None:
            try:
                sym = normalize_nse_symbol(raw_sym)
            except NseValidationError:
                sym = fallback_sym
        rows.append(
            PledgeRecord(
                company_name=company_name,
                shp_date=parse_nse_date(_as_str(entry.get("shp"))),
                broadcast_ts_utc=parse_nse_timestamp_to_utc(_as_str(entry.get("broadcastDt"))),
                tot_issued_shares=_parse_int(entry.get("totIssuedShares")),
                tot_promoter_holding=tot_promoter,
                perc_promoter_holding=_parse_float(entry.get("percPromoterHolding")),
                perc_promoter_shares_pledged=promo_pledged,
                num_shares_pledged=_parse_int(entry.get("numSharesPledged")),
                perc_total_shares_pledged=_parse_float(entry.get("percSharesPledged")),
                symbol=sym,
                isin=_as_str(entry.get("isin")),
                normalized_company_name=normalize_company_name(company_name),
            )
        )
    return tuple(rows)


def parse_sast_reg29(
    raw_text: str,
    *,
    default_symbol: str,
) -> tuple[SastRecord, ...]:
    """Parse /api/corporate-sast-reg29."""
    fallback_sym = normalize_nse_symbol(default_symbol)
    payload = _load_json(raw_text, "corporate-sast-reg29")
    if not isinstance(payload, Mapping):
        raise ExternalPayloadError("Expected object from corporate-sast-reg29")
    data = payload.get("data")
    if not isinstance(data, list):
        raise ExternalPayloadError("Expected list 'data' in corporate-sast-reg29")
    rows: list[SastRecord] = []
    for entry in data:
        if not isinstance(entry, Mapping):
            continue
        app_no = _as_str(entry.get("application_no"))
        if app_no is None:
            continue
        rows.append(
            SastRecord(
                application_no=app_no,
                symbol=_safe_symbol(entry.get("symbol"), fallback_sym),
                acquirer_name=_as_str(entry.get("acquirerName")) or "",
                promoter_type=_as_str(entry.get("promoterType")) or "",
                acq_sale_type=_as_str(entry.get("acqSaleType")) or "",
                acquisition_mode=_as_str(entry.get("acquisitionMode")) or "",
                reg_type=_as_str(entry.get("regType")) or "",
                shares_acquired=_parse_float(entry.get("noOfShareAcq")),
                shares_sold=_parse_float(entry.get("noOfShareSale")),
                pct_acquired=_parse_float(entry.get("totAcqShare")),
                pct_after=_parse_float(entry.get("totAftShare")),
                reported_ts_utc=parse_nse_timestamp_to_utc(
                    _as_str(entry.get("sysTime")) or _as_str(entry.get("timestamp"))
                ),
                pct_sold=_parse_float(entry.get("totSaleShare")),
            )
        )
    return tuple(rows)


def _normalize_pit_side(
    txn_type: str,
    *,
    buy_qty: float | None,
    buy_val: float | None,
    sell_qty: float | None,
    sell_val: float | None,
    sec_acq: float | None,
    sec_val: float | None,
) -> tuple[Literal["BUY", "SELL", "PLEDGE", "OTHER"], float | None, float | None]:
    lowered = txn_type.lower()
    if any(tok in lowered for tok in ("pledge", "revoc", "encumbr", "invoc")):
        return "PLEDGE", sec_acq, sec_val
    if any(tok in lowered for tok in ("sell", "sale", "disposal")):
        qty = sell_qty if (sell_qty is not None and sell_qty > 0.0) else sec_acq
        val = sell_val if (sell_val is not None and sell_val > 0.0) else sec_val
        return "SELL", qty, val
    if any(tok in lowered for tok in ("buy", "purchase", "acquis", "acquire")):
        qty = buy_qty if (buy_qty is not None and buy_qty > 0.0) else sec_acq
        val = buy_val if (buy_val is not None and buy_val > 0.0) else sec_val
        return "BUY", qty, val
    return "OTHER", sec_acq, sec_val


def parse_pit_insider(
    raw_text: str,
    *,
    default_symbol: str,
) -> tuple[PitInsiderRecord, ...]:
    """Parse /api/corporates-pit normalizing Sell rows placed inside secAcq/secVal."""
    fallback_sym = normalize_nse_symbol(default_symbol)
    payload = _load_json(raw_text, "corporates-pit")
    if not isinstance(payload, Mapping):
        raise ExternalPayloadError("Expected object from corporates-pit")
    data = payload.get("data")
    if not isinstance(data, list):
        raise ExternalPayloadError("Expected list 'data' in corporates-pit")
    rows: list[PitInsiderRecord] = []
    for entry in data:
        if not isinstance(entry, Mapping):
            continue
        did = _as_str(entry.get("did"))
        if did is None:
            continue
        txn_type = _as_str(entry.get("tdpTransactionType")) or ""
        side, qty, val_inr = _normalize_pit_side(
            txn_type,
            buy_qty=_parse_float(entry.get("buyQuantity")),
            buy_val=_parse_float(entry.get("buyValue")),
            sell_qty=_parse_float(entry.get("sellquantity")),
            sell_val=_parse_float(entry.get("sellValue")),
            sec_acq=_parse_float(entry.get("secAcq")),
            sec_val=_parse_float(entry.get("secVal")),
        )
        rows.append(
            PitInsiderRecord(
                did=did,
                symbol=_safe_symbol(entry.get("symbol"), fallback_sym),
                acquirer_name=_as_str(entry.get("acqName")) or "",
                person_category=_as_str(entry.get("personCategory")) or "",
                transaction_type=txn_type,
                normalized_side=side,
                normalized_qty=qty,
                normalized_value_inr=val_inr,
                acq_from_date=parse_nse_date(_as_str(entry.get("acqfromDt"))),
                acq_to_date=parse_nse_date(_as_str(entry.get("acqtoDt"))),
                reported_ts_utc=parse_nse_timestamp_to_utc(_as_str(entry.get("date"))),
                xbrl_url=_safe_archive_url(entry.get("xbrl")),
            )
        )
    return tuple(rows)


def parse_index_constituents_csv(
    csv_text: str,
    *,
    index_name: str,
) -> tuple[IndexConstituentRecord, ...]:
    """Parse nsearchives index constituent CSV (Midcap 150 / Nifty 500)."""
    reader = csv.DictReader(io.StringIO(csv_text.lstrip("\ufeff")))
    if reader.fieldnames is None or not _REQUIRED_INDEX_CSV_COLUMNS.issubset(
        {col.strip() for col in reader.fieldnames if col is not None}
    ):
        raise ExternalPayloadError(
            f"Missing required CSV headers for {index_name}: got {reader.fieldnames!r}"
        )
    rows: list[IndexConstituentRecord] = []
    for raw_row in reader:
        cleaned = {k.strip(): (v or "").strip() for k, v in raw_row.items() if k is not None}
        sym_raw = cleaned.get("Symbol", "")
        if not sym_raw:
            continue
        rows.append(
            IndexConstituentRecord(
                symbol=normalize_nse_symbol(sym_raw),
                company_name=cleaned.get("Company Name", ""),
                industry=cleaned.get("Industry", ""),
                series=cleaned.get("Series", ""),
                isin=cleaned.get("ISIN Code", ""),
                index_name=index_name,
            )
        )
    return tuple(rows)

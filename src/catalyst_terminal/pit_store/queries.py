"""Pure parameterized SQL read helpers for strict zero-lookahead as-of snapshots."""

from __future__ import annotations

import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Literal

from catalyst_terminal.nse_client.contracts import (
    AnnouncementRecord,
    AvailabilitySource,
    BoardMeetingRecord,
    ConsolidationScope,
    CorporateActionRecord,
    FilingRevisionType,
    FilingTaxonomy,
    PitInsiderRecord,
    PledgeRecord,
    SastRecord,
    ShareholdingRecord,
    XbrlFactRecord,
)


def _parse_opt_iso_dt(raw: object) -> datetime | None:
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError(f"Expected timezone-aware ISO timestamp, got naive {raw!r}")
    return parsed.astimezone(UTC)


def _parse_opt_iso_date(raw: object) -> date | None:
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    return date.fromisoformat(text)


def _parse_opt_bool(raw: object) -> bool | None:
    if raw is None:
        return None
    return bool(int(str(raw)))


def _parse_pit_side(raw: object) -> Literal["BUY", "SELL", "PLEDGE", "OTHER"]:
    val = str(raw)
    if val == "BUY":
        return "BUY"
    if val == "SELL":
        return "SELL"
    if val == "PLEDGE":
        return "PLEDGE"
    return "OTHER"


@dataclass(frozen=True, slots=True)
class SecurityRecord:
    """Stored security reference record including sector industry and current ISIN."""

    symbol: str
    company_name: str
    normalized_company_name: str
    industry: str | None
    series: str | None
    current_isin: str | None
    index_names: tuple[str, ...]
    updated_at_utc: datetime


@dataclass(frozen=True, slots=True)
class IsinAliasRecord:
    """Observed ISIN alias history for a normalized NSE symbol."""

    symbol: str
    isin: str
    is_current: bool
    source: str
    first_seen_utc: datetime
    last_seen_utc: datetime


@dataclass(frozen=True, slots=True)
class StoredFiling:
    """Persisted filing header paired with its distinct non-dimensional XBRL facts."""

    seq_id: str
    raw_seq_id: str
    symbol: str
    company_name: str
    filing_category: str
    revision_type: FilingRevisionType
    consolidation_scope: ConsolidationScope
    taxonomy: FilingTaxonomy
    period_start: date | None
    period_end: date | None
    board_meeting_approval_date: date | None
    reporting_quarter: str | None
    level_of_rounding: str | None
    audited: bool | None
    effective_available_at_utc: datetime | None
    availability_source: AvailabilitySource
    raw_sha256: str | None
    revision_remark: str | None
    is_legacy: bool
    facts: tuple[XbrlFactRecord, ...]


@dataclass(frozen=True, slots=True)
class AsOfSnapshot:
    """Complete zero-lookahead Point-in-Time view of one symbol as of as_of_utc."""

    symbol: str
    as_of_utc: datetime
    consolidation_scope: ConsolidationScope
    security: SecurityRecord | None
    filings: tuple[StoredFiling, ...]
    latest_pledge: PledgeRecord | None
    latest_shareholding: ShareholdingRecord | None
    announcements: tuple[AnnouncementRecord, ...]
    board_meetings: tuple[BoardMeetingRecord, ...]
    corporate_actions: tuple[CorporateActionRecord, ...]
    sast_filings: tuple[SastRecord, ...]
    pit_insiders: tuple[PitInsiderRecord, ...]


_FILING_COLUMNS = (
    "seq_id, raw_seq_id, symbol, company_name, filing_category, revision_type, "
    "consolidation_scope, taxonomy, period_start, period_end, board_meeting_approval_date, "
    "reporting_quarter, level_of_rounding, audited, effective_available_at_utc, "
    "availability_source, raw_sha256, revision_remark, is_legacy"
)

_REV_ORDER_SQL = (
    "CASE revision_type "
    "WHEN 'REVISION' THEN 3 "
    "WHEN 'ORIGINAL' THEN 2 "
    "WHEN 'NEW' THEN 1 "
    "WHEN 'LEGACY' THEN 0 "
    "ELSE -1 END DESC, "
    "CASE WHEN raw_seq_id GLOB '[0-9]*' AND raw_seq_id NOT GLOB '*[^0-9]*' "
    "THEN CAST(raw_seq_id AS INTEGER) ELSE -1 END DESC, "
    "seq_id DESC"
)


def _fetch_facts_for_seq_id(conn: sqlite3.Connection, seq_id: str) -> tuple[XbrlFactRecord, ...]:
    rows = conn.execute(
        """
        SELECT tag, period_start, period_end, instant, duration_days, unit, decimals,
               numeric_value, text_value
        FROM xbrl_facts
        WHERE seq_id = ?
        ORDER BY tag, period_start, period_end, instant
        """,
        (seq_id,),
    ).fetchall()
    return tuple(
        XbrlFactRecord(
            tag=str(r[0]),
            period_start=_parse_opt_iso_date(r[1]),
            period_end=_parse_opt_iso_date(r[2]),
            instant=_parse_opt_iso_date(r[3]),
            duration_days=int(r[4]) if r[4] is not None else None,
            unit=str(r[5]),
            decimals=str(r[6]) if r[6] is not None else None,
            numeric_value=float(r[7]) if r[7] is not None else None,
            text_value=str(r[8]) if r[8] is not None else None,
        )
        for r in rows
    )


def _row_to_stored_filing(conn: sqlite3.Connection, r: sqlite3.Row) -> StoredFiling:
    seq_id = str(r["seq_id"])
    return StoredFiling(
        seq_id=seq_id,
        raw_seq_id=str(r["raw_seq_id"]),
        symbol=str(r["symbol"]),
        company_name=str(r["company_name"]),
        filing_category=str(r["filing_category"]),
        revision_type=FilingRevisionType(str(r["revision_type"])),
        consolidation_scope=ConsolidationScope(str(r["consolidation_scope"])),
        taxonomy=FilingTaxonomy(str(r["taxonomy"])),
        period_start=_parse_opt_iso_date(r["period_start"]),
        period_end=_parse_opt_iso_date(r["period_end"]),
        board_meeting_approval_date=_parse_opt_iso_date(r["board_meeting_approval_date"]),
        reporting_quarter=str(r["reporting_quarter"]) if r["reporting_quarter"] else None,
        level_of_rounding=str(r["level_of_rounding"]) if r["level_of_rounding"] else None,
        audited=_parse_opt_bool(r["audited"]),
        effective_available_at_utc=_parse_opt_iso_dt(r["effective_available_at_utc"]),
        availability_source=AvailabilitySource(str(r["availability_source"])),
        raw_sha256=str(r["raw_sha256"]) if r["raw_sha256"] else None,
        revision_remark=str(r["revision_remark"]) if r["revision_remark"] else None,
        is_legacy=bool(int(r["is_legacy"])),
        facts=_fetch_facts_for_seq_id(conn, seq_id),
    )


def select_security(conn: sqlite3.Connection, symbol: str) -> SecurityRecord | None:
    row = conn.execute(
        """
        SELECT symbol, company_name, normalized_company_name, industry, series,
               current_isin, index_names, updated_at_utc
        FROM securities
        WHERE symbol = ?
        """,
        (symbol,),
    ).fetchone()
    if row is None:
        return None
    raw_idx = str(row["index_names"]).strip()
    idx_names = tuple(sorted(part for part in raw_idx.split(",") if part))
    updated = _parse_opt_iso_dt(row["updated_at_utc"])
    if updated is None:
        return None
    return SecurityRecord(
        symbol=str(row["symbol"]),
        company_name=str(row["company_name"]),
        normalized_company_name=str(row["normalized_company_name"]),
        industry=str(row["industry"]) if row["industry"] else None,
        series=str(row["series"]) if row["series"] else None,
        current_isin=str(row["current_isin"]) if row["current_isin"] else None,
        index_names=idx_names,
        updated_at_utc=updated,
    )


def select_as_of_filings(
    conn: sqlite3.Connection,
    *,
    symbol: str,
    as_of_iso: str,
    consolidation_scope: ConsolidationScope,
    include_legacy: bool,
) -> tuple[StoredFiling, ...]:
    """Select the single latest financial revision per period_end available <= as_of_iso."""
    legacy_clause = "" if include_legacy else "AND is_legacy = 0"
    sql = (
        f"SELECT {_FILING_COLUMNS} FROM filings "
        "WHERE symbol = ? "
        "AND filing_category = 'financials' "
        "AND consolidation_scope = ? "
        "AND effective_available_at_utc IS NOT NULL "
        "AND effective_available_at_utc <= ? "
        "AND period_end IS NOT NULL "
        f"{legacy_clause} "
        f"ORDER BY period_end DESC, effective_available_at_utc DESC, {_REV_ORDER_SQL}"
    )
    rows = conn.execute(sql, (symbol, consolidation_scope.value, as_of_iso)).fetchall()
    selected: list[StoredFiling] = []
    seen_periods: set[str] = set()
    for row in rows:
        p_end = str(row["period_end"])
        if p_end in seen_periods:
            continue
        seen_periods.add(p_end)
        selected.append(_row_to_stored_filing(conn, row))
    return tuple(selected)


def select_filing_history(
    conn: sqlite3.Connection,
    *,
    symbol: str,
    period_end: date,
    consolidation_scope: ConsolidationScope,
) -> tuple[StoredFiling, ...]:
    """Return every revision for a symbol/period/scope chronologically for audit trails."""
    sql = (
        f"SELECT {_FILING_COLUMNS} FROM filings "
        "WHERE symbol = ? AND filing_category = 'financials' "
        "AND period_end = ? AND consolidation_scope = ? "
        "ORDER BY effective_available_at_utc ASC, "
        "CASE revision_type WHEN 'LEGACY' THEN 0 WHEN 'NEW' THEN 1 "
        "WHEN 'ORIGINAL' THEN 2 WHEN 'REVISION' THEN 3 ELSE -1 END ASC, "
        "CASE WHEN raw_seq_id GLOB '[0-9]*' AND raw_seq_id NOT GLOB '*[^0-9]*' "
        "THEN CAST(raw_seq_id AS INTEGER) ELSE -1 END ASC, seq_id ASC"
    )
    rows = conn.execute(
        sql,
        (symbol, period_end.isoformat(), consolidation_scope.value),
    ).fetchall()
    return tuple(_row_to_stored_filing(conn, r) for r in rows)


def _row_to_pledge(row: sqlite3.Row) -> PledgeRecord:
    return PledgeRecord(
        company_name=str(row["company_name"]),
        shp_date=_parse_opt_iso_date(row["shp_date"]),
        broadcast_ts_utc=_parse_opt_iso_dt(row["broadcast_ts_utc"]),
        tot_issued_shares=(
            int(row["tot_issued_shares"]) if row["tot_issued_shares"] is not None else None
        ),
        tot_promoter_holding=(
            int(row["tot_promoter_holding"]) if row["tot_promoter_holding"] is not None else None
        ),
        perc_promoter_holding=(
            float(row["perc_promoter_holding"])
            if row["perc_promoter_holding"] is not None
            else None
        ),
        perc_promoter_shares_pledged=(
            float(row["perc_promoter_shares_pledged"])
            if row["perc_promoter_shares_pledged"] is not None
            else None
        ),
        num_shares_pledged=(
            int(row["num_shares_pledged"]) if row["num_shares_pledged"] is not None else None
        ),
        perc_total_shares_pledged=(
            float(row["perc_total_shares_pledged"])
            if row["perc_total_shares_pledged"] is not None
            else None
        ),
        symbol=str(row["symbol"]) if row["symbol"] is not None else None,
        isin=str(row["isin"]) if row["isin"] is not None else None,
        normalized_company_name=str(row["normalized_company_name"]),
    )


def select_latest_pledge(
    conn: sqlite3.Connection,
    *,
    symbol: str,
    as_of_iso: str,
) -> PledgeRecord | None:
    row = conn.execute(
        """
        SELECT company_name, shp_date, broadcast_ts_utc, tot_issued_shares,
               tot_promoter_holding, perc_promoter_holding, perc_promoter_shares_pledged,
               num_shares_pledged, perc_total_shares_pledged, symbol, isin,
               normalized_company_name
        FROM pledges
        WHERE symbol = ?
          AND broadcast_ts_utc IS NOT NULL
          AND broadcast_ts_utc <= ?
        ORDER BY shp_date DESC, broadcast_ts_utc DESC
        LIMIT 1
        """,
        (symbol, as_of_iso),
    ).fetchone()
    if row is None:
        return None
    return _row_to_pledge(row)


def select_prior_pledge(
    conn: sqlite3.Connection,
    *,
    symbol: str,
    as_of_iso: str,
) -> PledgeRecord | None:
    latest = select_latest_pledge(conn, symbol=symbol, as_of_iso=as_of_iso)
    if latest is None or latest.shp_date is None:
        return None
    row = conn.execute(
        """
        SELECT company_name, shp_date, broadcast_ts_utc, tot_issued_shares,
               tot_promoter_holding, perc_promoter_holding, perc_promoter_shares_pledged,
               num_shares_pledged, perc_total_shares_pledged, symbol, isin,
               normalized_company_name
        FROM pledges
        WHERE symbol = ?
          AND broadcast_ts_utc IS NOT NULL
          AND broadcast_ts_utc <= ?
          AND shp_date IS NOT NULL
          AND shp_date < ?
        ORDER BY shp_date DESC, broadcast_ts_utc DESC
        LIMIT 1
        """,
        (symbol, as_of_iso, latest.shp_date.isoformat()),
    ).fetchone()
    if row is None:
        return None
    return _row_to_pledge(row)


def select_recent_revision_count(
    conn: sqlite3.Connection,
    *,
    symbol: str,
    start_iso: str,
    as_of_iso: str,
    consolidation_scope: ConsolidationScope | None = None,
) -> int:
    if consolidation_scope is None:
        row = conn.execute(
            """
            SELECT COUNT(*) FROM filings
            WHERE symbol = ?
              AND filing_category = 'financials'
              AND revision_type = 'REVISION'
              AND effective_available_at_utc IS NOT NULL
              AND effective_available_at_utc >= ?
              AND effective_available_at_utc <= ?
            """,
            (symbol, start_iso, as_of_iso),
        ).fetchone()
    else:
        row = conn.execute(
            """
            SELECT COUNT(*) FROM filings
            WHERE symbol = ?
              AND filing_category = 'financials'
              AND revision_type = 'REVISION'
              AND consolidation_scope = ?
              AND effective_available_at_utc IS NOT NULL
              AND effective_available_at_utc >= ?
              AND effective_available_at_utc <= ?
            """,
            (symbol, consolidation_scope.value, start_iso, as_of_iso),
        ).fetchone()
    return int(row[0]) if row is not None else 0


def select_latest_shareholding(
    conn: sqlite3.Connection,
    *,
    symbol: str,
    as_of_iso: str,
) -> ShareholdingRecord | None:
    row = conn.execute(
        """
        SELECT record_id, symbol, isin, period_end, promoter_pct, public_pct,
               employee_trusts_pct, revised_data, broadcast_ts_utc, xbrl_url
        FROM shareholding
        WHERE symbol = ?
          AND broadcast_ts_utc IS NOT NULL
          AND broadcast_ts_utc <= ?
        ORDER BY period_end DESC, broadcast_ts_utc DESC, record_id DESC
        LIMIT 1
        """,
        (symbol, as_of_iso),
    ).fetchone()
    if row is None:
        return None
    return ShareholdingRecord(
        record_id=str(row["record_id"]),
        symbol=str(row["symbol"]),
        isin=str(row["isin"]) if row["isin"] else None,
        period_end=_parse_opt_iso_date(row["period_end"]),
        promoter_pct=float(row["promoter_pct"]) if row["promoter_pct"] is not None else None,
        public_pct=float(row["public_pct"]) if row["public_pct"] is not None else None,
        employee_trusts_pct=(
            float(row["employee_trusts_pct"]) if row["employee_trusts_pct"] is not None else None
        ),
        revised_data=bool(int(row["revised_data"])),
        broadcast_ts_utc=_parse_opt_iso_dt(row["broadcast_ts_utc"]),
        xbrl_url=str(row["xbrl_url"]) if row["xbrl_url"] else None,
    )


def select_announcements(
    conn: sqlite3.Connection,
    *,
    symbol: str,
    as_of_iso: str,
) -> tuple[AnnouncementRecord, ...]:
    rows = conn.execute(
        """
        SELECT seq_id, symbol, isin, company_name, desc, text,
               announcement_ts_utc, exchange_diss_ts_utc, attachment_url, has_xbrl
        FROM announcements
        WHERE symbol = ?
          AND COALESCE(exchange_diss_ts_utc, announcement_ts_utc) IS NOT NULL
          AND COALESCE(exchange_diss_ts_utc, announcement_ts_utc) <= ?
        ORDER BY COALESCE(exchange_diss_ts_utc, announcement_ts_utc) DESC, seq_id DESC
        """,
        (symbol, as_of_iso),
    ).fetchall()
    return tuple(
        AnnouncementRecord(
            seq_id=str(r["seq_id"]),
            symbol=str(r["symbol"]),
            isin=str(r["isin"]) if r["isin"] else None,
            company_name=str(r["company_name"]),
            desc=str(r["desc"]),
            text=str(r["text"]),
            announcement_ts_utc=_parse_opt_iso_dt(r["announcement_ts_utc"]),
            exchange_diss_ts_utc=_parse_opt_iso_dt(r["exchange_diss_ts_utc"]),
            attachment_url=str(r["attachment_url"]) if r["attachment_url"] else None,
            has_xbrl=bool(int(r["has_xbrl"])),
        )
        for r in rows
    )


def select_board_meetings(
    conn: sqlite3.Connection,
    *,
    symbol: str,
    as_of_iso: str,
) -> tuple[BoardMeetingRecord, ...]:
    rows = conn.execute(
        """
        SELECT symbol, isin, company_name, meeting_date, purpose, description,
               announced_ts_utc, attachment_url
        FROM board_meetings
        WHERE symbol = ?
          AND announced_ts_utc IS NOT NULL
          AND announced_ts_utc <= ?
        ORDER BY meeting_date DESC, announced_ts_utc DESC
        """,
        (symbol, as_of_iso),
    ).fetchall()
    return tuple(_row_to_board_meeting(r) for r in rows)


def select_upcoming_board_meetings(
    conn: sqlite3.Connection,
    *,
    symbols: Sequence[str],
    as_of_iso: str,
    as_of_ist_date: date,
    window_end: date,
) -> tuple[BoardMeetingRecord, ...]:
    if not symbols:
        return ()
    placeholders = ",".join("?" for _ in symbols)
    sql = (
        "SELECT symbol, isin, company_name, meeting_date, purpose, description, "
        "announced_ts_utc, attachment_url FROM board_meetings "
        f"WHERE symbol IN ({placeholders}) "
        "AND announced_ts_utc IS NOT NULL AND announced_ts_utc <= ? "
        "AND meeting_date IS NOT NULL AND meeting_date >= ? AND meeting_date <= ? "
        "ORDER BY meeting_date ASC, symbol ASC, announced_ts_utc ASC"
    )
    params = (*symbols, as_of_iso, as_of_ist_date.isoformat(), window_end.isoformat())
    rows = conn.execute(sql, params).fetchall()
    return tuple(_row_to_board_meeting(r) for r in rows)


def _row_to_board_meeting(r: sqlite3.Row) -> BoardMeetingRecord:
    return BoardMeetingRecord(
        symbol=str(r["symbol"]),
        isin=str(r["isin"]) if r["isin"] else None,
        company_name=str(r["company_name"]),
        meeting_date=_parse_opt_iso_date(r["meeting_date"]),
        purpose=str(r["purpose"]),
        description=str(r["description"]),
        announced_ts_utc=_parse_opt_iso_dt(r["announced_ts_utc"]),
        attachment_url=str(r["attachment_url"]) if r["attachment_url"] else None,
    )


def select_corporate_actions(
    conn: sqlite3.Connection,
    *,
    symbol: str,
    as_of_iso: str,
) -> tuple[CorporateActionRecord, ...]:
    rows = conn.execute(
        """
        SELECT symbol, isin, company_name, subject, ex_date, record_date,
               face_value, broadcast_ts_utc
        FROM corporate_actions
        WHERE symbol = ?
          AND broadcast_ts_utc IS NOT NULL
          AND broadcast_ts_utc <= ?
        ORDER BY ex_date DESC, broadcast_ts_utc DESC
        """,
        (symbol, as_of_iso),
    ).fetchall()
    return tuple(
        CorporateActionRecord(
            symbol=str(r["symbol"]),
            isin=str(r["isin"]) if r["isin"] else None,
            company_name=str(r["company_name"]),
            subject=str(r["subject"]),
            ex_date=_parse_opt_iso_date(r["ex_date"]),
            record_date=_parse_opt_iso_date(r["record_date"]),
            face_value=float(r["face_value"]) if r["face_value"] is not None else None,
            broadcast_ts_utc=_parse_opt_iso_dt(r["broadcast_ts_utc"]),
        )
        for r in rows
    )


def select_sast_filings(
    conn: sqlite3.Connection,
    *,
    symbol: str,
    as_of_iso: str,
) -> tuple[SastRecord, ...]:
    rows = conn.execute(
        """
        SELECT application_no, symbol, acquirer_name, promoter_type, acq_sale_type,
               acquisition_mode, reg_type, shares_acquired, shares_sold,
               pct_acquired, pct_sold, pct_after, reported_ts_utc
        FROM sast_filings
        WHERE symbol = ?
          AND reported_ts_utc IS NOT NULL
          AND reported_ts_utc <= ?
        ORDER BY reported_ts_utc DESC, application_no DESC
        """,
        (symbol, as_of_iso),
    ).fetchall()
    return tuple(
        SastRecord(
            application_no=str(r["application_no"]),
            symbol=str(r["symbol"]),
            acquirer_name=str(r["acquirer_name"]),
            promoter_type=str(r["promoter_type"]),
            acq_sale_type=str(r["acq_sale_type"]),
            acquisition_mode=str(r["acquisition_mode"]),
            reg_type=str(r["reg_type"]),
            shares_acquired=(
                float(r["shares_acquired"]) if r["shares_acquired"] is not None else None
            ),
            shares_sold=float(r["shares_sold"]) if r["shares_sold"] is not None else None,
            pct_acquired=float(r["pct_acquired"]) if r["pct_acquired"] is not None else None,
            pct_after=float(r["pct_after"]) if r["pct_after"] is not None else None,
            reported_ts_utc=_parse_opt_iso_dt(r["reported_ts_utc"]),
            pct_sold=float(r["pct_sold"]) if r["pct_sold"] is not None else None,
        )
        for r in rows
    )


def select_pit_insiders(
    conn: sqlite3.Connection,
    *,
    symbol: str,
    as_of_iso: str,
) -> tuple[PitInsiderRecord, ...]:
    rows = conn.execute(
        """
        SELECT did, symbol, acquirer_name, person_category, transaction_type,
               normalized_side, normalized_qty, normalized_value_inr,
               acq_from_date, acq_to_date, reported_ts_utc, xbrl_url
        FROM pit_insiders
        WHERE symbol = ?
          AND reported_ts_utc IS NOT NULL
          AND reported_ts_utc <= ?
        ORDER BY reported_ts_utc DESC, did DESC
        """,
        (symbol, as_of_iso),
    ).fetchall()
    return tuple(
        PitInsiderRecord(
            did=str(r["did"]),
            symbol=str(r["symbol"]),
            acquirer_name=str(r["acquirer_name"]),
            person_category=str(r["person_category"]),
            transaction_type=str(r["transaction_type"]),
            normalized_side=_parse_pit_side(r["normalized_side"]),
            normalized_qty=(
                float(r["normalized_qty"]) if r["normalized_qty"] is not None else None
            ),
            normalized_value_inr=(
                float(r["normalized_value_inr"]) if r["normalized_value_inr"] is not None else None
            ),
            acq_from_date=_parse_opt_iso_date(r["acq_from_date"]),
            acq_to_date=_parse_opt_iso_date(r["acq_to_date"]),
            reported_ts_utc=_parse_opt_iso_dt(r["reported_ts_utc"]),
            xbrl_url=str(r["xbrl_url"]) if r["xbrl_url"] else None,
        )
        for r in rows
    )


def select_isin_aliases(conn: sqlite3.Connection, *, symbol: str) -> tuple[IsinAliasRecord, ...]:
    rows = conn.execute(
        """
        SELECT symbol, isin, is_current, source, first_seen_utc, last_seen_utc
        FROM isin_aliases
        WHERE symbol = ?
        ORDER BY is_current DESC, last_seen_utc DESC, isin ASC
        """,
        (symbol,),
    ).fetchall()
    out: list[IsinAliasRecord] = []
    for r in rows:
        first_dt = _parse_opt_iso_dt(r["first_seen_utc"])
        last_dt = _parse_opt_iso_dt(r["last_seen_utc"])
        if first_dt is None or last_dt is None:
            continue
        out.append(
            IsinAliasRecord(
                symbol=str(r["symbol"]),
                isin=str(r["isin"]),
                is_current=bool(int(r["is_current"])),
                source=str(r["source"]),
                first_seen_utc=first_dt,
                last_seen_utc=last_dt,
            )
        )
    return tuple(out)


def select_financial_filings_in_window(
    conn: sqlite3.Connection,
    *,
    symbols: Sequence[str],
    start_iso: str,
    end_iso: str,
) -> tuple[StoredFiling, ...]:
    """Return financial filings whose effective_available_at_utc falls in [start_iso, end_iso]."""
    if not symbols:
        return ()
    placeholders = ",".join("?" for _ in symbols)
    rows = conn.execute(
        f"""
        SELECT {_FILING_COLUMNS}
        FROM filings
        WHERE symbol IN ({placeholders})
          AND filing_category = 'financials'
          AND effective_available_at_utc IS NOT NULL
          AND effective_available_at_utc >= ?
          AND effective_available_at_utc <= ?
        ORDER BY effective_available_at_utc ASC, symbol ASC, seq_id ASC
        """,
        (*symbols, start_iso, end_iso),
    ).fetchall()
    return tuple(_row_to_stored_filing(conn, r) for r in rows)

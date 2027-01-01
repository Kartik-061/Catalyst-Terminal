"""Bitemporal SQLite (WAL) Point-in-Time filing and corporate-event store."""

from __future__ import annotations

import sqlite3
from collections.abc import Mapping, Sequence
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Self

from catalyst_terminal.nse_client.contracts import (
    IST,
    AnnouncementRecord,
    BoardMeetingRecord,
    ConsolidationScope,
    CorporateActionRecord,
    EventCalendarRecord,
    FilingMetadata,
    FilingTaxonomy,
    IndexConstituentRecord,
    IntegratedFilingsBatch,
    ParsedXbrlFiling,
    PitInsiderRecord,
    PledgeRecord,
    QuoteMetadataRecord,
    SastRecord,
    ShareholdingRecord,
    normalize_company_name,
    normalize_nse_symbol,
)
from catalyst_terminal.pit_store.queries import (
    AsOfSnapshot,
    IsinAliasRecord,
    StoredFiling,
    select_announcements,
    select_as_of_filings,
    select_board_meetings,
    select_corporate_actions,
    select_filing_history,
    select_financial_filings_in_window,
    select_isin_aliases,
    select_latest_pledge,
    select_latest_shareholding,
    select_pit_insiders,
    select_prior_pledge,
    select_recent_revision_count,
    select_sast_filings,
    select_security,
    select_upcoming_board_meetings,
)
from catalyst_terminal.pit_store.schema import (
    SCHEMA_VERSION,
    PitStoreValidationError,
    deterministic_key,
    initialize_schema,
    opt_date_iso,
    optional_utc_iso,
    require_finite_float,
    require_non_bool_int,
    require_utc_iso,
    validate_db_path,
)


def _filing_pk(symbol: str, filing: FilingMetadata) -> str:
    if filing.is_legacy:
        return f"legacy::{symbol}::{filing.seq_id}"
    return filing.seq_id


class PitStore:
    """Zero-lookahead SQLite (WAL) store enforcing explicit read/write snapshot transactions."""

    def __init__(self, db_path: Path | str = ":memory:") -> None:
        resolved, is_memory = validate_db_path(db_path)
        self.db_path = resolved
        self.schema_version = SCHEMA_VERSION
        self._conn = sqlite3.connect(resolved, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        try:
            self.journal_mode = initialize_schema(self._conn, is_memory=is_memory)
        except Exception:
            self._conn.close()
            raise

    def close(self) -> None:
        """Close the underlying SQLite connection."""
        self._conn.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def _write_tx(self) -> None:
        self._conn.execute("BEGIN IMMEDIATE")

    def _read_tx(self) -> None:
        self._conn.execute("BEGIN DEFERRED")

    def _safe_rollback(self) -> None:
        if self._conn.in_transaction:
            self._conn.execute("ROLLBACK")

    def _record_isin_alias(
        self,
        *,
        symbol: str,
        isin: str | None,
        source: str,
        seen_iso: str,
        authoritative_current: bool,
    ) -> None:
        if not isin:
            return
        cleaned = isin.strip().upper()
        if not cleaned:
            return
        should_promote = authoritative_current
        if authoritative_current and source == "index_csv":
            newer_quote = self._conn.execute(
                """
                SELECT 1 FROM isin_aliases
                WHERE symbol = ? AND isin != ? AND is_current = 1
                  AND source = 'quote_meta' AND last_seen_utc > ?
                LIMIT 1
                """,
                (symbol, cleaned, seen_iso),
            ).fetchone()
            if newer_quote is not None:
                should_promote = False
        if should_promote:
            self._conn.execute(
                "UPDATE isin_aliases SET is_current = 0 WHERE symbol = ? AND isin != ?",
                (symbol, cleaned),
            )
        existing = self._conn.execute(
            """
            SELECT is_current, source, first_seen_utc, last_seen_utc
            FROM isin_aliases WHERE symbol = ? AND isin = ?
            """,
            (symbol, cleaned),
        ).fetchone()
        if existing is None:
            self._conn.execute(
                """
                INSERT INTO isin_aliases
                    (symbol, isin, is_current, source, first_seen_utc, last_seen_utc)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (symbol, cleaned, 1 if should_promote else 0, source, seen_iso, seen_iso),
            )
        else:
            prev_current = int(existing["is_current"]) == 1
            prev_source = str(existing["source"])
            first_seen = min(str(existing["first_seen_utc"]), seen_iso)
            last_seen = max(str(existing["last_seen_utc"]), seen_iso)
            new_current = 1 if (should_promote or prev_current) else 0
            if should_promote or (not prev_current and seen_iso >= str(existing["last_seen_utc"])):
                new_source = source
            else:
                new_source = prev_source
            self._conn.execute(
                """
                UPDATE isin_aliases
                SET is_current = ?, first_seen_utc = ?, last_seen_utc = ?, source = ?
                WHERE symbol = ? AND isin = ?
                """,
                (new_current, first_seen, last_seen, new_source, symbol, cleaned),
            )

    def _build_name_lookup(
        self,
    ) -> tuple[dict[str, tuple[str, str | None]], set[str]]:
        rows = self._conn.execute(
            "SELECT symbol, current_isin, normalized_company_name FROM securities"
        ).fetchall()
        grouped: dict[str, list[tuple[str, str | None]]] = {}
        for r in rows:
            norm = str(r["normalized_company_name"])
            if not norm:
                continue
            sym = str(r["symbol"])
            isin = str(r["current_isin"]) if r["current_isin"] else None
            grouped.setdefault(norm, []).append((sym, isin))
        unique_map: dict[str, tuple[str, str | None]] = {}
        ambiguous: set[str] = set()
        for norm, entries in grouped.items():
            if len(entries) == 1:
                unique_map[norm] = entries[0]
            else:
                ambiguous.add(norm)
        return unique_map, ambiguous

    def _backfill_pledges(self) -> int:
        unique_map, ambiguous = self._build_name_lookup()
        updated = 0
        for norm_name, (sym, isin) in unique_map.items():
            cur = self._conn.execute(
                """
                UPDATE pledges
                SET symbol = ?, symbol_source = 'NAME_BACKFILL', isin = COALESCE(isin, ?)
                WHERE symbol IS NULL
                  AND (symbol_source IS NULL OR symbol_source = 'NAME_BACKFILL')
                  AND normalized_company_name = ?
                """,
                (sym, isin, norm_name),
            )
            updated += max(cur.rowcount, 0)
        for norm_name in ambiguous:
            self._conn.execute(
                """
                UPDATE pledges
                SET symbol = NULL, isin = NULL, symbol_source = NULL
                WHERE symbol_source = 'NAME_BACKFILL' AND normalized_company_name = ?
                """,
                (norm_name,),
            )
        return updated

    def upsert_securities(
        self,
        records: Sequence[IndexConstituentRecord],
        *,
        updated_at_utc: datetime,
    ) -> int:
        """Upsert index/reference securities and backfill unmatched bulk pledge rows."""
        ts_iso = require_utc_iso(updated_at_utc, "updated_at_utc")
        self._write_tx()
        try:
            for rec in records:
                sym = normalize_nse_symbol(rec.symbol)
                norm_name = normalize_company_name(rec.company_name)
                existing = self._conn.execute(
                    "SELECT index_names FROM securities WHERE symbol = ?",
                    (sym,),
                ).fetchone()
                idx_set: set[str] = set()
                if existing is not None and str(existing["index_names"]).strip():
                    idx_set.update(str(existing["index_names"]).split(","))
                if rec.index_name.strip():
                    idx_set.add(rec.index_name.strip())
                merged_idx = ",".join(sorted(idx_set))
                self._conn.execute(
                    """
                    INSERT INTO securities (
                        symbol, company_name, normalized_company_name, industry,
                        series, current_isin, index_names, updated_at_utc
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(symbol) DO UPDATE SET
                        company_name = CASE
                            WHEN excluded.company_name != '' THEN excluded.company_name
                            ELSE securities.company_name
                        END,
                        normalized_company_name = CASE
                            WHEN excluded.normalized_company_name != ''
                            THEN excluded.normalized_company_name
                            ELSE securities.normalized_company_name
                        END,
                        industry = COALESCE(excluded.industry, securities.industry),
                        series = COALESCE(excluded.series, securities.series),
                        current_isin = COALESCE(excluded.current_isin, securities.current_isin),
                        index_names = excluded.index_names,
                        updated_at_utc = excluded.updated_at_utc
                    """,
                    (
                        sym,
                        rec.company_name,
                        norm_name,
                        rec.industry or None,
                        rec.series or None,
                        rec.isin or None,
                        merged_idx,
                        ts_iso,
                    ),
                )
                self._record_isin_alias(
                    symbol=sym,
                    isin=rec.isin,
                    source="index_csv",
                    seen_iso=ts_iso,
                    authoritative_current=True,
                )
            backfilled = self._backfill_pledges()
            self._conn.execute("COMMIT")
            return backfilled
        except BaseException:
            self._safe_rollback()
            raise

    def upsert_quote_metadata(
        self,
        quote_meta: QuoteMetadataRecord,
        *,
        seen_at_utc: datetime,
    ) -> None:
        """Persist authoritative NextApi quote metadata and update current_isin alias."""
        sym = normalize_nse_symbol(quote_meta.symbol)
        seen_iso = require_utc_iso(seen_at_utc, "seen_at_utc")
        norm_name = normalize_company_name(quote_meta.company_name)
        self._write_tx()
        try:
            self._conn.execute(
                """
                INSERT INTO securities (
                    symbol, company_name, normalized_company_name, industry,
                    series, current_isin, index_names, updated_at_utc
                ) VALUES (?, ?, ?, NULL, NULL, ?, '', ?)
                ON CONFLICT(symbol) DO UPDATE SET
                    company_name = CASE
                        WHEN excluded.company_name != '' THEN excluded.company_name
                        ELSE securities.company_name
                    END,
                    normalized_company_name = CASE
                        WHEN excluded.normalized_company_name != ''
                        THEN excluded.normalized_company_name
                        ELSE securities.normalized_company_name
                    END,
                    current_isin = COALESCE(excluded.current_isin, securities.current_isin),
                    updated_at_utc = excluded.updated_at_utc
                """,
                (sym, quote_meta.company_name, norm_name, quote_meta.isin, seen_iso),
            )
            self._record_isin_alias(
                symbol=sym,
                isin=quote_meta.isin,
                source="quote_meta",
                seen_iso=seen_iso,
                authoritative_current=True,
            )
            self._backfill_pledges()
            self._conn.execute("COMMIT")
        except BaseException:
            self._safe_rollback()
            raise

    def _insert_one_filing(
        self,
        *,
        norm_sym: str,
        filing: FilingMetadata,
        parsed: ParsedXbrlFiling | None,
        byte_size: int | None,
        ingested_iso: str,
        allow_missing_timestamp: bool,
    ) -> None:
        if filing.effective_available_at_utc is None and not allow_missing_timestamp:
            raise PitStoreValidationError(
                f"Refusing filing {filing.seq_id} without effective_available_at_utc"
            )
        pk = _filing_pk(norm_sym, filing)
        scope = (
            parsed.consolidation_scope
            if (parsed is not None and parsed.consolidation_scope != ConsolidationScope.UNKNOWN)
            else filing.consolidation_scope
        )
        taxonomy = (
            parsed.taxonomy
            if parsed is not None
            else (
                FilingTaxonomy.GOVERNANCE
                if filing.filing_category == "governance"
                else FilingTaxonomy.OTHER
            )
        )
        p_start = opt_date_iso(parsed.period_start) if parsed is not None else None
        p_end = opt_date_iso(
            parsed.period_end if (parsed is not None and parsed.period_end) else filing.period_end
        )
        bm_date = opt_date_iso(parsed.board_meeting_approval_date) if parsed is not None else None
        rep_q = parsed.reporting_quarter if parsed is not None else None
        rounding = parsed.level_of_rounding if parsed is not None else None
        audited_val = (
            parsed.audited
            if (parsed is not None and parsed.audited is not None)
            else filing.audited
        )
        audited_int = int(audited_val) if audited_val is not None else None
        raw_sha = parsed.raw_sha256 if parsed is not None else None
        if parsed is not None:
            existing_sha_row = self._conn.execute(
                "SELECT raw_sha256 FROM filings WHERE seq_id = ?",
                (pk,),
            ).fetchone()
            if (
                existing_sha_row is not None
                and existing_sha_row[0] is not None
                and str(existing_sha_row[0]) != parsed.raw_sha256
            ):
                raise PitStoreValidationError(
                    f"Conflicting raw_sha256 for seq_id={pk}: "
                    f"existing={existing_sha_row[0]} vs new={parsed.raw_sha256}"
                )

        self._conn.execute(
            """
            INSERT INTO filings (
                seq_id, raw_seq_id, symbol, company_name, filing_category,
                revision_type, consolidation_scope, taxonomy, period_start, period_end,
                board_meeting_approval_date, reporting_quarter, level_of_rounding,
                audited, broadcast_ts_utc, revised_ts_utc, creation_ts_utc,
                effective_available_at_utc, availability_source, xbrl_url, pdf_url,
                raw_sha256, revision_remark, is_legacy, ingested_at_utc
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(seq_id) DO UPDATE SET
                taxonomy = CASE
                    WHEN filings.raw_sha256 IS NULL AND excluded.raw_sha256 IS NOT NULL
                         AND excluded.taxonomy != 'OTHER'
                    THEN excluded.taxonomy ELSE filings.taxonomy
                END,
                consolidation_scope = CASE
                    WHEN filings.raw_sha256 IS NULL AND excluded.raw_sha256 IS NOT NULL
                         AND excluded.consolidation_scope != 'UNKNOWN'
                    THEN excluded.consolidation_scope ELSE filings.consolidation_scope
                END,
                period_start = CASE
                    WHEN filings.raw_sha256 IS NULL AND excluded.raw_sha256 IS NOT NULL
                    THEN COALESCE(excluded.period_start, filings.period_start)
                    ELSE COALESCE(filings.period_start, excluded.period_start)
                END,
                period_end = CASE
                    WHEN filings.raw_sha256 IS NULL AND excluded.raw_sha256 IS NOT NULL
                    THEN COALESCE(excluded.period_end, filings.period_end)
                    ELSE COALESCE(filings.period_end, excluded.period_end)
                END,
                board_meeting_approval_date = CASE
                    WHEN filings.raw_sha256 IS NULL AND excluded.raw_sha256 IS NOT NULL
                    THEN COALESCE(
                        excluded.board_meeting_approval_date,
                        filings.board_meeting_approval_date
                    )
                    ELSE COALESCE(
                        filings.board_meeting_approval_date,
                        excluded.board_meeting_approval_date
                    )
                END,
                reporting_quarter = CASE
                    WHEN filings.raw_sha256 IS NULL AND excluded.raw_sha256 IS NOT NULL
                    THEN COALESCE(excluded.reporting_quarter, filings.reporting_quarter)
                    ELSE COALESCE(filings.reporting_quarter, excluded.reporting_quarter)
                END,
                level_of_rounding = CASE
                    WHEN filings.raw_sha256 IS NULL AND excluded.raw_sha256 IS NOT NULL
                    THEN COALESCE(excluded.level_of_rounding, filings.level_of_rounding)
                    ELSE COALESCE(filings.level_of_rounding, excluded.level_of_rounding)
                END,
                audited = CASE
                    WHEN filings.raw_sha256 IS NULL AND excluded.raw_sha256 IS NOT NULL
                    THEN COALESCE(excluded.audited, filings.audited)
                    ELSE COALESCE(filings.audited, excluded.audited)
                END,
                broadcast_ts_utc = COALESCE(filings.broadcast_ts_utc, excluded.broadcast_ts_utc),
                revised_ts_utc = COALESCE(filings.revised_ts_utc, excluded.revised_ts_utc),
                creation_ts_utc = COALESCE(filings.creation_ts_utc, excluded.creation_ts_utc),
                effective_available_at_utc = COALESCE(
                    filings.effective_available_at_utc,
                    excluded.effective_available_at_utc
                ),
                availability_source = CASE
                    WHEN filings.availability_source = 'MISSING'
                         AND excluded.availability_source != 'MISSING'
                    THEN excluded.availability_source ELSE filings.availability_source
                END,
                xbrl_url = COALESCE(filings.xbrl_url, excluded.xbrl_url),
                pdf_url = COALESCE(filings.pdf_url, excluded.pdf_url),
                revision_remark = COALESCE(filings.revision_remark, excluded.revision_remark),
                raw_sha256 = COALESCE(filings.raw_sha256, excluded.raw_sha256)
            """,
            (
                pk,
                filing.seq_id,
                norm_sym,
                filing.company_name,
                filing.filing_category,
                filing.revision_type.value,
                scope.value,
                taxonomy.value,
                p_start,
                p_end,
                bm_date,
                rep_q,
                rounding,
                audited_int,
                optional_utc_iso(filing.broadcast_ts_utc, "broadcast_ts_utc"),
                optional_utc_iso(filing.revised_ts_utc, "revised_ts_utc"),
                optional_utc_iso(filing.creation_ts_utc, "creation_ts_utc"),
                optional_utc_iso(filing.effective_available_at_utc, "effective_available_at_utc"),
                filing.availability_source.value,
                filing.xbrl_url,
                filing.pdf_url,
                raw_sha,
                filing.revision_remark,
                1 if filing.is_legacy else 0,
                ingested_iso,
            ),
        )

        if parsed is None:
            return
        for fact in parsed.facts:
            num_val = require_finite_float(fact.numeric_value, f"xbrl_fact.{fact.tag}")
            dur_val = require_non_bool_int(fact.duration_days, f"xbrl_fact.{fact.tag}.duration")
            self._conn.execute(
                """
                INSERT OR IGNORE INTO xbrl_facts (
                    seq_id, tag, period_start, period_end, instant,
                    duration_days, unit, decimals, numeric_value, text_value
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    pk,
                    fact.tag,
                    opt_date_iso(fact.period_start) or "",
                    opt_date_iso(fact.period_end) or "",
                    opt_date_iso(fact.instant) or "",
                    dur_val,
                    fact.unit,
                    fact.decimals,
                    num_val,
                    fact.text_value,
                ),
            )
        if filing.xbrl_url is not None:
            safe_size = require_non_bool_int(byte_size, f"xbrl_archive.{pk}.byte_size")
            self._conn.execute(
                """
                INSERT INTO xbrl_archive_registry
                    (seq_id, xbrl_url, raw_sha256, byte_size, downloaded_at_utc)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(seq_id) DO UPDATE SET
                    byte_size = COALESCE(xbrl_archive_registry.byte_size, excluded.byte_size)
                """,
                (pk, filing.xbrl_url, parsed.raw_sha256, safe_size, ingested_iso),
            )
        self._record_isin_alias(
            symbol=norm_sym,
            isin=parsed.isin,
            source="xbrl",
            seen_iso=ingested_iso,
            authoritative_current=False,
        )

    def ingest_integrated_batch(
        self,
        batch: IntegratedFilingsBatch,
        *,
        ingested_at_utc: datetime,
        byte_size_by_seq_id: Mapping[str, int] | None = None,
        allow_missing_timestamp: bool = False,
    ) -> None:
        """Atomically persist filings, parsed XBRL facts, archive registry, and legacy rows."""
        norm_sym = normalize_nse_symbol(batch.symbol)
        ingested_iso = require_utc_iso(ingested_at_utc, "ingested_at_utc")
        sizes = byte_size_by_seq_id or {}
        self._write_tx()
        try:
            for filing in batch.filings:
                parsed = batch.parsed_xbrl_by_seq_id.get(filing.seq_id)
                self._insert_one_filing(
                    norm_sym=norm_sym,
                    filing=filing,
                    parsed=parsed,
                    byte_size=sizes.get(filing.seq_id),
                    ingested_iso=ingested_iso,
                    allow_missing_timestamp=allow_missing_timestamp,
                )
            for leg in batch.legacy_filings:
                self._insert_one_filing(
                    norm_sym=norm_sym,
                    filing=leg,
                    parsed=None,
                    byte_size=None,
                    ingested_iso=ingested_iso,
                    allow_missing_timestamp=allow_missing_timestamp,
                )
            self._conn.execute("COMMIT")
        except BaseException:
            self._safe_rollback()
            raise

    def upsert_announcements(
        self,
        records: Sequence[AnnouncementRecord],
        *,
        seen_at_utc: datetime,
    ) -> None:
        """Upsert corporate announcements and record observed (possibly stale) ISIN aliases."""
        seen_iso = require_utc_iso(seen_at_utc, "seen_at_utc")
        self._write_tx()
        try:
            for r in records:
                sym = normalize_nse_symbol(r.symbol)
                self._conn.execute(
                    """
                    INSERT INTO announcements (
                        seq_id, symbol, isin, company_name, desc, text,
                        announcement_ts_utc, exchange_diss_ts_utc, attachment_url, has_xbrl
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(seq_id) DO NOTHING
                    """,
                    (
                        r.seq_id,
                        sym,
                        r.isin,
                        r.company_name,
                        r.desc,
                        r.text,
                        optional_utc_iso(r.announcement_ts_utc, "announcement_ts_utc"),
                        optional_utc_iso(r.exchange_diss_ts_utc, "exchange_diss_ts_utc"),
                        r.attachment_url,
                        1 if r.has_xbrl else 0,
                    ),
                )
                self._record_isin_alias(
                    symbol=sym,
                    isin=r.isin,
                    source="announcements",
                    seen_iso=seen_iso,
                    authoritative_current=False,
                )
            self._conn.execute("COMMIT")
        except BaseException:
            self._safe_rollback()
            raise

    def upsert_board_meetings(
        self,
        records: Sequence[BoardMeetingRecord],
        *,
        seen_at_utc: datetime,
    ) -> None:
        """Upsert board meeting intimations (description retained in unambiguous SHA-256 key)."""
        seen_iso = require_utc_iso(seen_at_utc, "seen_at_utc")
        self._write_tx()
        try:
            for r in records:
                sym = normalize_nse_symbol(r.symbol)
                m_date = opt_date_iso(r.meeting_date)
                ann_iso = optional_utc_iso(r.announced_ts_utc, "announced_ts_utc")
                key = deterministic_key([sym, m_date, r.purpose, r.description, ann_iso])
                self._conn.execute(
                    """
                    INSERT OR IGNORE INTO board_meetings (
                        meeting_key, symbol, isin, company_name, meeting_date,
                        purpose, description, announced_ts_utc, attachment_url
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        key,
                        sym,
                        r.isin,
                        r.company_name,
                        m_date,
                        r.purpose,
                        r.description,
                        ann_iso,
                        r.attachment_url,
                    ),
                )
                self._record_isin_alias(
                    symbol=sym,
                    isin=r.isin,
                    source="board_meetings",
                    seen_iso=seen_iso,
                    authoritative_current=False,
                )
            self._conn.execute("COMMIT")
        except BaseException:
            self._safe_rollback()
            raise

    def upsert_event_calendar(
        self,
        records: Sequence[EventCalendarRecord],
        *,
        fetched_at_utc: datetime,
    ) -> None:
        """Upsert market-wide calendar snapshots (never used in dated PIT board-meeting queries)."""
        fetched_iso = require_utc_iso(fetched_at_utc, "fetched_at_utc")
        self._write_tx()
        try:
            for r in records:
                sym = normalize_nse_symbol(r.symbol)
                ev_date = opt_date_iso(r.event_date)
                key = deterministic_key([sym, ev_date, r.purpose, r.description])
                self._conn.execute(
                    """
                    INSERT OR IGNORE INTO event_calendar (
                        event_key, symbol, company_name, purpose, description,
                        event_date, fetched_at_utc
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (key, sym, r.company_name, r.purpose, r.description, ev_date, fetched_iso),
                )
            self._conn.execute("COMMIT")
        except BaseException:
            self._safe_rollback()
            raise

    def upsert_corporate_actions(self, records: Sequence[CorporateActionRecord]) -> None:
        """Upsert corporate actions validating finite numeric face_value."""
        self._write_tx()
        try:
            for r in records:
                sym = normalize_nse_symbol(r.symbol)
                ex_d = opt_date_iso(r.ex_date)
                rec_d = opt_date_iso(r.record_date)
                face_val = require_finite_float(r.face_value, "corporate_actions.face_value")
                b_iso = optional_utc_iso(r.broadcast_ts_utc, "broadcast_ts_utc")
                key = deterministic_key([sym, ex_d, rec_d, r.subject])
                self._conn.execute(
                    """
                    INSERT INTO corporate_actions (
                        action_key, symbol, isin, company_name, subject,
                        ex_date, record_date, face_value, broadcast_ts_utc
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(action_key) DO UPDATE SET
                        broadcast_ts_utc = COALESCE(
                            corporate_actions.broadcast_ts_utc,
                            excluded.broadcast_ts_utc
                        )
                    """,
                    (key, sym, r.isin, r.company_name, r.subject, ex_d, rec_d, face_val, b_iso),
                )
            self._conn.execute("COMMIT")
        except BaseException:
            self._safe_rollback()
            raise

    def upsert_shareholding(self, records: Sequence[ShareholdingRecord]) -> None:
        """Upsert quarterly shareholding pattern records."""
        self._write_tx()
        try:
            for r in records:
                sym = normalize_nse_symbol(r.symbol)
                self._conn.execute(
                    """
                    INSERT OR IGNORE INTO shareholding (
                        record_id, symbol, isin, period_end, promoter_pct, public_pct,
                        employee_trusts_pct, revised_data, broadcast_ts_utc, xbrl_url
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        r.record_id,
                        sym,
                        r.isin,
                        opt_date_iso(r.period_end),
                        require_finite_float(r.promoter_pct, "shareholding.promoter_pct"),
                        require_finite_float(r.public_pct, "shareholding.public_pct"),
                        require_finite_float(r.employee_trusts_pct, "shareholding.employee_trusts"),
                        1 if r.revised_data else 0,
                        optional_utc_iso(r.broadcast_ts_utc, "broadcast_ts_utc"),
                        r.xbrl_url,
                    ),
                )
            self._conn.execute("COMMIT")
        except BaseException:
            self._safe_rollback()
            raise

    def upsert_pledges(
        self,
        records: Sequence[PledgeRecord],
    ) -> tuple[int, int, tuple[str, ...]]:
        """Upsert pledge records resolving unique exact normalized_company_name matches."""
        self._write_tx()
        try:
            unique_map, ambiguous = self._build_name_lookup()
            written = 0
            unmatched = 0
            ambig_seen: set[str] = set()
            for r in records:
                norm_name = r.normalized_company_name or normalize_company_name(r.company_name)
                resolved_sym = normalize_nse_symbol(r.symbol) if r.symbol is not None else None
                symbol_source: str | None = "EXPLICIT" if resolved_sym is not None else None
                resolved_isin = r.isin
                if resolved_sym is None:
                    if norm_name in unique_map:
                        resolved_sym, sec_isin = unique_map[norm_name]
                        symbol_source = "NAME_BACKFILL"
                        resolved_isin = resolved_isin or sec_isin
                    else:
                        unmatched += 1
                        if norm_name in ambiguous:
                            ambig_seen.add(norm_name)
                shp_d = opt_date_iso(r.shp_date)
                b_iso = optional_utc_iso(r.broadcast_ts_utc, "broadcast_ts_utc")
                entity_key = resolved_sym if r.symbol is not None else r.isin
                key = deterministic_key([norm_name, r.company_name, entity_key, shp_d, b_iso])
                self._conn.execute(
                    """
                    INSERT INTO pledges (
                        pledge_key, symbol, symbol_source, isin, company_name,
                        normalized_company_name, shp_date, broadcast_ts_utc,
                        tot_issued_shares, tot_promoter_holding, perc_promoter_holding,
                        perc_promoter_shares_pledged, num_shares_pledged,
                        perc_total_shares_pledged
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(pledge_key) DO UPDATE SET
                        symbol = CASE
                            WHEN excluded.symbol_source = 'EXPLICIT' THEN excluded.symbol
                            ELSE COALESCE(pledges.symbol, excluded.symbol)
                        END,
                        symbol_source = CASE
                            WHEN excluded.symbol_source = 'EXPLICIT' THEN 'EXPLICIT'
                            ELSE COALESCE(pledges.symbol_source, excluded.symbol_source)
                        END,
                        isin = COALESCE(pledges.isin, excluded.isin)
                    """,
                    (
                        key,
                        resolved_sym,
                        symbol_source,
                        resolved_isin,
                        r.company_name,
                        norm_name,
                        shp_d,
                        b_iso,
                        require_non_bool_int(r.tot_issued_shares, "pledges.tot_issued_shares"),
                        require_non_bool_int(r.tot_promoter_holding, "pledges.tot_promoter"),
                        require_finite_float(r.perc_promoter_holding, "pledges.perc_promoter"),
                        require_finite_float(
                            r.perc_promoter_shares_pledged,
                            "pledges.perc_promoter_shares_pledged",
                        ),
                        require_non_bool_int(r.num_shares_pledged, "pledges.num_shares_pledged"),
                        require_finite_float(
                            r.perc_total_shares_pledged,
                            "pledges.perc_total_shares_pledged",
                        ),
                    ),
                )
                written += 1
            self._conn.execute("COMMIT")
            return written, unmatched, tuple(sorted(ambig_seen))
        except BaseException:
            self._safe_rollback()
            raise

    def upsert_sast(self, records: Sequence[SastRecord]) -> None:
        """Upsert SAST Reg 29 disclosures."""
        self._write_tx()
        try:
            for r in records:
                sym = normalize_nse_symbol(r.symbol)
                self._conn.execute(
                    """
                    INSERT OR IGNORE INTO sast_filings (
                        application_no, symbol, acquirer_name, promoter_type,
                        acq_sale_type, acquisition_mode, reg_type,
                        shares_acquired, shares_sold, pct_acquired, pct_sold, pct_after,
                        reported_ts_utc
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        r.application_no,
                        sym,
                        r.acquirer_name,
                        r.promoter_type,
                        r.acq_sale_type,
                        r.acquisition_mode,
                        r.reg_type,
                        require_finite_float(r.shares_acquired, "sast.shares_acquired"),
                        require_finite_float(r.shares_sold, "sast.shares_sold"),
                        require_finite_float(r.pct_acquired, "sast.pct_acquired"),
                        require_finite_float(r.pct_sold, "sast.pct_sold"),
                        require_finite_float(r.pct_after, "sast.pct_after"),
                        optional_utc_iso(r.reported_ts_utc, "reported_ts_utc"),
                    ),
                )
            self._conn.execute("COMMIT")
        except BaseException:
            self._safe_rollback()
            raise

    def upsert_pit_insiders(self, records: Sequence[PitInsiderRecord]) -> None:
        """Upsert PIT insider disclosures."""
        self._write_tx()
        try:
            for r in records:
                sym = normalize_nse_symbol(r.symbol)
                self._conn.execute(
                    """
                    INSERT OR IGNORE INTO pit_insiders (
                        did, symbol, acquirer_name, person_category, transaction_type,
                        normalized_side, normalized_qty, normalized_value_inr,
                        acq_from_date, acq_to_date, reported_ts_utc, xbrl_url
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        r.did,
                        sym,
                        r.acquirer_name,
                        r.person_category,
                        r.transaction_type,
                        r.normalized_side,
                        require_finite_float(r.normalized_qty, "pit.normalized_qty"),
                        require_finite_float(r.normalized_value_inr, "pit.normalized_value_inr"),
                        opt_date_iso(r.acq_from_date),
                        opt_date_iso(r.acq_to_date),
                        optional_utc_iso(r.reported_ts_utc, "reported_ts_utc"),
                        r.xbrl_url,
                    ),
                )
            self._conn.execute("COMMIT")
        except BaseException:
            self._safe_rollback()
            raise

    def query_as_of(
        self,
        symbol: str,
        as_of_utc: datetime,
        *,
        consolidation_scope: ConsolidationScope = ConsolidationScope.CONSOLIDATED,
        include_legacy: bool = True,
    ) -> AsOfSnapshot:
        """Return a zero-lookahead WAL snapshot (BEGIN DEFERRED) strictly <= as_of_utc."""
        norm_sym = normalize_nse_symbol(symbol)
        as_of_iso = require_utc_iso(as_of_utc, "as_of_utc")
        self._read_tx()
        try:
            snap = AsOfSnapshot(
                symbol=norm_sym,
                as_of_utc=as_of_utc,
                consolidation_scope=consolidation_scope,
                security=select_security(self._conn, norm_sym),
                filings=select_as_of_filings(
                    self._conn,
                    symbol=norm_sym,
                    as_of_iso=as_of_iso,
                    consolidation_scope=consolidation_scope,
                    include_legacy=include_legacy,
                ),
                latest_pledge=select_latest_pledge(
                    self._conn,
                    symbol=norm_sym,
                    as_of_iso=as_of_iso,
                ),
                latest_shareholding=select_latest_shareholding(
                    self._conn,
                    symbol=norm_sym,
                    as_of_iso=as_of_iso,
                ),
                announcements=select_announcements(
                    self._conn,
                    symbol=norm_sym,
                    as_of_iso=as_of_iso,
                ),
                board_meetings=select_board_meetings(
                    self._conn,
                    symbol=norm_sym,
                    as_of_iso=as_of_iso,
                ),
                corporate_actions=select_corporate_actions(
                    self._conn,
                    symbol=norm_sym,
                    as_of_iso=as_of_iso,
                ),
                sast_filings=select_sast_filings(
                    self._conn,
                    symbol=norm_sym,
                    as_of_iso=as_of_iso,
                ),
                pit_insiders=select_pit_insiders(
                    self._conn,
                    symbol=norm_sym,
                    as_of_iso=as_of_iso,
                ),
            )
            self._conn.execute("COMMIT")
            return snap
        except BaseException:
            self._safe_rollback()
            raise

    def list_archived_seq_ids(self, symbol: str | None = None) -> frozenset[str]:
        """Return archived XBRL seq_ids (optionally filtered to one normalized symbol)."""
        if symbol is None:
            rows = self._conn.execute("SELECT seq_id FROM xbrl_archive_registry").fetchall()
        else:
            norm_sym = normalize_nse_symbol(symbol)
            rows = self._conn.execute(
                """
                SELECT r.seq_id
                FROM xbrl_archive_registry r
                JOIN filings f ON f.seq_id = r.seq_id
                WHERE f.symbol = ?
                """,
                (norm_sym,),
            ).fetchall()
        return frozenset(str(r[0]) for r in rows)

    def get_archived_byte_size(self, seq_id: str) -> int | None:
        """Return stored archive byte_size for seq_id if recorded."""
        row = self._conn.execute(
            "SELECT byte_size FROM xbrl_archive_registry WHERE seq_id = ?",
            (seq_id,),
        ).fetchone()
        if row is None or row[0] is None:
            return None
        return int(row[0])

    def get_prior_pledge(self, symbol: str, *, as_of_utc: datetime) -> PledgeRecord | None:
        """Return the second-most-recent pledge snapshot strictly <= as_of_utc."""
        norm_sym = normalize_nse_symbol(symbol)
        as_of_iso = require_utc_iso(as_of_utc, "as_of_utc")
        self._read_tx()
        try:
            prior = select_prior_pledge(self._conn, symbol=norm_sym, as_of_iso=as_of_iso)
            self._conn.execute("COMMIT")
            return prior
        except BaseException:
            self._safe_rollback()
            raise

    def count_recent_revisions(
        self,
        symbol: str,
        *,
        as_of_utc: datetime,
        lookback_days: int = 180,
        consolidation_scope: ConsolidationScope | None = None,
    ) -> int:
        """Count financial REVISION filings in [as_of_utc - lookback_days, as_of_utc]."""
        if isinstance(lookback_days, bool) or lookback_days <= 0:
            raise PitStoreValidationError(
                f"lookback_days must be positive int, got {lookback_days!r}"
            )
        norm_sym = normalize_nse_symbol(symbol)
        as_of_iso = require_utc_iso(as_of_utc, "as_of_utc")
        start_iso = require_utc_iso(as_of_utc - timedelta(days=lookback_days), "start_utc")
        self._read_tx()
        try:
            count = select_recent_revision_count(
                self._conn,
                symbol=norm_sym,
                start_iso=start_iso,
                as_of_iso=as_of_iso,
                consolidation_scope=consolidation_scope,
            )
            self._conn.execute("COMMIT")
            return count
        except BaseException:
            self._safe_rollback()
            raise

    def get_filing_history(
        self,
        symbol: str,
        period_end: date,
        *,
        consolidation_scope: ConsolidationScope = ConsolidationScope.CONSOLIDATED,
    ) -> tuple[StoredFiling, ...]:
        """Return all stored financial revisions chronologically for one symbol/period/scope."""
        norm_sym = normalize_nse_symbol(symbol)
        self._read_tx()
        try:
            hist = select_filing_history(
                self._conn,
                symbol=norm_sym,
                period_end=period_end,
                consolidation_scope=consolidation_scope,
            )
            self._conn.execute("COMMIT")
            return hist
        except BaseException:
            self._safe_rollback()
            raise

    def get_isin_aliases(self, symbol: str) -> tuple[IsinAliasRecord, ...]:
        """Return observed ISIN alias history for a symbol."""
        norm_sym = normalize_nse_symbol(symbol)
        return select_isin_aliases(self._conn, symbol=norm_sym)

    def list_upcoming_board_meetings(
        self,
        symbols: Sequence[str],
        *,
        as_of_utc: datetime,
        window_end: date,
    ) -> tuple[BoardMeetingRecord, ...]:
        """Return board meetings announced <= as_of_utc inside [as_of_ist_date, window_end]."""
        as_of_iso = require_utc_iso(as_of_utc, "as_of_utc")
        as_of_ist_date = as_of_utc.astimezone(IST).date()
        norm_syms = tuple(normalize_nse_symbol(s) for s in symbols)
        self._read_tx()
        try:
            rows = select_upcoming_board_meetings(
                self._conn,
                symbols=norm_syms,
                as_of_iso=as_of_iso,
                as_of_ist_date=as_of_ist_date,
                window_end=window_end,
            )
            self._conn.execute("COMMIT")
            return rows
        except BaseException:
            self._safe_rollback()
            raise

    def list_financial_filings(
        self,
        symbols: Sequence[str],
        *,
        start_utc: datetime,
        end_utc: datetime,
    ) -> tuple[StoredFiling, ...]:
        """Return stored financial filings with availability timestamps in [start_utc, end_utc]."""
        start_iso = require_utc_iso(start_utc, "start_utc")
        end_iso = require_utc_iso(end_utc, "end_utc")
        if start_iso > end_iso:
            raise PitStoreValidationError("start_utc must be <= end_utc")
        norm_syms = tuple(dict.fromkeys(normalize_nse_symbol(s) for s in symbols))
        if not norm_syms:
            return ()
        self._read_tx()
        try:
            rows = select_financial_filings_in_window(
                self._conn,
                symbols=norm_syms,
                start_iso=start_iso,
                end_iso=end_iso,
            )
            self._conn.execute("COMMIT")
            return rows
        except BaseException:
            self._safe_rollback()
            raise

"""Idempotent bitemporal sqlite3 WAL schema, PRAGMAs, and strict storage validators."""

from __future__ import annotations

import hashlib
import json
import math
import os
import sqlite3
from collections.abc import Sequence
from datetime import UTC, date, datetime
from pathlib import Path

from catalyst_terminal.nse_client.contracts import format_utc_iso

SCHEMA_VERSION = "1"


class PitStoreError(Exception):
    """Base error for Catalyst-Terminal Point-in-Time store."""


class PitStoreValidationError(PitStoreError):
    """Raised on invalid paths, naive timestamps, missing availability, or bad numeric values."""


class PitStoreSchemaError(PitStoreError):
    """Raised when an existing database has an incompatible future or corrupt schema version."""


STORE_BACKEND_ERRORS: tuple[type[BaseException], ...] = (PitStoreError, sqlite3.Error)


def _is_link_or_junction(path: Path) -> bool:
    return path.is_symlink() or path.is_junction()


def validate_db_path(raw_path: Path | str) -> tuple[str, bool]:
    """Validate SQLite target path (':memory:' or symlink-free file path)."""
    raw_str = str(raw_path)
    if raw_str == ":memory:":
        return ":memory:", True
    if not raw_str or raw_str != raw_str.strip() or raw_str in {".", ".."}:
        raise PitStoreValidationError(f"Invalid SQLite database path: {raw_path!r}")
    path = Path(raw_str) if isinstance(raw_path, str) else raw_path
    if not path.parts or path.name in {"", ".", ".."}:
        raise PitStoreValidationError(f"Invalid SQLite database path: {raw_path!r}")
    abs_path = Path(os.path.abspath(path))
    for candidate in (abs_path, *abs_path.parents):
        if _is_link_or_junction(candidate):
            raise PitStoreValidationError(f"Refusing symlink DB path or ancestor: {candidate}")
    for sidecar_suffix in ("-wal", "-shm", "-journal"):
        sidecar = Path(f"{abs_path}{sidecar_suffix}")
        if _is_link_or_junction(sidecar):
            raise PitStoreValidationError(f"Refusing symlink DB sidecar: {sidecar}")
    if path.exists() and path.is_dir():
        raise PitStoreValidationError(f"SQLite path points to a directory: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    return str(path), False


def require_utc_iso(dt: datetime, field_name: str) -> str:
    """Require timezone-aware datetime and format as canonical UTC ISO-8601 string."""
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise PitStoreValidationError(
            f"{field_name} must be timezone-aware datetime, got naive {dt!r}"
        )
    formatted = format_utc_iso(dt.astimezone(UTC))
    if formatted is None:
        raise PitStoreValidationError(f"Could not format UTC timestamp for {field_name}")
    return formatted


def optional_utc_iso(dt: datetime | None, field_name: str) -> str | None:
    """Format an optional timezone-aware datetime as canonical UTC ISO-8601."""
    if dt is None:
        return None
    return require_utc_iso(dt, field_name)


def opt_date_iso(val: date | None) -> str | None:
    """Format an optional date as YYYY-MM-DD."""
    return val.isoformat() if val is not None else None


def require_finite_float(val: float | int | None, field_name: str) -> float | None:
    """Reject bool, NaN, and Inf across all persisted numeric REAL columns."""
    if val is None:
        return None
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise PitStoreValidationError(f"{field_name} must be finite float/int, got {val!r}")
    num = float(val)
    if not math.isfinite(num):
        raise PitStoreValidationError(f"{field_name} must be finite, got {val!r}")
    return num


def require_non_bool_int(val: int | None, field_name: str) -> int | None:
    """Reject bool masquerading as int across all persisted INTEGER columns."""
    if val is None:
        return None
    if isinstance(val, bool) or not isinstance(val, int):
        raise PitStoreValidationError(f"{field_name} must be int, got {val!r}")
    return val


def deterministic_key(parts: Sequence[str | None]) -> str:
    """Build unambiguous SHA-256 primary key using compact JSON array encoding."""
    encoded = json.dumps(list(parts), separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


_DDL_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS schema_meta (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS securities (
        symbol TEXT PRIMARY KEY,
        company_name TEXT NOT NULL,
        normalized_company_name TEXT NOT NULL,
        industry TEXT,
        series TEXT,
        current_isin TEXT,
        index_names TEXT NOT NULL DEFAULT '',
        updated_at_utc TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS isin_aliases (
        symbol TEXT NOT NULL,
        isin TEXT NOT NULL,
        is_current INTEGER NOT NULL,
        source TEXT NOT NULL,
        first_seen_utc TEXT NOT NULL,
        last_seen_utc TEXT NOT NULL,
        PRIMARY KEY (symbol, isin)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS filings (
        seq_id TEXT PRIMARY KEY,
        raw_seq_id TEXT NOT NULL,
        symbol TEXT NOT NULL,
        company_name TEXT NOT NULL,
        filing_category TEXT NOT NULL,
        revision_type TEXT NOT NULL,
        consolidation_scope TEXT NOT NULL,
        taxonomy TEXT NOT NULL,
        period_start TEXT,
        period_end TEXT,
        board_meeting_approval_date TEXT,
        reporting_quarter TEXT,
        level_of_rounding TEXT,
        audited INTEGER,
        broadcast_ts_utc TEXT,
        revised_ts_utc TEXT,
        creation_ts_utc TEXT,
        effective_available_at_utc TEXT,
        availability_source TEXT NOT NULL,
        xbrl_url TEXT,
        pdf_url TEXT,
        raw_sha256 TEXT,
        revision_remark TEXT,
        is_legacy INTEGER NOT NULL,
        ingested_at_utc TEXT NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_filings_lookup
    ON filings (
        symbol, filing_category, consolidation_scope, period_end, effective_available_at_utc
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_filings_avail
    ON filings (symbol, effective_available_at_utc)
    """,
    """
    CREATE TABLE IF NOT EXISTS xbrl_facts (
        seq_id TEXT NOT NULL,
        tag TEXT NOT NULL,
        period_start TEXT NOT NULL DEFAULT '',
        period_end TEXT NOT NULL DEFAULT '',
        instant TEXT NOT NULL DEFAULT '',
        duration_days INTEGER,
        unit TEXT NOT NULL,
        decimals TEXT,
        numeric_value REAL,
        text_value TEXT,
        PRIMARY KEY (seq_id, tag, period_start, period_end, instant),
        FOREIGN KEY (seq_id) REFERENCES filings(seq_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS xbrl_archive_registry (
        seq_id TEXT PRIMARY KEY,
        xbrl_url TEXT NOT NULL,
        raw_sha256 TEXT NOT NULL,
        byte_size INTEGER,
        downloaded_at_utc TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS announcements (
        seq_id TEXT PRIMARY KEY,
        symbol TEXT NOT NULL,
        isin TEXT,
        company_name TEXT NOT NULL,
        desc TEXT NOT NULL,
        text TEXT NOT NULL,
        announcement_ts_utc TEXT,
        exchange_diss_ts_utc TEXT,
        attachment_url TEXT,
        has_xbrl INTEGER NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS board_meetings (
        meeting_key TEXT PRIMARY KEY,
        symbol TEXT NOT NULL,
        isin TEXT,
        company_name TEXT NOT NULL,
        meeting_date TEXT,
        purpose TEXT NOT NULL,
        description TEXT NOT NULL,
        announced_ts_utc TEXT,
        attachment_url TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS event_calendar (
        event_key TEXT PRIMARY KEY,
        symbol TEXT NOT NULL,
        company_name TEXT NOT NULL,
        purpose TEXT NOT NULL,
        description TEXT NOT NULL,
        event_date TEXT,
        fetched_at_utc TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS corporate_actions (
        action_key TEXT PRIMARY KEY,
        symbol TEXT NOT NULL,
        isin TEXT,
        company_name TEXT NOT NULL,
        subject TEXT NOT NULL,
        ex_date TEXT,
        record_date TEXT,
        face_value REAL,
        broadcast_ts_utc TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS shareholding (
        record_id TEXT PRIMARY KEY,
        symbol TEXT NOT NULL,
        isin TEXT,
        period_end TEXT,
        promoter_pct REAL,
        public_pct REAL,
        employee_trusts_pct REAL,
        revised_data INTEGER NOT NULL,
        broadcast_ts_utc TEXT,
        xbrl_url TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS pledges (
        pledge_key TEXT PRIMARY KEY,
        symbol TEXT,
        symbol_source TEXT,
        isin TEXT,
        company_name TEXT NOT NULL,
        normalized_company_name TEXT NOT NULL,
        shp_date TEXT,
        broadcast_ts_utc TEXT,
        tot_issued_shares INTEGER,
        tot_promoter_holding INTEGER,
        perc_promoter_holding REAL,
        perc_promoter_shares_pledged REAL,
        num_shares_pledged INTEGER,
        perc_total_shares_pledged REAL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_pledges_lookup
    ON pledges (symbol, broadcast_ts_utc, shp_date)
    """,
    """
    CREATE TABLE IF NOT EXISTS sast_filings (
        application_no TEXT PRIMARY KEY,
        symbol TEXT NOT NULL,
        acquirer_name TEXT NOT NULL,
        promoter_type TEXT NOT NULL,
        acq_sale_type TEXT NOT NULL,
        acquisition_mode TEXT NOT NULL,
        reg_type TEXT NOT NULL,
        shares_acquired REAL,
        shares_sold REAL,
        pct_acquired REAL,
        pct_sold REAL,
        pct_after REAL,
        reported_ts_utc TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS pit_insiders (
        did TEXT PRIMARY KEY,
        symbol TEXT NOT NULL,
        acquirer_name TEXT NOT NULL,
        person_category TEXT NOT NULL,
        transaction_type TEXT NOT NULL,
        normalized_side TEXT NOT NULL,
        normalized_qty REAL,
        normalized_value_inr REAL,
        acq_from_date TEXT,
        acq_to_date TEXT,
        reported_ts_utc TEXT,
        xbrl_url TEXT
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_announcements_lookup
    ON announcements (symbol, COALESCE(exchange_diss_ts_utc, announcement_ts_utc), seq_id)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_board_meetings_lookup
    ON board_meetings (symbol, announced_ts_utc, meeting_date)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_corporate_actions_lookup
    ON corporate_actions (symbol, broadcast_ts_utc, ex_date)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_shareholding_lookup
    ON shareholding (symbol, broadcast_ts_utc, period_end, record_id)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_sast_lookup
    ON sast_filings (symbol, reported_ts_utc, application_no)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_pit_insiders_lookup
    ON pit_insiders (symbol, reported_ts_utc, did)
    """,
)


def _ensure_additive_columns(conn: sqlite3.Connection) -> None:
    """Idempotently add V1.3 non-breaking columns to existing V1 databases."""
    additions: tuple[tuple[str, str, str], ...] = (
        ("pledges", "symbol_source", "TEXT"),
        ("sast_filings", "pct_sold", "REAL"),
    )
    for table, col, col_type in additions:
        cols = {str(r[1]) for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        if col not in cols:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {col_type}")


def initialize_schema(conn: sqlite3.Connection, *, is_memory: bool) -> str:
    """Configure WAL/FK PRAGMAs, run idempotent DDL, and validate schema_version."""
    conn.execute("PRAGMA foreign_keys=ON;")
    conn.execute("PRAGMA busy_timeout=5000;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    journal_mode = "memory"
    if not is_memory:
        row = conn.execute("PRAGMA journal_mode=WAL;").fetchone()
        journal_mode = str(row[0]) if row is not None else "unknown"

    conn.execute("BEGIN IMMEDIATE")
    try:
        for ddl in _DDL_STATEMENTS:
            conn.execute(ddl)
        _ensure_additive_columns(conn)
        existing = conn.execute(
            "SELECT value FROM schema_meta WHERE key = ?",
            ("schema_version",),
        ).fetchone()
        if existing is None:
            conn.execute(
                "INSERT INTO schema_meta (key, value) VALUES (?, ?)",
                ("schema_version", SCHEMA_VERSION),
            )
        else:
            stored_ver = str(existing[0])
            try:
                stored_num = int(stored_ver)
            except ValueError as exc:
                raise PitStoreSchemaError(f"Corrupt schema_version: {stored_ver!r}") from exc
            if stored_num > int(SCHEMA_VERSION):
                raise PitStoreSchemaError(
                    f"Database schema_version {stored_ver} is newer than supported {SCHEMA_VERSION}"
                )
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    return journal_mode

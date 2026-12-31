"""Typed contracts for catalyst_terminal.watchlist_overlay."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from enum import StrEnum

from catalyst_terminal.forensics_engine.contracts import CompanyForensicReport


class OverlayError(Exception):
    """Base error for Catalyst-Terminal watchlist overlay and sync."""


class OverlayValidationError(OverlayError):
    """Raised when watchlist paths, CSV rows, filenames, or manifest options are invalid."""


class SyncStatus(StrEnum):
    """Per-symbol sync outcome isolating partial and core failures cleanly."""

    OK = "OK"
    PARTIAL_ERROR = "PARTIAL_ERROR"
    SYNC_ERROR = "SYNC_ERROR"


@dataclass(frozen=True, slots=True)
class ForgeWatchlistSnapshot:
    """Active holdings reconstructed read-only from Forge-Terminal text CSV logs."""

    symbols: tuple[str, ...]
    source_files: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class SymbolSyncResult:
    """Outcome of syncing one symbol sequentially into PitStore."""

    symbol: str
    status: SyncStatus
    filings_count: int = 0
    xbrl_parsed_count: int = 0
    warnings: tuple[str, ...] = ()
    error: str | None = None


@dataclass(frozen=True, slots=True)
class CohortSyncSummary:
    """Batch summary of a sequential cohort sync run."""

    synced_at_utc: datetime
    index_key: str | None
    securities_upserted: int
    pledges_upserted: int
    pledges_unmatched: int
    batch_warnings: tuple[str, ...]
    results: tuple[SymbolSyncResult, ...]


@dataclass(frozen=True, slots=True)
class CohortRiskRow:
    """Single ranked cohort holding paired with flag counts and nearest event date."""

    report: CompanyForensicReport
    company_name: str
    current_isin: str | None
    risk_count: int
    watch_count: int
    info_count: int
    nearest_board_meeting: date | None
    nearest_board_meeting_days: int | None
    sync_status: SyncStatus | None = None


@dataclass(frozen=True, slots=True)
class OverlayReport:
    """Complete deterministically ranked risk overlay across a watchlist cohort."""

    cohort_name: str
    as_of_utc: datetime
    rows: tuple[CohortRiskRow, ...]
    sync_summary: CohortSyncSummary | None = None


@dataclass(frozen=True, slots=True)
class TriageItem:
    """Flagged RISK/WATCH candidate queued for interactive Bigdata.com deep research."""

    symbol: str
    company_name: str
    current_isin: str | None
    sector_regime: str
    risk_codes: tuple[str, ...]
    watch_codes: tuple[str, ...]
    nearest_board_meeting: date | None
    suggested_skills: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class TriageManifest:
    """Offline handoff manifest strictly restricted to RISK/WATCH-flagged names."""

    cohort_name: str
    as_of_utc: datetime
    total_scanned: int
    items: tuple[TriageItem, ...]

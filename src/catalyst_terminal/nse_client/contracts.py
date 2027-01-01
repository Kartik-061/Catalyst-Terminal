"""Typed contracts, symbol/URL validators, and locale-independent IST->UTC parsers."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta, timezone
from enum import StrEnum
from typing import Literal
from urllib.parse import unquote, urlparse

IST = timezone(timedelta(hours=5, minutes=30), name="IST")
MAX_XBRL_BYTES = 10_485_760  # 10 MB hard cap before XML parsing
MAX_TEXT_BYTES = 16 * 1024 * 1024  # 16 MB hard cap for JSON/CSV text responses
DEFAULT_JSON_TTL_SECONDS = 6 * 3600
DEFAULT_INDEX_CSV_TTL_SECONDS = 24 * 3600
DEFAULT_MAX_PAGES = 20
DEFAULT_PAGE_SIZE = 50
ALLOWED_ARCHIVE_HOSTS: frozenset[str] = frozenset(
    {"nsearchives.nseindia.in", "nsearchives.nseindia.com"}
)

_NSE_SYMBOL_RE = re.compile(r"^[A-Z0-9&-]{1,20}$")
_NULL_SENTINELS: frozenset[str] = frozenset({"", "-", "na", "n/a", "null", "none"})
_COMPANY_SUFFIXES: tuple[str, ...] = (
    "PRIVATE LIMITED",
    "PVT LTD",
    "LIMITED",
    "LTD",
    "INCORPORATED",
    "INC",
    "COMPANY",
    "CO",
)

_MONTH_LOOKUP: dict[str, int] = {
    "JAN": 1,
    "FEB": 2,
    "MAR": 3,
    "APR": 4,
    "MAY": 5,
    "JUN": 6,
    "JUL": 7,
    "AUG": 8,
    "SEP": 9,
    "SEPT": 9,
    "OCT": 10,
    "NOV": 11,
    "DEC": 12,
}

_DMY_MON_RE = re.compile(
    r"^(\d{1,2})[-\s]([A-Za-z]{3,4})[-\s](\d{4})(?:\s+(\d{1,2}):(\d{2})(?::(\d{2}))?)?$"
)
_YMD_RE = re.compile(
    r"^(\d{4})-(\d{1,2})-(\d{1,2})(?:\s+(\d{1,2}):(\d{2})(?::(\d{2}))?)?$"
)
_DMY_NUM_RE = re.compile(
    r"^(\d{1,2})-(\d{1,2})-(\d{4})(?:\s+(\d{1,2}):(\d{2})(?::(\d{2}))?)?$"
)


class NseClientError(Exception):
    """Base error for Catalyst-Terminal NSE disclosures client."""


class NseValidationError(NseClientError):
    """Raised when inputs, URLs, cache paths, or config values violate safety rules."""


class ExternalPayloadError(NseClientError):
    """Raised when an upstream JSON, CSV, timestamp, or XML payload is malformed."""


class NseFetchError(NseClientError):
    """Raised when upstream HTTP retrieval fails or exceeds safety bounds."""


class AvailabilitySource(StrEnum):
    """Origin of effective_available_at_utc on a filing row."""

    BROADCAST = "BROADCAST"
    REVISED = "REVISED"
    CREATION = "CREATION"
    MISSING = "MISSING"


class FilingTaxonomy(StrEnum):
    """Detected NSE XBRL reporting taxonomy."""

    INDAS = "INDAS"
    BANKING = "BANKING"
    NBFC = "NBFC"
    INSURANCE = "INSURANCE"
    GOVERNANCE = "GOVERNANCE"
    OTHER = "OTHER"


class ConsolidationScope(StrEnum):
    """Reporting entity scope."""

    CONSOLIDATED = "CONSOLIDATED"
    STANDALONE = "STANDALONE"
    UNKNOWN = "UNKNOWN"


class FilingRevisionType(StrEnum):
    """Revision status of a filing record."""

    ORIGINAL = "ORIGINAL"
    REVISION = "REVISION"
    NEW = "NEW"
    LEGACY = "LEGACY"
    UNKNOWN = "UNKNOWN"


def normalize_company_name(raw: str) -> str:
    """Normalize company legal names for cross-endpoint bulk pledge matching."""
    cleaned = raw.upper().replace("&", " AND ")
    cleaned = re.sub(r"[^A-Z0-9\s]+", " ", cleaned)
    tokens = cleaned.split()
    if len(tokens) > 1 and tokens[0] == "THE":
        tokens = tokens[1:]
    joined = " ".join(tokens)
    for suffix in _COMPANY_SUFFIXES:
        token = f" {suffix}"
        if joined.endswith(token):
            joined = joined[: -len(token)].strip()
            break
    return joined


def normalize_nse_symbol(raw: str) -> str:
    """Normalize and validate an NSE equity ticker for safe URL construction."""
    cleaned = raw.strip().upper()
    if cleaned.endswith(".NS"):
        cleaned = cleaned[:-3]
    elif cleaned.endswith("-EQ"):
        cleaned = cleaned[:-3]
    if (
        not cleaned
        or cleaned.endswith((".NS", "-EQ"))
        or not _NSE_SYMBOL_RE.fullmatch(cleaned)
    ):
        raise NseValidationError(f"Invalid NSE symbol: {raw!r}")
    return cleaned


def validate_nsearchives_url(raw_url: str) -> str:
    """Validate an HTTPS nsearchives.nseindia.{in,com} archive URL (.xml, .pdf, .csv)."""
    if not raw_url or raw_url != raw_url.strip():
        raise NseValidationError(f"Invalid archive URL: {raw_url!r}")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw_url):
        raise NseValidationError(f"Control character in archive URL: {raw_url!r}")
    parsed = urlparse(raw_url)
    if parsed.scheme != "https":
        raise NseValidationError(f"Archive URL must use HTTPS: {raw_url!r}")
    if parsed.username is not None or parsed.password is not None:
        raise NseValidationError(f"Archive URL must not contain userinfo: {raw_url!r}")
    if parsed.fragment:
        raise NseValidationError(f"Archive URL must not contain a fragment: {raw_url!r}")
    host = (parsed.hostname or "").lower()
    if host not in ALLOWED_ARCHIVE_HOSTS:
        raise NseValidationError(f"Archive URL host outside allowlist: {host!r}")
    if parsed.port is not None and parsed.port != 443:
        raise NseValidationError(f"Archive URL port must be 443: {raw_url!r}")
    segments = parsed.path.split("/")
    for seg in segments:
        decoded = unquote(seg)
        if decoded in {".", ".."} or "/" in decoded or "\\" in decoded:
            raise NseValidationError(f"Archive URL contains unsafe path segment: {raw_url!r}")
    tail = unquote(segments[-1]).strip().lower() if segments else ""
    if tail in {"", "-", "null", "none", "na", "n/a"}:
        raise NseValidationError(f"Archive URL points to null/empty resource: {raw_url!r}")
    return raw_url


def _parse_ist_components(raw: str, *, date_only_eod: bool) -> datetime:
    dmy_mon = _DMY_MON_RE.fullmatch(raw)
    if dmy_mon is not None:
        day_s, mon_s, year_s, hr_s, mn_s, sc_s = dmy_mon.groups()
        month = _MONTH_LOOKUP.get(mon_s.upper())
        if month is None:
            raise ExternalPayloadError(f"Unrecognized month token in NSE timestamp: {raw!r}")
        year, day = int(year_s), int(day_s)
    else:
        ymd = _YMD_RE.fullmatch(raw)
        if ymd is not None:
            year_s, mon_s, day_s, hr_s, mn_s, sc_s = ymd.groups()
            year, month, day = int(year_s), int(mon_s), int(day_s)
        else:
            dmy_num = _DMY_NUM_RE.fullmatch(raw)
            if dmy_num is None:
                raise ExternalPayloadError(f"Unrecognized NSE timestamp format: {raw!r}")
            day_s, mon_s, year_s, hr_s, mn_s, sc_s = dmy_num.groups()
            year, month, day = int(year_s), int(mon_s), int(day_s)

    if hr_s is None:
        hour, minute, second = (23, 59, 59) if date_only_eod else (0, 0, 0)
    else:
        hour = int(hr_s)
        minute = int(mn_s)
        second = int(sc_s) if sc_s is not None else 0

    try:
        return datetime(year, month, day, hour, minute, second, tzinfo=IST)
    except ValueError as exc:
        raise ExternalPayloadError(f"Invalid calendar date/time in NSE timestamp: {raw!r}") from exc


def parse_nse_timestamp_to_utc(
    raw: str | None,
    *,
    date_only_eod: bool = False,
) -> datetime | None:
    """Parse mixed-case NSE IST timestamp strings into timezone-aware UTC (locale-independent)."""
    if raw is None:
        return None
    cleaned = raw.strip()
    if cleaned.lower() in _NULL_SENTINELS:
        return None
    return _parse_ist_components(cleaned, date_only_eod=date_only_eod).astimezone(UTC)


def parse_nse_date(raw: str | None) -> date | None:
    """Parse mixed-case NSE date strings into a calendar date (locale-independent)."""
    if raw is None:
        return None
    cleaned = raw.strip()
    if cleaned.lower() in _NULL_SENTINELS:
        return None
    return _parse_ist_components(cleaned, date_only_eod=False).date()


def format_utc_iso(dt: datetime | None) -> str | None:
    """Format a timezone-aware datetime as canonical UTC ISO-8601 (YYYY-MM-DDTHH:MM:SSZ)."""
    if dt is None:
        return None
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise NseValidationError(f"Expected timezone-aware datetime, got {dt!r}")
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def resolve_filing_availability_utc(
    broadcast_raw: str | None,
    revised_raw: str | None,
    creation_raw: str | None,
) -> tuple[datetime | None, AvailabilitySource]:
    """Resolve effective filing availability using broadcast -> revised -> creation precedence."""
    b_ts = parse_nse_timestamp_to_utc(broadcast_raw)
    if b_ts is not None:
        return b_ts, AvailabilitySource.BROADCAST
    r_ts = parse_nse_timestamp_to_utc(revised_raw)
    if r_ts is not None:
        return r_ts, AvailabilitySource.REVISED
    c_ts = parse_nse_timestamp_to_utc(creation_raw)
    if c_ts is not None:
        return c_ts, AvailabilitySource.CREATION
    return None, AvailabilitySource.MISSING


@dataclass(frozen=True, slots=True)
class FilingMetadata:
    """Metadata row from SEBI Integrated Filing or legacy NSE financial results."""

    seq_id: str
    symbol: str
    company_name: str
    filing_category: Literal["financials", "governance", "other"]
    revision_type: FilingRevisionType
    consolidation_scope: ConsolidationScope
    period_end: date | None
    audited: bool | None
    broadcast_ts_utc: datetime | None
    revised_ts_utc: datetime | None
    creation_ts_utc: datetime | None
    effective_available_at_utc: datetime | None
    availability_source: AvailabilitySource
    xbrl_url: str | None
    pdf_url: str | None
    revision_remark: str | None
    is_legacy: bool


@dataclass(frozen=True, slots=True)
class XbrlFactRecord:
    """Single non-dimensional XBRL fact preserving exact raw units and period span."""

    tag: str
    period_start: date | None
    period_end: date | None
    instant: date | None
    duration_days: int | None
    unit: str
    decimals: str | None
    numeric_value: float | None
    text_value: str | None


@dataclass(frozen=True, slots=True)
class ParsedXbrlFiling:
    """Structured extraction of one NSE Integrated Filing XBRL XML document."""

    taxonomy: FilingTaxonomy
    symbol: str | None
    isin: str | None
    scrip_code: str | None
    consolidation_scope: ConsolidationScope
    period_start: date | None
    period_end: date | None
    board_meeting_approval_date: date | None
    reporting_quarter: str | None
    level_of_rounding: str | None
    audited: bool | None
    facts: tuple[XbrlFactRecord, ...]
    raw_sha256: str


@dataclass(frozen=True, slots=True)
class QuoteMetadataRecord:
    """Current symbol metadata from NextApi getSymbolData."""

    symbol: str
    company_name: str
    isin: str | None
    close_price: float | None
    last_update_utc: datetime | None


@dataclass(frozen=True, slots=True)
class FinancialStatusRecord:
    """Supplementary standalone summary row from NextApi getFinancialStatus (INR Lakhs)."""

    symbol: str
    period_end: date | None
    total_income_lakhs: float | None
    pbt_lakhs: float | None
    pat_lakhs: float | None
    eps: float | None
    audited: bool | None
    rebroadcast_ts_utc: datetime | None


@dataclass(frozen=True, slots=True)
class AnnouncementRecord:
    """NSE corporate announcement disclosure row."""

    seq_id: str
    symbol: str
    isin: str | None
    company_name: str
    desc: str
    text: str
    announcement_ts_utc: datetime | None
    exchange_diss_ts_utc: datetime | None
    attachment_url: str | None
    has_xbrl: bool


@dataclass(frozen=True, slots=True)
class BoardMeetingRecord:
    """NSE board meeting intimation row (primary source for pre-earnings event dates)."""

    symbol: str
    isin: str | None
    company_name: str
    meeting_date: date | None
    purpose: str
    description: str
    announced_ts_utc: datetime | None
    attachment_url: str | None


@dataclass(frozen=True, slots=True)
class EventCalendarRecord:
    """Market-wide NSE upcoming corporate event row."""

    symbol: str
    company_name: str
    purpose: str
    description: str
    event_date: date | None


@dataclass(frozen=True, slots=True)
class CorporateActionRecord:
    """Dividend, split, bonus, or rights corporate action row."""

    symbol: str
    isin: str | None
    company_name: str
    subject: str
    ex_date: date | None
    record_date: date | None
    face_value: float | None
    broadcast_ts_utc: datetime | None


@dataclass(frozen=True, slots=True)
class ShareholdingRecord:
    """Quarterly shareholding pattern master row."""

    record_id: str
    symbol: str
    isin: str | None
    period_end: date | None
    promoter_pct: float | None
    public_pct: float | None
    employee_trusts_pct: float | None
    revised_data: bool
    broadcast_ts_utc: datetime | None
    xbrl_url: str | None


@dataclass(frozen=True, slots=True)
class PledgeRecord:
    """NSE pledge data keeping promoter and total-issued pledge ratios strictly separate."""

    company_name: str
    shp_date: date | None
    broadcast_ts_utc: datetime | None
    tot_issued_shares: int | None
    tot_promoter_holding: int | None
    perc_promoter_holding: float | None
    perc_promoter_shares_pledged: float | None
    num_shares_pledged: int | None
    perc_total_shares_pledged: float | None
    symbol: str | None = None
    isin: str | None = None
    normalized_company_name: str = ""


@dataclass(frozen=True, slots=True)
class SastRecord:
    """SEBI SAST Reg 29 substantial acquisition/sale disclosure."""

    application_no: str
    symbol: str
    acquirer_name: str
    promoter_type: str
    acq_sale_type: str
    acquisition_mode: str
    reg_type: str
    shares_acquired: float | None
    shares_sold: float | None
    pct_acquired: float | None
    pct_after: float | None
    reported_ts_utc: datetime | None
    pct_sold: float | None = None


@dataclass(frozen=True, slots=True)
class PitInsiderRecord:
    """SEBI PIT insider trade normalized so Sell rows map from secAcq/secVal."""

    did: str
    symbol: str
    acquirer_name: str
    person_category: str
    transaction_type: str
    normalized_side: Literal["BUY", "SELL", "PLEDGE", "OTHER"]
    normalized_qty: float | None
    normalized_value_inr: float | None
    acq_from_date: date | None
    acq_to_date: date | None
    reported_ts_utc: datetime | None
    xbrl_url: str | None


@dataclass(frozen=True, slots=True)
class IndexConstituentRecord:
    """Constituent entry from nsearchives index CSV (Midcap 150 / Nifty 500)."""

    symbol: str
    company_name: str
    industry: str
    series: str
    isin: str
    index_name: str


@dataclass(frozen=True, slots=True)
class IntegratedFilingsBatch:
    """Result batch returned by NseDisclosuresClient.fetch_integrated_filings."""

    symbol: str
    filings: tuple[FilingMetadata, ...]
    parsed_xbrl_by_seq_id: dict[str, ParsedXbrlFiling]
    legacy_filings: tuple[FilingMetadata, ...]
    dropped_legacy_count: int
    warnings: tuple[str, ...]
    truncated: bool

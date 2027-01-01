"""High-level read-only NSE public disclosures client composing session, cache, and parsers."""

from __future__ import annotations

from collections.abc import Callable
from collections.abc import Set as AbstractSet
from types import MappingProxyType
from typing import Self, TypeVar
from urllib.parse import quote

from catalyst_terminal.nse_client.cache import DiskResponseCache
from catalyst_terminal.nse_client.contracts import (
    DEFAULT_INDEX_CSV_TTL_SECONDS,
    DEFAULT_JSON_TTL_SECONDS,
    DEFAULT_MAX_PAGES,
    DEFAULT_PAGE_SIZE,
    AnnouncementRecord,
    BoardMeetingRecord,
    CorporateActionRecord,
    EventCalendarRecord,
    ExternalPayloadError,
    FilingMetadata,
    FinancialStatusRecord,
    IndexConstituentRecord,
    IntegratedFilingsBatch,
    NseFetchError,
    NseValidationError,
    ParsedXbrlFiling,
    PitInsiderRecord,
    PledgeRecord,
    QuoteMetadataRecord,
    SastRecord,
    ShareholdingRecord,
    normalize_nse_symbol,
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
from catalyst_terminal.nse_client.session import (
    NSE_DEFAULT_WARMUP_URL,
    NSE_QUOTE_WARMUP_TEMPLATE,
    NseHttpSession,
)
from catalyst_terminal.nse_client.xbrl import parse_xbrl_filing

_BASE = "https://www.nseindia.com"
_REF_FILINGS = f"{_BASE}/companies-listing/corporate-filings-financial-results"
_REF_ANNOUNCEMENTS = f"{_BASE}/companies-listing/corporate-filings-announcements"
_REF_BOARD_MEETINGS = f"{_BASE}/companies-listing/corporate-filings-board-meetings"
_REF_EVENT_CALENDAR = f"{_BASE}/companies-listing/corporate-filings-event-calendar"
_REF_ACTIONS = f"{_BASE}/companies-listing/corporate-filings-actions"
_REF_SHP = f"{_BASE}/companies-listing/corporate-filings-shareholding-pattern"
_REF_PLEDGE = f"{_BASE}/companies-listing/corporate-filings-pledged-data"
_REF_SAST = f"{_BASE}/companies-listing/corporate-filings-regulation-29"
_REF_PIT = f"{_BASE}/companies-listing/corporate-filings-insider-trading"

INDEX_CSV_URLS = MappingProxyType(
    {
        "midcap150": (
            "NIFTY MIDCAP 150",
            "https://nsearchives.nseindia.com/content/indices/ind_niftymidcap150list.csv",
        ),
        "nifty500": (
            "NIFTY 500",
            "https://nsearchives.nseindia.com/content/indices/ind_nifty500list.csv",
        ),
    }
)


_T = TypeVar("_T")


class NseDisclosuresClient:
    """Zero-key NSE disclosures client with TTL response cache and seq_id/URL XBRL dedup."""

    def __init__(
        self,
        *,
        session: NseHttpSession | None = None,
        cache: DiskResponseCache | None = None,
        json_ttl_seconds: float = DEFAULT_JSON_TTL_SECONDS,
        index_csv_ttl_seconds: float = DEFAULT_INDEX_CSV_TTL_SECONDS,
        page_size: int = DEFAULT_PAGE_SIZE,
        max_pages: int = DEFAULT_MAX_PAGES,
    ) -> None:
        self.session = session or NseHttpSession()
        self.cache = cache or DiskResponseCache()
        self.json_ttl_seconds = json_ttl_seconds
        self.index_csv_ttl_seconds = index_csv_ttl_seconds
        self.page_size = page_size
        self.max_pages = max_pages

    def close(self) -> None:
        """Close the underlying HTTP session pool."""
        self.session.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def _get_cached_parsed(
        self,
        url: str,
        *,
        cache_key: str,
        ttl_seconds: float,
        referer: str,
        parser: Callable[[str], _T],
        warmup_url: str = NSE_DEFAULT_WARMUP_URL,
        force_refresh: bool = False,
    ) -> _T:
        if not force_refresh:
            hit = self.cache.get_text(cache_key, ttl_seconds=ttl_seconds)
            if hit is not None:
                return parser(hit)
        text = self.session.get_text(url, referer=referer, warmup_url=warmup_url)
        parsed = parser(text)
        self.cache.put_text(cache_key, text)
        return parsed

    def _fetch_and_parse_xbrl(self, filing: FilingMetadata) -> ParsedXbrlFiling | None:
        if filing.xbrl_url is None:
            return None
        cached = self.cache.get_xbrl(seq_id=filing.seq_id, xbrl_url=filing.xbrl_url)
        if cached is not None:
            xml_bytes, _sha = cached
            return parse_xbrl_filing(xml_bytes, source_url=filing.xbrl_url)
        xml_bytes = self.session.fetch_xbrl_bytes(
            filing.xbrl_url,
            referer=_REF_FILINGS,
            warmup_url=_REF_FILINGS,
        )
        parsed = parse_xbrl_filing(xml_bytes, source_url=filing.xbrl_url)
        self.cache.put_xbrl(
            seq_id=filing.seq_id,
            xbrl_url=filing.xbrl_url,
            content=xml_bytes,
        )
        return parsed

    def fetch_integrated_filings(
        self,
        symbol: str,
        *,
        include_governance: bool = False,
        include_legacy: bool = False,
        download_xbrl: bool = True,
        skip_xbrl_seq_ids: AbstractSet[str] | None = None,
        force_refresh: bool = False,
    ) -> IntegratedFilingsBatch:
        """Fetch paginated SEBI Integrated Filings, optionally downloading XBRL and legacy rows."""
        norm_sym = normalize_nse_symbol(symbol)
        encoded = quote(norm_sym, safe="")

        collected: list[FilingMetadata] = []
        seen_seq_ids: set[str] = set()
        warnings: list[str] = []
        truncated = False
        total_expected: int | None = None

        for page in range(1, self.max_pages + 1):
            url = (
                f"{_BASE}/api/integrated-filing-results"
                f"?index=equities&symbol={encoded}&page={page}&size={self.page_size}"
            )
            page_rows, total_count = self._get_cached_parsed(
                url,
                cache_key=f"integrated:{norm_sym}:p{page}:s{self.page_size}",
                ttl_seconds=self.json_ttl_seconds,
                referer=_REF_FILINGS,
                parser=lambda raw: parse_integrated_filings(raw, default_symbol=norm_sym),
                force_refresh=force_refresh,
            )
            total_expected = total_count
            if total_count == 0 or not page_rows:
                break
            fresh_rows = [row for row in page_rows if row.seq_id not in seen_seq_ids]
            if not fresh_rows:
                break
            for row in fresh_rows:
                seen_seq_ids.add(row.seq_id)
                collected.append(row)
            if len(collected) >= total_count:
                break
        else:
            if total_expected is not None and len(collected) < total_expected:
                truncated = True
                warnings.append(
                    f"Pagination capped at max_pages={self.max_pages} "
                    f"({len(collected)}/{total_expected})"
                )

        parsed_xbrl: dict[str, ParsedXbrlFiling] = {}
        skip_ids = skip_xbrl_seq_ids or frozenset()
        if download_xbrl:
            for filing in collected:
                if filing.seq_id in skip_ids:
                    continue
                if filing.filing_category == "governance" and not include_governance:
                    continue
                if filing.xbrl_url is None:
                    continue
                try:
                    parsed = self._fetch_and_parse_xbrl(filing)
                except (ExternalPayloadError, NseFetchError, NseValidationError) as exc:
                    warnings.append(f"xbrl({filing.seq_id}): {type(exc).__name__}: {exc}")
                    continue
                if parsed is not None:
                    parsed_xbrl[filing.seq_id] = parsed

        legacy_rows: list[FilingMetadata] = []
        dropped_legacy = 0
        if include_legacy:
            for period in ("Quarterly", "Annual"):
                leg_url = (
                    f"{_BASE}/api/corporates-financial-results"
                    f"?index=equities&symbol={encoded}&period={period}"
                )
                kept, dropped = self._get_cached_parsed(
                    leg_url,
                    cache_key=f"legacy:{norm_sym}:{period}",
                    ttl_seconds=self.json_ttl_seconds,
                    referer=_REF_FILINGS,
                    parser=lambda raw: parse_legacy_financial_results(raw, default_symbol=norm_sym),
                    force_refresh=force_refresh,
                )
                legacy_rows.extend(kept)
                dropped_legacy += dropped

        return IntegratedFilingsBatch(
            symbol=norm_sym,
            filings=tuple(collected),
            parsed_xbrl_by_seq_id=parsed_xbrl,
            legacy_filings=tuple(legacy_rows),
            dropped_legacy_count=dropped_legacy,
            warnings=tuple(warnings),
            truncated=truncated,
        )

    def fetch_quote_metadata(
        self,
        symbol: str,
        *,
        force_refresh: bool = False,
    ) -> QuoteMetadataRecord:
        """Fetch current ISIN and close price metadata from NextApi getSymbolData."""
        norm_sym = normalize_nse_symbol(symbol)
        encoded = quote(norm_sym, safe="")
        warmup = NSE_QUOTE_WARMUP_TEMPLATE.format(symbol=encoded)
        url = (
            f"{_BASE}/api/NextApi/apiClient/GetQuoteApi"
            f"?functionName=getSymbolData&marketType=N&series=EQ&symbol={encoded}"
        )
        return self._get_cached_parsed(
            url,
            cache_key=f"quote_meta:{norm_sym}",
            ttl_seconds=self.json_ttl_seconds,
            referer=warmup,
            warmup_url=warmup,
            parser=parse_nextapi_quote_metadata,
            force_refresh=force_refresh,
        )

    def fetch_financial_status(
        self,
        symbol: str,
        *,
        force_refresh: bool = False,
    ) -> tuple[FinancialStatusRecord, ...]:
        """Fetch supplementary standalone financial status rows (INR Lakhs)."""
        norm_sym = normalize_nse_symbol(symbol)
        encoded = quote(norm_sym, safe="")
        warmup = NSE_QUOTE_WARMUP_TEMPLATE.format(symbol=encoded)
        url = (
            f"{_BASE}/api/NextApi/apiClient/GetQuoteApi"
            f"?functionName=getFinancialStatus&symbol={encoded}"
        )
        return self._get_cached_parsed(
            url,
            cache_key=f"fin_status:{norm_sym}",
            ttl_seconds=self.json_ttl_seconds,
            referer=warmup,
            warmup_url=warmup,
            parser=lambda raw: parse_nextapi_financial_status(raw, symbol=norm_sym),
            force_refresh=force_refresh,
        )

    def fetch_announcements(
        self,
        symbol: str,
        *,
        force_refresh: bool = False,
    ) -> tuple[AnnouncementRecord, ...]:
        """Fetch corporate announcements for a validated NSE symbol."""
        norm_sym = normalize_nse_symbol(symbol)
        encoded = quote(norm_sym, safe="")
        url = f"{_BASE}/api/corporate-announcements?index=equities&symbol={encoded}"
        return self._get_cached_parsed(
            url,
            cache_key=f"announcements:{norm_sym}",
            ttl_seconds=self.json_ttl_seconds,
            referer=_REF_ANNOUNCEMENTS,
            parser=lambda raw: parse_corporate_announcements(raw, default_symbol=norm_sym),
            force_refresh=force_refresh,
        )

    def fetch_board_meetings(
        self,
        symbol: str,
        *,
        force_refresh: bool = False,
    ) -> tuple[BoardMeetingRecord, ...]:
        """Fetch board meeting intimations for a validated NSE symbol."""
        norm_sym = normalize_nse_symbol(symbol)
        encoded = quote(norm_sym, safe="")
        url = f"{_BASE}/api/corporate-board-meetings?index=equities&symbol={encoded}"
        return self._get_cached_parsed(
            url,
            cache_key=f"board_meetings:{norm_sym}",
            ttl_seconds=self.json_ttl_seconds,
            referer=_REF_BOARD_MEETINGS,
            parser=lambda raw: parse_board_meetings(raw, default_symbol=norm_sym),
            force_refresh=force_refresh,
        )

    def fetch_event_calendar(
        self,
        *,
        force_refresh: bool = False,
    ) -> tuple[EventCalendarRecord, ...]:
        """Fetch market-wide upcoming NSE event calendar."""
        url = f"{_BASE}/api/event-calendar"
        return self._get_cached_parsed(
            url,
            cache_key="event_calendar:all",
            ttl_seconds=self.json_ttl_seconds,
            referer=_REF_EVENT_CALENDAR,
            parser=parse_event_calendar,
            force_refresh=force_refresh,
        )

    def fetch_corporate_actions(
        self,
        symbol: str,
        *,
        force_refresh: bool = False,
    ) -> tuple[CorporateActionRecord, ...]:
        """Fetch corporate actions from /api/corporates-corporateActions."""
        norm_sym = normalize_nse_symbol(symbol)
        encoded = quote(norm_sym, safe="")
        url = f"{_BASE}/api/corporates-corporateActions?index=equities&symbol={encoded}"
        return self._get_cached_parsed(
            url,
            cache_key=f"corp_actions:{norm_sym}",
            ttl_seconds=self.json_ttl_seconds,
            referer=_REF_ACTIONS,
            parser=lambda raw: parse_corporate_actions(raw, default_symbol=norm_sym),
            force_refresh=force_refresh,
        )

    def fetch_shareholding_master(
        self,
        symbol: str,
        *,
        force_refresh: bool = False,
    ) -> tuple[ShareholdingRecord, ...]:
        """Fetch shareholding pattern master records."""
        norm_sym = normalize_nse_symbol(symbol)
        encoded = quote(norm_sym, safe="")
        url = f"{_BASE}/api/corporate-share-holdings-master?index=equities&symbol={encoded}"
        return self._get_cached_parsed(
            url,
            cache_key=f"shp:{norm_sym}",
            ttl_seconds=self.json_ttl_seconds,
            referer=_REF_SHP,
            parser=lambda raw: parse_shareholding_master(raw, default_symbol=norm_sym),
            force_refresh=force_refresh,
        )

    def fetch_pledge_data(
        self,
        symbol: str | None = None,
        *,
        force_refresh: bool = False,
    ) -> tuple[PledgeRecord, ...]:
        """Fetch pledge data for all companies (default single bulk call) or one symbol."""
        if symbol is None:
            url = f"{_BASE}/api/corporate-pledgedata?index=equities"
            cache_key = "pledge:all"
            default_sym: str | None = None
        else:
            norm_sym = normalize_nse_symbol(symbol)
            encoded = quote(norm_sym, safe="")
            url = f"{_BASE}/api/corporate-pledgedata?index=equities&symbol={encoded}"
            cache_key = f"pledge:{norm_sym}"
            default_sym = norm_sym
        return self._get_cached_parsed(
            url,
            cache_key=cache_key,
            ttl_seconds=self.json_ttl_seconds,
            referer=_REF_PLEDGE,
            parser=lambda raw: parse_pledge_data(raw, default_symbol=default_sym),
            force_refresh=force_refresh,
        )

    def fetch_sast_reg29(
        self,
        symbol: str,
        *,
        force_refresh: bool = False,
    ) -> tuple[SastRecord, ...]:
        """Fetch SEBI SAST Reg 29 filings."""
        norm_sym = normalize_nse_symbol(symbol)
        encoded = quote(norm_sym, safe="")
        url = f"{_BASE}/api/corporate-sast-reg29?index=equities&symbol={encoded}"
        return self._get_cached_parsed(
            url,
            cache_key=f"sast:{norm_sym}",
            ttl_seconds=self.json_ttl_seconds,
            referer=_REF_SAST,
            parser=lambda raw: parse_sast_reg29(raw, default_symbol=norm_sym),
            force_refresh=force_refresh,
        )

    def fetch_pit_insider(
        self,
        symbol: str,
        *,
        force_refresh: bool = False,
    ) -> tuple[PitInsiderRecord, ...]:
        """Fetch SEBI PIT insider trading disclosures."""
        norm_sym = normalize_nse_symbol(symbol)
        encoded = quote(norm_sym, safe="")
        url = f"{_BASE}/api/corporates-pit?index=equities&symbol={encoded}"
        return self._get_cached_parsed(
            url,
            cache_key=f"pit:{norm_sym}",
            ttl_seconds=self.json_ttl_seconds,
            referer=_REF_PIT,
            parser=lambda raw: parse_pit_insider(raw, default_symbol=norm_sym),
            force_refresh=force_refresh,
        )

    def fetch_index_constituents(
        self,
        index_key: str = "midcap150",
        *,
        force_refresh: bool = False,
    ) -> tuple[IndexConstituentRecord, ...]:
        """Fetch nsearchives constituent CSV ('midcap150' or 'nifty500')."""
        entry = INDEX_CSV_URLS.get(index_key.strip().lower())
        if entry is None:
            valid = ", ".join(sorted(INDEX_CSV_URLS))
            raise ValueError(f"Unknown NSE index key {index_key!r}; expected one of: {valid}")
        index_name, url = entry
        return self._get_cached_parsed(
            url,
            cache_key=f"index_csv:{index_key.strip().lower()}",
            ttl_seconds=self.index_csv_ttl_seconds,
            referer=f"{_BASE}/",
            warmup_url=_REF_FILINGS,
            parser=lambda raw: parse_index_constituents_csv(raw, index_name=index_name),
            force_refresh=force_refresh,
        )

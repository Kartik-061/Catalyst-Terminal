"""Sequential polite cohort sync runner with single bulk feeds and per-symbol isolation."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Sequence
from datetime import datetime

from catalyst_terminal.nse_client import (
    NseClientError,
    NseDisclosuresClient,
    normalize_nse_symbol,
)
from catalyst_terminal.pit_store import PitStore, PitStoreError
from catalyst_terminal.watchlist_overlay.contracts import (
    CohortSyncSummary,
    SymbolSyncResult,
    SyncStatus,
)

_SYNC_ERRORS = (NseClientError, PitStoreError, sqlite3.Error, OSError, ValueError)


def _sync_single_symbol(
    sym: str,
    *,
    client: NseDisclosuresClient,
    store: PitStore,
    now_utc: datetime,
    include_governance: bool,
    include_legacy: bool,
    force_refresh: bool,
) -> SymbolSyncResult:
    warnings: list[str] = []
    try:
        archived_ids = store.list_archived_seq_ids(sym)
        batch = client.fetch_integrated_filings(
            sym,
            include_governance=include_governance,
            include_legacy=include_legacy,
            skip_xbrl_seq_ids=archived_ids,
            force_refresh=force_refresh,
        )
        store.ingest_integrated_batch(batch, ingested_at_utc=now_utc)
        warnings.extend(batch.warnings)
    except _SYNC_ERRORS as exc:
        return SymbolSyncResult(
            symbol=sym,
            status=SyncStatus.SYNC_ERROR,
            error=f"{type(exc).__name__}: {exc}",
        )

    optional_feeds: tuple[tuple[str, Callable[[], object]], ...] = (
        (
            "quote_metadata",
            lambda: store.upsert_quote_metadata(
                client.fetch_quote_metadata(sym, force_refresh=force_refresh),
                seen_at_utc=now_utc,
            ),
        ),
        (
            "board_meetings",
            lambda: store.upsert_board_meetings(
                client.fetch_board_meetings(sym, force_refresh=force_refresh),
                seen_at_utc=now_utc,
            ),
        ),
        (
            "announcements",
            lambda: store.upsert_announcements(
                client.fetch_announcements(sym, force_refresh=force_refresh),
                seen_at_utc=now_utc,
            ),
        ),
        (
            "shareholding_master",
            lambda: store.upsert_shareholding(
                client.fetch_shareholding_master(sym, force_refresh=force_refresh),
            ),
        ),
        (
            "sast_reg29",
            lambda: store.upsert_sast(
                client.fetch_sast_reg29(sym, force_refresh=force_refresh),
            ),
        ),
        (
            "pit_insider",
            lambda: store.upsert_pit_insiders(
                client.fetch_pit_insider(sym, force_refresh=force_refresh),
            ),
        ),
        (
            "corporate_actions",
            lambda: store.upsert_corporate_actions(
                client.fetch_corporate_actions(sym, force_refresh=force_refresh),
            ),
        ),
    )
    for feed_name, action in optional_feeds:
        try:
            action()
        except _SYNC_ERRORS as exc:
            warnings.append(f"{feed_name}: {type(exc).__name__}: {exc}")

    status = SyncStatus.PARTIAL_ERROR if warnings else SyncStatus.OK
    return SymbolSyncResult(
        symbol=sym,
        status=status,
        filings_count=len(batch.filings),
        xbrl_parsed_count=len(batch.parsed_xbrl_by_seq_id),
        warnings=tuple(warnings),
        error=None,
    )


def sync_cohort(
    symbols: Sequence[str],
    *,
    client: NseDisclosuresClient,
    store: PitStore,
    now_utc: datetime,
    index_key: str | None = "midcap150",
    include_governance: bool = False,
    include_legacy: bool = False,
    force_refresh: bool = False,
    session_rotate_every: int | None = 20,
) -> CohortSyncSummary:
    """Sync cohort sequentially (<=1 worker) with non-fatal batch feeds and error isolation."""
    if now_utc.tzinfo is None or now_utc.utcoffset() is None:
        raise ValueError(f"now_utc must be timezone-aware, got {now_utc!r}")
    if session_rotate_every is not None and (
        isinstance(session_rotate_every, bool)
        or not isinstance(session_rotate_every, int)
        or session_rotate_every <= 0
    ):
        raise ValueError(
            f"session_rotate_every must be positive int or None, got {session_rotate_every!r}"
        )
    unique_syms = tuple(dict.fromkeys(normalize_nse_symbol(s) for s in symbols))
    batch_warnings: list[str] = []
    securities_upserted = 0
    pledges_upserted = 0
    pledges_unmatched = 0

    if index_key is not None:
        try:
            constituents = client.fetch_index_constituents(index_key, force_refresh=force_refresh)
            store.upsert_securities(constituents, updated_at_utc=now_utc)
            securities_upserted = len(constituents)
        except _SYNC_ERRORS as exc:
            batch_warnings.append(f"index_csv({index_key}): {type(exc).__name__}: {exc}")

    try:
        pledges = client.fetch_pledge_data(force_refresh=force_refresh)
        pledges_upserted, pledges_unmatched, ambig = store.upsert_pledges(pledges)
        if ambig:
            batch_warnings.append(f"ambiguous_pledge_names: {', '.join(ambig[:5])}")
    except _SYNC_ERRORS as exc:
        batch_warnings.append(f"pledge_all: {type(exc).__name__}: {exc}")

    try:
        cal = client.fetch_event_calendar(force_refresh=force_refresh)
        store.upsert_event_calendar(cal, fetched_at_utc=now_utc)
    except _SYNC_ERRORS as exc:
        batch_warnings.append(f"event_calendar: {type(exc).__name__}: {exc}")

    results_list: list[SymbolSyncResult] = []
    for idx, sym in enumerate(unique_syms):
        if session_rotate_every is not None and idx > 0 and idx % session_rotate_every == 0:
            client.session.reset_session()
        results_list.append(
            _sync_single_symbol(
                sym,
                client=client,
                store=store,
                now_utc=now_utc,
                include_governance=include_governance,
                include_legacy=include_legacy,
                force_refresh=force_refresh,
            )
        )
    results = tuple(results_list)
    return CohortSyncSummary(
        synced_at_utc=now_utc,
        index_key=index_key,
        securities_upserted=securities_upserted,
        pledges_upserted=pledges_upserted,
        pledges_unmatched=pledges_unmatched,
        batch_warnings=tuple(batch_warnings),
        results=results,
    )

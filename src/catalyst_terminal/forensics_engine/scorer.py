"""Pure deterministic scorer combining sector, quality, governance, and event checks."""

from __future__ import annotations

from datetime import date
from typing import Literal

from catalyst_terminal.forensics_engine.contracts import (
    DEFAULT_THRESHOLDS,
    CompanyForensicReport,
    ForensicFlag,
    ForensicFlagSeverity,
    ForensicsThresholds,
    ForensicsValidationError,
)
from catalyst_terminal.forensics_engine.events import evaluate_events
from catalyst_terminal.forensics_engine.governance import evaluate_governance
from catalyst_terminal.forensics_engine.quality import evaluate_quality
from catalyst_terminal.forensics_engine.sector import classify_sector_regime
from catalyst_terminal.nse_client.contracts import ConsolidationScope, PledgeRecord
from catalyst_terminal.pit_store.queries import AsOfSnapshot

_SEVERITY_RANK: dict[ForensicFlagSeverity, int] = {
    ForensicFlagSeverity.RISK: 0,
    ForensicFlagSeverity.WATCH: 1,
    ForensicFlagSeverity.INFO: 2,
}


def _scope_label(
    snapshot: AsOfSnapshot,
    *,
    has_filings: bool,
    override: Literal[
        "CONSOLIDATED",
        "STANDALONE_FALLBACK",
        "STANDALONE_NEWER_THAN_CONSOL",
        "NONE",
    ]
    | None = None,
) -> Literal[
    "CONSOLIDATED",
    "STANDALONE_FALLBACK",
    "STANDALONE_NEWER_THAN_CONSOL",
    "NONE",
]:
    if not has_filings:
        return "NONE"
    if override is not None:
        return override
    if snapshot.consolidation_scope == ConsolidationScope.STANDALONE:
        return "STANDALONE_FALLBACK"
    return "CONSOLIDATED"


def _sort_flags(flags: list[ForensicFlag]) -> tuple[ForensicFlag, ...]:
    return tuple(
        sorted(
            flags,
            key=lambda f: (
                _SEVERITY_RANK[f.severity],
                f.code,
                f.period_end or date.min,
            ),
        )
    )


def evaluate_company_snapshot(
    snapshot: AsOfSnapshot,
    *,
    standalone_snapshot: AsOfSnapshot | None = None,
    prior_pledge: PledgeRecord | None = None,
    revision_count_180d: int = 0,
    thresholds: ForensicsThresholds = DEFAULT_THRESHOLDS,
    scope_label_override: Literal[
        "CONSOLIDATED",
        "STANDALONE_FALLBACK",
        "STANDALONE_NEWER_THAN_CONSOL",
        "NONE",
    ]
    | None = None,
) -> CompanyForensicReport:
    """Deterministically score an AsOfSnapshot with zero SQLite or HTTP side effects."""
    if snapshot.as_of_utc.tzinfo is None or snapshot.as_of_utc.utcoffset() is None:
        raise ForensicsValidationError("snapshot.as_of_utc must be timezone-aware")
    if (
        isinstance(revision_count_180d, bool)
        or not isinstance(revision_count_180d, int)
        or revision_count_180d < 0
    ):
        raise ForensicsValidationError(
            f"revision_count_180d must be non-negative int, got {revision_count_180d!r}"
        )
    safe_filings = tuple(
        f
        for f in snapshot.filings
        if f.symbol == snapshot.symbol
        and f.effective_available_at_utc is not None
        and f.effective_available_at_utc <= snapshot.as_of_utc
    )
    sa_filings = (
        tuple(
            f
            for f in standalone_snapshot.filings
            if f.symbol == snapshot.symbol
            and f.effective_available_at_utc is not None
            and f.effective_available_at_utc <= snapshot.as_of_utc
        )
        if standalone_snapshot is not None and standalone_snapshot.symbol == snapshot.symbol
        else ()
    )
    primary = safe_filings[0] if safe_filings else None
    regime = classify_sector_regime(snapshot.security, primary, thresholds)

    quality = evaluate_quality(
        sector_regime=regime,
        filings=safe_filings,
        standalone_filings=sa_filings,
        thresholds=thresholds,
    )
    gov_flags = evaluate_governance(
        snapshot,
        prior_pledge=prior_pledge,
        revision_count_180d=revision_count_180d,
        thresholds=thresholds,
    )
    event_flags = evaluate_events(snapshot, thresholds=thresholds)
    extra_flags: list[ForensicFlag] = []
    if not safe_filings:
        extra_flags.append(
            ForensicFlag(
                "NO_NSE_FILINGS_AVAILABLE",
                ForensicFlagSeverity.INFO,
                "No NSE financial filings available (e.g. BSE-primary or unsynced)",
            )
        )
    all_flags = _sort_flags([*quality.flags, *gov_flags, *event_flags, *extra_flags])

    return CompanyForensicReport(
        symbol=snapshot.symbol,
        as_of_utc=snapshot.as_of_utc,
        sector_regime=regime,
        consolidation_scope_used=_scope_label(
            snapshot,
            has_filings=bool(safe_filings),
            override=scope_label_override,
        ),
        primary_period_end=primary.period_end if primary is not None else None,
        primary_seq_id=primary.seq_id if primary is not None else None,
        cfo_to_pat=quality.cfo_to_pat,
        cash_flow_accrual_ratio=quality.cash_flow_accrual_ratio,
        dso_days=quality.dso_days,
        inventory_days=quality.inventory_days,
        debt_to_equity=quality.debt_to_equity,
        interest_coverage=quality.interest_coverage,
        gross_npa_ratio=quality.gross_npa_ratio,
        return_on_assets=quality.return_on_assets,
        consol_standalone_cfo_gap_inr=quality.consol_standalone_cfo_gap_inr,
        flags=all_flags,
    )

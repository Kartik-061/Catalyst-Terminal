"""Pure cohort evaluator, risk ranker, and offline Bigdata.com triage manifest builder."""

from __future__ import annotations

import json
import math
import re
from collections.abc import Sequence
from datetime import date, datetime
from typing import Literal

from catalyst_terminal.forensics_engine import (
    ForensicFlagSeverity,
    ForensicsThresholds,
    evaluate_company_snapshot,
)
from catalyst_terminal.forensics_engine.contracts import DEFAULT_THRESHOLDS
from catalyst_terminal.nse_client.contracts import IST, ConsolidationScope, normalize_nse_symbol
from catalyst_terminal.pit_store import PitStore
from catalyst_terminal.watchlist_overlay.contracts import (
    CohortRiskRow,
    CohortSyncSummary,
    OverlayReport,
    OverlayValidationError,
    SyncStatus,
    TriageItem,
    TriageManifest,
)

_QUALITY_CODES: frozenset[str] = frozenset(
    {
        "LOW_CFO_TO_PAT",
        "HIGH_ACCRUALS",
        "HIGH_DSO",
        "DSO_SPIKE",
        "HIGH_DEBT_TO_EQUITY",
        "LOW_INTEREST_COVERAGE",
        "CONSOL_STANDALONE_CFO_DIVERGENCE",
        "GNPA_HIGH",
        "GNPA_RISING",
        "FILING_REVISION_PRESENT",
        "REVISION_CHURN_HIGH",
    }
)
_CATALYST_CODES: frozenset[str] = frozenset({"PRE_EARNINGS_BINARY_RISK", "PRE_EARNINGS_UPCOMING"})
_RISK_CODES: frozenset[str] = frozenset(
    {
        "PROMOTER_PLEDGE_HIGH",
        "PROMOTER_PLEDGE_WATCH",
        "PROMOTER_PLEDGE_SPIKE",
        "INSIDER_CLUSTER_SELLING",
        "SAST_SUBSTANTIAL_SALE",
        "AUDITOR_RESIGNATION",
        "CREDIT_RATING_DOWNGRADE",
        "DEFAULT_OR_DEBT_STRESS",
        "REGULATORY_OR_TAX_NOTICE",
        "RESTATEMENT_OR_REVISION",
    }
)


_MD_CTRL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]+")


def _sanitize_md_cell(value: str) -> str:
    return _MD_CTRL_RE.sub(" ", value).strip().replace("\\", "\\\\").replace("|", r"\|")


def _nearest_meeting(
    meetings: Sequence[date],
    as_of_ist_date: date,
) -> tuple[date | None, int | None]:
    upcoming = sorted(d for d in meetings if d >= as_of_ist_date)
    if not upcoming:
        return None, None
    nearest = upcoming[0]
    return nearest, (nearest - as_of_ist_date).days


def build_cohort_overlay(
    symbols: Sequence[str],
    *,
    store: PitStore,
    as_of_utc: datetime,
    cohort_name: str,
    thresholds: ForensicsThresholds = DEFAULT_THRESHOLDS,
    sync_summary: CohortSyncSummary | None = None,
) -> OverlayReport:
    """Evaluate and deterministically rank a cohort strictly from PitStore as-of snapshots."""
    if as_of_utc.tzinfo is None or as_of_utc.utcoffset() is None:
        raise OverlayValidationError("as_of_utc must be timezone-aware")
    if not cohort_name.strip():
        raise OverlayValidationError("cohort_name must be a non-empty string")
    unique_syms = tuple(dict.fromkeys(normalize_nse_symbol(s) for s in symbols))
    sync_status_by_sym: dict[str, SyncStatus] = (
        {r.symbol: r.status for r in sync_summary.results} if sync_summary is not None else {}
    )
    as_of_ist_date = as_of_utc.astimezone(IST).date()
    rows: list[CohortRiskRow] = []

    for sym in unique_syms:
        consol_snap = store.query_as_of(
            sym,
            as_of_utc,
            consolidation_scope=ConsolidationScope.CONSOLIDATED,
        )
        sa_snap = store.query_as_of(
            sym,
            as_of_utc,
            consolidation_scope=ConsolidationScope.STANDALONE,
        )
        sa_end = sa_snap.filings[0].period_end if sa_snap.filings else None
        consol_end = consol_snap.filings[0].period_end if consol_snap.filings else None
        scope_override: Literal[
            "CONSOLIDATED",
            "STANDALONE_FALLBACK",
            "STANDALONE_NEWER_THAN_CONSOL",
            "NONE",
        ] | None = None
        if consol_snap.filings and sa_snap.filings and (
            sa_end is not None and consol_end is not None and sa_end > consol_end
        ):
            primary_snap = sa_snap
            compare_sa = None
            scope_used: ConsolidationScope | None = ConsolidationScope.STANDALONE
            scope_override = "STANDALONE_NEWER_THAN_CONSOL"
        elif consol_snap.filings:
            primary_snap = consol_snap
            compare_sa = sa_snap if sa_snap.filings else None
            scope_used = ConsolidationScope.CONSOLIDATED
        elif sa_snap.filings:
            primary_snap = sa_snap
            compare_sa = None
            scope_used = ConsolidationScope.STANDALONE
        else:
            primary_snap = consol_snap
            compare_sa = None
            scope_used = None

        prior_pledge = store.get_prior_pledge(sym, as_of_utc=as_of_utc)
        rev_count = store.count_recent_revisions(
            sym,
            as_of_utc=as_of_utc,
            lookback_days=thresholds.revision_churn_lookback_days,
            consolidation_scope=scope_used,
        )
        report = evaluate_company_snapshot(
            primary_snap,
            standalone_snapshot=compare_sa,
            prior_pledge=prior_pledge,
            revision_count_180d=rev_count,
            thresholds=thresholds,
            scope_label_override=scope_override,
        )
        risk_cnt = sum(1 for f in report.flags if f.severity == ForensicFlagSeverity.RISK)
        watch_cnt = sum(1 for f in report.flags if f.severity == ForensicFlagSeverity.WATCH)
        info_cnt = sum(1 for f in report.flags if f.severity == ForensicFlagSeverity.INFO)
        meeting_dates = [bm.meeting_date for bm in primary_snap.board_meetings if bm.meeting_date]
        nearest_dt, nearest_days = _nearest_meeting(meeting_dates, as_of_ist_date)
        sec = primary_snap.security
        rows.append(
            CohortRiskRow(
                report=report,
                company_name=sec.company_name if sec is not None else sym,
                current_isin=sec.current_isin if sec is not None else None,
                risk_count=risk_cnt,
                watch_count=watch_cnt,
                info_count=info_cnt,
                nearest_board_meeting=nearest_dt,
                nearest_board_meeting_days=nearest_days,
                sync_status=sync_status_by_sym.get(sym),
            )
        )

    ordered = tuple(
        sorted(
            rows,
            key=lambda r: (
                -r.risk_count,
                -r.watch_count,
                r.nearest_board_meeting_days
                if r.nearest_board_meeting_days is not None
                else math.inf,
                r.report.symbol,
            ),
        )
    )
    return OverlayReport(
        cohort_name=cohort_name,
        as_of_utc=as_of_utc,
        rows=ordered,
        sync_summary=sync_summary,
    )


def _map_suggested_skills(codes: Sequence[str]) -> tuple[str, ...]:
    skills: list[str] = []
    code_set = set(codes)
    if code_set & _QUALITY_CODES:
        skills.append("bigdata-earnings-quality")
    if code_set & _CATALYST_CODES:
        skills.append("bigdata-catalysts")
        skills.append("bigdata-earnings-preview")
    if code_set & _RISK_CODES:
        skills.append("bigdata-risk")
    if not skills:
        skills.append("bigdata-company-brief")
    return tuple(skills)


def build_bigdata_triage_manifest(
    report: OverlayReport,
    *,
    max_items: int | None = None,
) -> TriageManifest:
    """Build offline triage manifest strictly containing RISK/WATCH-flagged symbols."""
    if max_items is not None and (
        isinstance(max_items, bool) or not isinstance(max_items, int) or max_items <= 0
    ):
        raise OverlayValidationError(f"max_items must be positive int or None, got {max_items!r}")

    items: list[TriageItem] = []
    for row in report.rows:
        if row.risk_count == 0 and row.watch_count == 0:
            continue
        risk_codes = tuple(
            f.code for f in row.report.flags if f.severity == ForensicFlagSeverity.RISK
        )
        watch_codes = tuple(
            f.code for f in row.report.flags if f.severity == ForensicFlagSeverity.WATCH
        )
        items.append(
            TriageItem(
                symbol=row.report.symbol,
                company_name=row.company_name,
                current_isin=row.current_isin,
                sector_regime=row.report.sector_regime.value,
                risk_codes=risk_codes,
                watch_codes=watch_codes,
                nearest_board_meeting=row.nearest_board_meeting,
                suggested_skills=_map_suggested_skills((*risk_codes, *watch_codes)),
            )
        )
        if max_items is not None and len(items) >= max_items:
            break

    return TriageManifest(
        cohort_name=report.cohort_name,
        as_of_utc=report.as_of_utc,
        total_scanned=len(report.rows),
        items=tuple(items),
    )


def format_triage_json(manifest: TriageManifest) -> str:
    """Serialize TriageManifest strictly with allow_nan=False."""
    payload = {
        "cohort_name": manifest.cohort_name,
        "as_of_utc": manifest.as_of_utc.isoformat(),
        "total_scanned": manifest.total_scanned,
        "flagged_count": len(manifest.items),
        "research_provider": "Bigdata.com",
        "items": [
            {
                "symbol": item.symbol,
                "company_name": item.company_name,
                "current_isin": item.current_isin,
                "sector_regime": item.sector_regime,
                "risk_codes": list(item.risk_codes),
                "watch_codes": list(item.watch_codes),
                "nearest_board_meeting": (
                    item.nearest_board_meeting.isoformat()
                    if item.nearest_board_meeting is not None
                    else None
                ),
                "suggested_skills": list(item.suggested_skills),
            }
            for item in manifest.items
        ],
    }
    return json.dumps(payload, indent=2, allow_nan=False)


def format_triage_markdown(manifest: TriageManifest) -> str:
    """Render concise Markdown triage queue for manual/agent Bigdata.com deep research."""
    lines = [
        f"# Bigdata.com Triage Queue: {_sanitize_md_cell(manifest.cohort_name)}",
        "",
        f"- **As of (UTC):** `{manifest.as_of_utc.isoformat()}`",
        f"- **Scanned:** {manifest.total_scanned} | **Flagged (`RISK`/`WATCH`):** "
        f"{len(manifest.items)}",
        "- **Runbook:** `docs/bigdata-workflow.md` ([Bigdata.com](https://bigdata.com))",
        "",
        "| Symbol | ISIN | Sector | RISK | WATCH | Next BM | Suggested Skills |",
        "|---|---|---|---|---|---|---|",
    ]
    for item in manifest.items:
        bm_str = item.nearest_board_meeting.isoformat() if item.nearest_board_meeting else "—"
        cells = (
            _sanitize_md_cell(item.symbol),
            _sanitize_md_cell(item.current_isin or "—"),
            _sanitize_md_cell(item.sector_regime),
            _sanitize_md_cell(", ".join(item.risk_codes) or "—"),
            _sanitize_md_cell(", ".join(item.watch_codes) or "—"),
            _sanitize_md_cell(bm_str),
            _sanitize_md_cell(", ".join(item.suggested_skills)),
        )
        lines.append(f"| {' | '.join(cells)} |")
    if not manifest.items:
        lines.append("| *(none)* | — | — | — | — | — | — |")
    return "\n".join(lines)

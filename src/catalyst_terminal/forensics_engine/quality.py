"""Duration-matched earnings quality and banking-ratio calculators (zero .fillna)."""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, timedelta

from catalyst_terminal.forensics_engine.contracts import (
    ForensicFlag,
    ForensicFlagSeverity,
    ForensicsThresholds,
    MetricAvailability,
    MetricResult,
    SectorRegime,
)
from catalyst_terminal.nse_client.contracts import ConsolidationScope, XbrlFactRecord
from catalyst_terminal.pit_store.queries import StoredFiling

_STANDALONE_MAX_DAYS = 95
_DELTA_DAYS_TOLERANCE = 5
_OPENING_ASSET_WINDOW_DAYS = 3

_Q1_Q3_TOKENS: tuple[str, ...] = ("first", "q1", "1st", "third", "q3", "3rd")


@dataclass(frozen=True, slots=True)
class QualityEvaluation:
    """Computed quality & banking metrics plus evidence flags."""

    cfo_to_pat: MetricResult
    cash_flow_accrual_ratio: MetricResult
    dso_days: MetricResult
    inventory_days: MetricResult
    debt_to_equity: MetricResult
    interest_coverage: MetricResult
    gross_npa_ratio: MetricResult
    return_on_assets: MetricResult
    consol_standalone_cfo_gap_inr: MetricResult
    flags: tuple[ForensicFlag, ...]


def _unavailable(
    name: str,
    availability: MetricAvailability,
    detail: str,
    *,
    period_start: date | None = None,
    period_end: date | None = None,
    duration_days: int | None = None,
) -> MetricResult:
    return MetricResult(
        name=name,
        value=None,
        availability=availability,
        period_start=period_start,
        period_end=period_end,
        duration_days=duration_days,
        detail=detail,
    )


def _is_finite_num(val: float | int | None) -> bool:
    return (
        val is not None
        and not isinstance(val, bool)
        and isinstance(val, (int, float))
        and math.isfinite(val)
    )


def _duration_facts(filing: StoredFiling, tag: str) -> list[XbrlFactRecord]:
    return [
        f
        for f in filing.facts
        if f.tag == tag
        and _is_finite_num(f.numeric_value)
        and f.period_start is not None
        and f.period_end is not None
        and f.duration_days is not None
        and not isinstance(f.duration_days, bool)
        and f.duration_days > 0
    ]


def _pick_cumulative_fact(filing: StoredFiling, tag: str) -> XbrlFactRecord | None:
    cands = _duration_facts(filing, tag)
    if not cands:
        return None
    if filing.period_end is not None:
        at_primary = [f for f in cands if f.period_end == filing.period_end]
        if at_primary:
            return max(at_primary, key=lambda f: f.duration_days or 0)
    return max(cands, key=lambda f: (f.period_end or date.min, f.duration_days or 0))


def _pick_quarter_preferred_fact(filing: StoredFiling, tag: str) -> XbrlFactRecord | None:
    cands = _duration_facts(filing, tag)
    if not cands:
        return None
    if filing.period_end is not None:
        at_latest = [f for f in cands if f.period_end == filing.period_end]
        if not at_latest:
            latest_end = max(f.period_end for f in cands if f.period_end is not None)
            at_latest = [f for f in cands if f.period_end == latest_end]
    else:
        latest_end = max(f.period_end for f in cands if f.period_end is not None)
        at_latest = [f for f in cands if f.period_end == latest_end]
    standalone = [f for f in at_latest if (f.duration_days or 0) <= _STANDALONE_MAX_DAYS]
    if standalone:
        return min(standalone, key=lambda f: f.duration_days or 0)
    return max(at_latest, key=lambda f: f.duration_days or 0)


def _get_matching_duration_fact(
    filing: StoredFiling,
    tag: str,
    *,
    start: date,
    end: date,
) -> XbrlFactRecord | None:
    for f in _duration_facts(filing, tag):
        if f.period_start == start and f.period_end == end:
            return f
    return None


def _get_instant_fact(filing: StoredFiling, tag: str, instant: date) -> XbrlFactRecord | None:
    for f in filing.facts:
        if f.tag == tag and _is_finite_num(f.numeric_value) and f.instant == instant:
            return f
    return None


def _find_opening_assets(
    filings: Sequence[StoredFiling],
    period_start: date,
) -> XbrlFactRecord | None:
    window_low = period_start - timedelta(days=_OPENING_ASSET_WINDOW_DAYS)
    matches: list[tuple[date, float, XbrlFactRecord]] = []
    for filing in filings:
        avail_ts = filing.effective_available_at_utc.timestamp() if (
            filing.effective_available_at_utc is not None
        ) else 0.0
        for f in filing.facts:
            if (
                f.tag == "Assets"
                and _is_finite_num(f.numeric_value)
                and f.instant is not None
                and window_low <= f.instant <= period_start
            ):
                matches.append((f.instant, avail_ts, f))
    if not matches:
        return None
    return max(matches, key=lambda item: (item[0], item[1]))[2]


def _is_q1_or_q3_omitted(filing: StoredFiling) -> bool:
    rq = (filing.reporting_quarter or "").strip().lower()
    if rq:
        if "half" in rq:
            return False
        return any(tok in rq for tok in _Q1_Q3_TOKENS)
    durations = [
        f.duration_days for f in filing.facts if f.duration_days is not None and f.duration_days > 0
    ]
    if durations:
        return max(durations) <= _STANDALONE_MAX_DAYS
    return False


def _comparable_duration(curr: MetricResult, prev: MetricResult) -> bool:
    if (
        curr.value is None
        or prev.value is None
        or curr.duration_days is None
        or prev.duration_days is None
    ):
        return False
    return abs(curr.duration_days - prev.duration_days) <= _DELTA_DAYS_TOLERANCE


def _compute_indas_cfo_and_accrual(
    primary: StoredFiling,
    all_filings: Sequence[StoredFiling],
    thresholds: ForensicsThresholds,
) -> tuple[MetricResult, MetricResult, list[ForensicFlag]]:
    flags: list[ForensicFlag] = []
    cfo = _pick_cumulative_fact(primary, "CashFlowsFromUsedInOperatingActivities")
    if (
        cfo is None
        or cfo.numeric_value is None
        or cfo.period_start is None
        or cfo.period_end is None
    ):
        avail = (
            MetricAvailability.UNAVAILABLE_Q1_Q3_OMITTED
            if _is_q1_or_q3_omitted(primary)
            else MetricAvailability.UNAVAILABLE_MISSING_FACT
        )
        msg = (
            "CFO omitted in Q1/Q3 Reg 33 filing"
            if avail == MetricAvailability.UNAVAILABLE_Q1_Q3_OMITTED
            else "CFO fact absent"
        )
        return (
            _unavailable("cfo_to_pat", avail, msg, period_end=primary.period_end),
            _unavailable("cash_flow_accrual_ratio", avail, msg, period_end=primary.period_end),
            flags,
        )

    pat = _get_matching_duration_fact(
        primary,
        "ProfitLossForPeriod",
        start=cfo.period_start,
        end=cfo.period_end,
    )
    if pat is None or pat.numeric_value is None:
        has_other = bool(_duration_facts(primary, "ProfitLossForPeriod"))
        avail = (
            MetricAvailability.UNAVAILABLE_DURATION_MISMATCH
            if has_other
            else MetricAvailability.UNAVAILABLE_MISSING_FACT
        )
        msg = "No ProfitLossForPeriod matching CFO span"
        return (
            _unavailable(
                "cfo_to_pat",
                avail,
                msg,
                period_start=cfo.period_start,
                period_end=cfo.period_end,
                duration_days=cfo.duration_days,
            ),
            _unavailable(
                "cash_flow_accrual_ratio",
                avail,
                msg,
                period_start=cfo.period_start,
                period_end=cfo.period_end,
                duration_days=cfo.duration_days,
            ),
            flags,
        )

    dur = cfo.duration_days or 0
    if pat.numeric_value <= 0.0:
        cfo_pat_res = _unavailable(
            "cfo_to_pat",
            MetricAvailability.UNAVAILABLE_ZERO_DENOMINATOR,
            f"Non-positive PAT ({pat.numeric_value:.0f})",
            period_start=cfo.period_start,
            period_end=cfo.period_end,
            duration_days=dur,
        )
    else:
        ratio = cfo.numeric_value / pat.numeric_value
        cfo_pat_res = MetricResult(
            name="cfo_to_pat",
            value=ratio,
            availability=MetricAvailability.AVAILABLE,
            period_start=cfo.period_start,
            period_end=cfo.period_end,
            duration_days=dur,
            detail=f"CFO={cfo.numeric_value:.0f} / PAT={pat.numeric_value:.0f}",
        )
        if ratio < thresholds.cfo_pat_risk_min:
            flags.append(
                ForensicFlag(
                    "LOW_CFO_TO_PAT",
                    ForensicFlagSeverity.RISK,
                    f"CFO/PAT {ratio:.2f} < {thresholds.cfo_pat_risk_min:.2f}",
                    period_end=cfo.period_end,
                    source_seq_id=primary.seq_id,
                )
            )
        elif ratio < thresholds.cfo_pat_watch_min:
            flags.append(
                ForensicFlag(
                    "LOW_CFO_TO_PAT",
                    ForensicFlagSeverity.WATCH,
                    f"CFO/PAT {ratio:.2f} < {thresholds.cfo_pat_watch_min:.2f}",
                    period_end=cfo.period_end,
                    source_seq_id=primary.seq_id,
                )
            )

    close_assets = _get_instant_fact(primary, "Assets", cfo.period_end)
    open_assets = _find_opening_assets(all_filings, cfo.period_start)
    if (
        close_assets is None
        or close_assets.numeric_value is None
        or open_assets is None
        or open_assets.numeric_value is None
        or dur <= 0
    ):
        accrual_res = _unavailable(
            "cash_flow_accrual_ratio",
            MetricAvailability.UNAVAILABLE_MISSING_FACT,
            "Requires Assets at period_end and opening instant in [period_start-3d, period_start]",
            period_start=cfo.period_start,
            period_end=cfo.period_end,
            duration_days=dur,
        )
    else:
        avg_assets = (open_assets.numeric_value + close_assets.numeric_value) / 2.0
        if avg_assets <= 0.0:
            accrual_res = _unavailable(
                "cash_flow_accrual_ratio",
                MetricAvailability.UNAVAILABLE_ZERO_DENOMINATOR,
                "Average Assets <= 0",
                period_start=cfo.period_start,
                period_end=cfo.period_end,
                duration_days=dur,
            )
        else:
            raw_acc = (pat.numeric_value - cfo.numeric_value) / avg_assets
            ann_acc = raw_acc * (365.0 / float(dur))
            accrual_res = MetricResult(
                name="cash_flow_accrual_ratio",
                value=ann_acc,
                availability=MetricAvailability.AVAILABLE,
                period_start=cfo.period_start,
                period_end=cfo.period_end,
                duration_days=dur,
                detail=(
                    f"annualized={ann_acc:+.4f} (raw={raw_acc:+.4f}, "
                    f"open={open_assets.instant}, close={close_assets.instant})"
                ),
            )
            if ann_acc > thresholds.accrual_risk_ratio:
                flags.append(
                    ForensicFlag(
                        "HIGH_ACCRUALS",
                        ForensicFlagSeverity.RISK,
                        f"Annualized accrual {ann_acc:+.2%} > {thresholds.accrual_risk_ratio:.0%}",
                        period_end=cfo.period_end,
                        source_seq_id=primary.seq_id,
                    )
                )
            elif ann_acc > thresholds.accrual_watch_ratio:
                flags.append(
                    ForensicFlag(
                        "HIGH_ACCRUALS",
                        ForensicFlagSeverity.WATCH,
                        f"Annualized accrual {ann_acc:+.2%} > {thresholds.accrual_watch_ratio:.0%}",
                        period_end=cfo.period_end,
                        source_seq_id=primary.seq_id,
                    )
                )
    return cfo_pat_res, accrual_res, flags


def _compute_dso(filing: StoredFiling) -> MetricResult:
    rev = _pick_quarter_preferred_fact(filing, "RevenueFromOperations")
    if (
        rev is None
        or rev.numeric_value is None
        or rev.period_end is None
        or rev.duration_days is None
    ):
        return _unavailable(
            "dso_days",
            MetricAvailability.UNAVAILABLE_MISSING_FACT,
            "RevenueFromOperations absent",
            period_end=filing.period_end,
        )
    if rev.numeric_value <= 0.0:
        return _unavailable(
            "dso_days",
            MetricAvailability.UNAVAILABLE_ZERO_DENOMINATOR,
            "Non-positive RevenueFromOperations",
            period_start=rev.period_start,
            period_end=rev.period_end,
            duration_days=rev.duration_days,
        )
    recv = _get_instant_fact(filing, "TradeReceivablesCurrent", rev.period_end)
    if recv is None or recv.numeric_value is None:
        avail = (
            MetricAvailability.UNAVAILABLE_Q1_Q3_OMITTED
            if _is_q1_or_q3_omitted(filing)
            else MetricAvailability.UNAVAILABLE_MISSING_FACT
        )
        return _unavailable(
            "dso_days",
            avail,
            "TradeReceivablesCurrent instant absent",
            period_start=rev.period_start,
            period_end=rev.period_end,
            duration_days=rev.duration_days,
        )
    dso = (recv.numeric_value / rev.numeric_value) * float(rev.duration_days)
    return MetricResult(
        name="dso_days",
        value=dso,
        availability=MetricAvailability.AVAILABLE,
        period_start=rev.period_start,
        period_end=rev.period_end,
        duration_days=rev.duration_days,
        detail=f"TradeReceivablesCurrent={recv.numeric_value:.0f}, Rev={rev.numeric_value:.0f}",
    )


def _compute_leverage_and_icr(
    filing: StoredFiling,
    thresholds: ForensicsThresholds,
) -> tuple[MetricResult, MetricResult, list[ForensicFlag]]:
    flags: list[ForensicFlag] = []
    if filing.period_end is None:
        missing = _unavailable(
            "debt_to_equity", MetricAvailability.UNAVAILABLE_MISSING_FACT, "No period_end"
        )
        missing_icr = _unavailable(
            "interest_coverage", MetricAvailability.UNAVAILABLE_MISSING_FACT, "No period_end"
        )
        return missing, missing_icr, flags

    assets_inst = _get_instant_fact(filing, "Assets", filing.period_end)
    bc = _get_instant_fact(filing, "BorrowingsCurrent", filing.period_end)
    bnc = _get_instant_fact(filing, "BorrowingsNoncurrent", filing.period_end)
    eq_tag = "Equity"
    eq = _get_instant_fact(filing, "Equity", filing.period_end)
    if eq is None:
        eq_tag = "EquityAttributableToOwnersOfParent"
        eq = _get_instant_fact(filing, eq_tag, filing.period_end)

    has_full_bs = assets_inst is not None and assets_inst.numeric_value is not None
    bc_val = bc.numeric_value if (bc is not None and bc.numeric_value is not None) else None
    bnc_val = bnc.numeric_value if (bnc is not None and bnc.numeric_value is not None) else None
    borr_note = ""
    if bc_val is not None and bnc_val is not None:
        total_debt: float | None = bc_val + bnc_val
    elif has_full_bs and (bc_val is not None or bnc_val is not None):
        total_debt = (bc_val or 0.0) + (bnc_val or 0.0)
        omitted = "BorrowingsNoncurrent" if bnc_val is None else "BorrowingsCurrent"
        borr_note = f"; {omitted} omitted on full BS -> 0"
    else:
        total_debt = None

    if total_debt is None or eq is None or eq.numeric_value is None:
        avail = (
            MetricAvailability.UNAVAILABLE_Q1_Q3_OMITTED
            if _is_q1_or_q3_omitted(filing)
            else MetricAvailability.UNAVAILABLE_MISSING_FACT
        )
        de_res = _unavailable(
            "debt_to_equity",
            avail,
            "Borrowings or Equity instant absent",
            period_end=filing.period_end,
        )
    elif eq.numeric_value <= 0.0:
        de_res = _unavailable(
            "debt_to_equity",
            MetricAvailability.UNAVAILABLE_ZERO_DENOMINATOR,
            f"Non-positive {eq_tag}",
            period_end=filing.period_end,
        )
    else:
        de_val = total_debt / eq.numeric_value
        de_res = MetricResult(
            name="debt_to_equity",
            value=de_val,
            availability=MetricAvailability.AVAILABLE,
            period_end=filing.period_end,
            detail=(
                f"TotalDebt={total_debt:.0f} / {eq_tag}={eq.numeric_value:.0f} "
                f"(XBRL ratio ignored{borr_note})"
            ),
        )
        if de_val > thresholds.de_risk_ratio:
            flags.append(
                ForensicFlag(
                    "HIGH_DEBT_TO_EQUITY",
                    ForensicFlagSeverity.RISK,
                    f"Computed D/E {de_val:.2f}x > {thresholds.de_risk_ratio:.2f}x",
                    period_end=filing.period_end,
                    source_seq_id=filing.seq_id,
                )
            )
        elif de_val > thresholds.de_watch_ratio:
            flags.append(
                ForensicFlag(
                    "HIGH_DEBT_TO_EQUITY",
                    ForensicFlagSeverity.WATCH,
                    f"Computed D/E {de_val:.2f}x > {thresholds.de_watch_ratio:.2f}x",
                    period_end=filing.period_end,
                    source_seq_id=filing.seq_id,
                )
            )

    pbt = _pick_quarter_preferred_fact(filing, "ProfitBeforeTax")
    if (
        pbt is None
        or pbt.numeric_value is None
        or pbt.period_start is None
        or pbt.period_end is None
    ):
        icr_res = _unavailable(
            "interest_coverage",
            MetricAvailability.UNAVAILABLE_MISSING_FACT,
            "ProfitBeforeTax absent",
            period_end=filing.period_end,
        )
    else:
        fc = _get_matching_duration_fact(
            filing, "FinanceCosts", start=pbt.period_start, end=pbt.period_end
        )
        if fc is None or fc.numeric_value is None:
            icr_res = _unavailable(
                "interest_coverage",
                MetricAvailability.UNAVAILABLE_MISSING_FACT,
                "Matching FinanceCosts span absent",
                period_start=pbt.period_start,
                period_end=pbt.period_end,
                duration_days=pbt.duration_days,
            )
        elif fc.numeric_value <= 0.0:
            icr_res = _unavailable(
                "interest_coverage",
                MetricAvailability.UNAVAILABLE_ZERO_DENOMINATOR,
                "FinanceCosts <= 0",
                period_start=pbt.period_start,
                period_end=pbt.period_end,
                duration_days=pbt.duration_days,
            )
        else:
            icr = (pbt.numeric_value + fc.numeric_value) / fc.numeric_value
            icr_res = MetricResult(
                name="interest_coverage",
                value=icr,
                availability=MetricAvailability.AVAILABLE,
                period_start=pbt.period_start,
                period_end=pbt.period_end,
                duration_days=pbt.duration_days,
                detail=(
                    f"(PBT+FC)={(pbt.numeric_value + fc.numeric_value):.0f} / "
                    f"FC={fc.numeric_value:.0f}"
                ),
            )
            if icr < thresholds.icr_risk_min:
                flags.append(
                    ForensicFlag(
                        "LOW_INTEREST_COVERAGE",
                        ForensicFlagSeverity.RISK,
                        f"ICR {icr:.2f}x < {thresholds.icr_risk_min:.2f}x",
                        period_end=pbt.period_end,
                        source_seq_id=filing.seq_id,
                    )
                )
            elif icr < thresholds.icr_watch_min:
                flags.append(
                    ForensicFlag(
                        "LOW_INTEREST_COVERAGE",
                        ForensicFlagSeverity.WATCH,
                        f"ICR {icr:.2f}x < {thresholds.icr_watch_min:.2f}x",
                        period_end=pbt.period_end,
                        source_seq_id=filing.seq_id,
                    )
                )
    return de_res, icr_res, flags


def _compute_banking_metrics(
    primary: StoredFiling,
    prior_filings: Sequence[StoredFiling],
    thresholds: ForensicsThresholds,
) -> tuple[MetricResult, MetricResult, list[ForensicFlag]]:
    flags: list[ForensicFlag] = []
    gnpa_f = _pick_quarter_preferred_fact(primary, "PercentageOfGrossNpa")
    roa_f = _pick_quarter_preferred_fact(primary, "ReturnOnAssets")

    if gnpa_f is None or gnpa_f.numeric_value is None:
        gnpa_res = _unavailable(
            "gross_npa_ratio",
            MetricAvailability.UNAVAILABLE_MISSING_FACT,
            "PercentageOfGrossNpa absent",
            period_end=primary.period_end,
        )
    else:
        gnpa_res = MetricResult(
            name="gross_npa_ratio",
            value=gnpa_f.numeric_value,
            availability=MetricAvailability.AVAILABLE,
            period_start=gnpa_f.period_start,
            period_end=gnpa_f.period_end,
            duration_days=gnpa_f.duration_days,
            detail="Banking XBRL PercentageOfGrossNpa (decimal ratio)",
        )
        if gnpa_f.numeric_value >= thresholds.gnpa_risk_ratio:
            flags.append(
                ForensicFlag(
                    "GNPA_HIGH",
                    ForensicFlagSeverity.RISK,
                    f"Gross NPA {gnpa_f.numeric_value:.2%} >= {thresholds.gnpa_risk_ratio:.0%}",
                    period_end=gnpa_f.period_end,
                    source_seq_id=primary.seq_id,
                )
            )
        elif gnpa_f.numeric_value >= thresholds.gnpa_watch_ratio:
            flags.append(
                ForensicFlag(
                    "GNPA_HIGH",
                    ForensicFlagSeverity.WATCH,
                    f"Gross NPA {gnpa_f.numeric_value:.2%} >= {thresholds.gnpa_watch_ratio:.0%}",
                    period_end=gnpa_f.period_end,
                    source_seq_id=primary.seq_id,
                )
            )
        for prev_f in prior_filings:
            if (
                primary.period_end is not None
                and prev_f.period_end is not None
                and prev_f.period_end >= primary.period_end
            ):
                continue
            prev_gnpa = _pick_quarter_preferred_fact(prev_f, "PercentageOfGrossNpa")
            if prev_gnpa is None or prev_gnpa.numeric_value is None:
                continue
            prev_res = MetricResult(
                "gross_npa_ratio",
                prev_gnpa.numeric_value,
                MetricAvailability.AVAILABLE,
                duration_days=prev_gnpa.duration_days,
            )
            if not _comparable_duration(gnpa_res, prev_res):
                continue
            delta = gnpa_f.numeric_value - prev_gnpa.numeric_value
            if delta >= thresholds.gnpa_spike_ratio:
                flags.append(
                    ForensicFlag(
                        "GNPA_RISING",
                        ForensicFlagSeverity.WATCH,
                        f"Gross NPA rose {delta:+.2%}",
                        period_end=gnpa_f.period_end,
                        source_seq_id=primary.seq_id,
                    )
                )
            break

    if roa_f is None or roa_f.numeric_value is None:
        roa_res = _unavailable(
            "return_on_assets",
            MetricAvailability.UNAVAILABLE_MISSING_FACT,
            "ReturnOnAssets absent",
            period_end=primary.period_end,
        )
    else:
        roa_res = MetricResult(
            name="return_on_assets",
            value=roa_f.numeric_value,
            availability=MetricAvailability.AVAILABLE,
            period_start=roa_f.period_start,
            period_end=roa_f.period_end,
            duration_days=roa_f.duration_days,
            detail="Banking XBRL ReturnOnAssets (decimal ratio)",
        )
    return gnpa_res, roa_res, flags


def _compute_consol_standalone_cfo_gap(
    primary: StoredFiling,
    standalone_filings: Sequence[StoredFiling],
    thresholds: ForensicsThresholds,
) -> tuple[MetricResult, list[ForensicFlag]]:
    c_cfo = _pick_cumulative_fact(primary, "CashFlowsFromUsedInOperatingActivities")
    if (
        c_cfo is None
        or c_cfo.numeric_value is None
        or c_cfo.period_start is None
        or c_cfo.period_end is None
    ):
        return (
            _unavailable(
                "consol_standalone_cfo_gap_inr",
                MetricAvailability.UNAVAILABLE_MISSING_FACT,
                "Consolidated CFO absent",
                period_end=primary.period_end,
            ),
            [],
        )
    sa_match: XbrlFactRecord | None = None
    for sa_f in standalone_filings:
        if sa_f.consolidation_scope != ConsolidationScope.STANDALONE:
            continue
        if (
            primary.period_end is not None
            and sa_f.period_end is not None
            and sa_f.period_end != primary.period_end
        ):
            continue
        cand = _get_matching_duration_fact(
            sa_f,
            "CashFlowsFromUsedInOperatingActivities",
            start=c_cfo.period_start,
            end=c_cfo.period_end,
        )
        if cand is not None and cand.numeric_value is not None:
            sa_match = cand
            break
    if sa_match is None or sa_match.numeric_value is None:
        return (
            _unavailable(
                "consol_standalone_cfo_gap_inr",
                MetricAvailability.UNAVAILABLE_MISSING_FACT,
                "No matched Standalone CFO span",
                period_start=c_cfo.period_start,
                period_end=c_cfo.period_end,
                duration_days=c_cfo.duration_days,
            ),
            [],
        )
    gap = c_cfo.numeric_value - sa_match.numeric_value
    abs_gap = abs(gap)
    denom = max(abs(c_cfo.numeric_value), abs(sa_match.numeric_value))
    gap_res = MetricResult(
        name="consol_standalone_cfo_gap_inr",
        value=gap,
        availability=MetricAvailability.AVAILABLE,
        period_start=c_cfo.period_start,
        period_end=c_cfo.period_end,
        duration_days=c_cfo.duration_days,
        detail=f"Consol={c_cfo.numeric_value:.0f} vs Standalone={sa_match.numeric_value:.0f}",
    )
    flags: list[ForensicFlag] = []
    opposite_sign = (c_cfo.numeric_value > 0.0 and sa_match.numeric_value < 0.0) or (
        c_cfo.numeric_value < 0.0 and sa_match.numeric_value > 0.0
    )
    if abs_gap >= thresholds.min_cfo_divergence_inr:
        if opposite_sign:
            flags.append(
                ForensicFlag(
                    "CONSOL_STANDALONE_CFO_DIVERGENCE",
                    ForensicFlagSeverity.RISK,
                    f"Opposite-sign CFO gap {gap / 1e7:+.1f} Cr (Consol vs Standalone)",
                    period_end=c_cfo.period_end,
                    source_seq_id=primary.seq_id,
                )
            )
        elif (
            gap < 0.0
            and denom > 0.0
            and (abs_gap / denom) >= thresholds.consol_standalone_cfo_gap_ratio
        ):
            flags.append(
                ForensicFlag(
                    "CONSOL_STANDALONE_CFO_DIVERGENCE",
                    ForensicFlagSeverity.WATCH,
                    f"Consol CFO below Standalone by {abs_gap / denom:.0%} ({gap / 1e7:+.1f} Cr)",
                    period_end=c_cfo.period_end,
                    source_seq_id=primary.seq_id,
                )
            )
    return gap_res, flags


def evaluate_quality(
    *,
    sector_regime: SectorRegime,
    filings: Sequence[StoredFiling],
    standalone_filings: Sequence[StoredFiling],
    thresholds: ForensicsThresholds,
) -> QualityEvaluation:
    """Compute sector-aware earnings-quality metrics without mixing durations or scopes."""
    inv_res = _unavailable(
        "inventory_days",
        MetricAvailability.UNAVAILABLE_MISSING_FACT,
        "Inventories tag not yet in nse-client v1 curated XBRL list",
    )
    if sector_regime != SectorRegime.INDAS_CORPORATE:

        def _exempt(name: str) -> MetricResult:
            return _unavailable(
                name,
                MetricAvailability.EXEMPT_SECTOR,
                f"Exempt under {sector_regime.value}",
            )

        flags = [
            ForensicFlag(
                sector_regime.value,
                ForensicFlagSeverity.INFO,
                f"Ind-AS CFO/DSO/D-E checks exempted for {sector_regime.value}",
                period_end=filings[0].period_end if filings else None,
                source_seq_id=filings[0].seq_id if filings else None,
            )
        ]
        if sector_regime == SectorRegime.SECTOR_EXEMPT_BANKING and filings:
            gnpa, roa, b_flags = _compute_banking_metrics(filings[0], filings[1:], thresholds)
            flags.extend(b_flags)
        else:
            gnpa = _exempt("gross_npa_ratio")
            roa = _exempt("return_on_assets")
        return QualityEvaluation(
            cfo_to_pat=_exempt("cfo_to_pat"),
            cash_flow_accrual_ratio=_exempt("cash_flow_accrual_ratio"),
            dso_days=_exempt("dso_days"),
            inventory_days=_exempt("inventory_days"),
            debt_to_equity=_exempt("debt_to_equity"),
            interest_coverage=_exempt("interest_coverage"),
            gross_npa_ratio=gnpa,
            return_on_assets=roa,
            consol_standalone_cfo_gap_inr=_exempt("consol_standalone_cfo_gap_inr"),
            flags=tuple(flags),
        )

    if not filings:

        def _miss(name: str) -> MetricResult:
            return _unavailable(
                name,
                MetricAvailability.UNAVAILABLE_MISSING_FACT,
                "No financial filings available",
            )

        return QualityEvaluation(
            cfo_to_pat=_miss("cfo_to_pat"),
            cash_flow_accrual_ratio=_miss("cash_flow_accrual_ratio"),
            dso_days=_miss("dso_days"),
            inventory_days=inv_res,
            debt_to_equity=_miss("debt_to_equity"),
            interest_coverage=_miss("interest_coverage"),
            gross_npa_ratio=_miss("gross_npa_ratio"),
            return_on_assets=_miss("return_on_assets"),
            consol_standalone_cfo_gap_inr=_miss("consol_standalone_cfo_gap_inr"),
            flags=(),
        )

    primary = filings[0]
    corp_flags: list[ForensicFlag] = []
    cfo_pat, accrual, acc_flags = _compute_indas_cfo_and_accrual(primary, filings, thresholds)
    corp_flags.extend(acc_flags)
    dso = _compute_dso(primary)
    if dso.value is not None:
        if dso.value > thresholds.dso_watch_days:
            corp_flags.append(
                ForensicFlag(
                    "HIGH_DSO",
                    ForensicFlagSeverity.WATCH,
                    f"DSO {dso.value:.1f}d > {thresholds.dso_watch_days:.0f}d",
                    period_end=dso.period_end,
                    source_seq_id=primary.seq_id,
                )
            )
        for prev_f in filings[1:]:
            if (
                primary.period_end is not None
                and prev_f.period_end is not None
                and prev_f.period_end >= primary.period_end
            ):
                continue
            prev_dso = _compute_dso(prev_f)
            if prev_dso.value is None or not _comparable_duration(dso, prev_dso):
                continue
            if dso.value - prev_dso.value >= thresholds.dso_spike_days:
                corp_flags.append(
                    ForensicFlag(
                        "DSO_SPIKE",
                        ForensicFlagSeverity.WATCH,
                        f"DSO jumped {(dso.value - prev_dso.value):+.1f}d",
                        period_end=dso.period_end,
                        source_seq_id=primary.seq_id,
                    )
                )
            break
    de_res, icr_res, lev_flags = _compute_leverage_and_icr(primary, thresholds)
    corp_flags.extend(lev_flags)
    gap_res, gap_flags = _compute_consol_standalone_cfo_gap(primary, standalone_filings, thresholds)
    corp_flags.extend(gap_flags)
    return QualityEvaluation(
        cfo_to_pat=cfo_pat,
        cash_flow_accrual_ratio=accrual,
        dso_days=dso,
        inventory_days=inv_res,
        debt_to_equity=de_res,
        interest_coverage=icr_res,
        gross_npa_ratio=_unavailable(
            "gross_npa_ratio", MetricAvailability.EXEMPT_SECTOR, "Banking metric only"
        ),
        return_on_assets=_unavailable(
            "return_on_assets", MetricAvailability.EXEMPT_SECTOR, "Banking metric only"
        ),
        consol_standalone_cfo_gap_inr=gap_res,
        flags=tuple(corp_flags),
    )

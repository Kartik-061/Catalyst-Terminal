"""Pre-registered H0/B0 + H1..H5 ablation matrix and de-duplicated Event Study runner."""

from __future__ import annotations

import hashlib
import json
import math
import statistics
from collections.abc import Mapping, Sequence
from dataclasses import asdict, is_dataclass
from datetime import UTC, date, datetime, time
from enum import Enum
from typing import Any, Literal

from catalyst_terminal.ablation_audit.contracts import (
    DEFAULT_STRESS_MULTIPLIERS,
    HYPOTHESIS_SPEC_VERSION,
    PREREGISTERED_N_HYPOTHESES,
    SHORT_WINDOW_MIN_DAYS,
    AblationAuditReport,
    AblationValidationError,
    BenchmarkBar,
    BenchmarkSeries,
    DataIntegrityReport,
    EventHorizonSummary,
    EventStudyObservation,
    EventStudyResult,
    ExecutionFrictionConfig,
    HypothesisId,
    HypothesisResult,
    HypothesisVerdict,
    OhlcvBar,
    QuarantinedSymbol,
    StressScenarioResult,
    VerdictTag,
)
from catalyst_terminal.ablation_audit.ohlcv import validate_split_continuity
from catalyst_terminal.ablation_audit.portfolio import (
    DeferredEntry,
    RebalancePlan,
    simulate_portfolio_stress,
)
from catalyst_terminal.ablation_audit.statistics import circular_block_bootstrap_test
from catalyst_terminal.forensics_engine import (
    CompanyForensicReport,
    ForensicFlagSeverity,
    ForensicsThresholds,
    ForensicsValidationError,
    align_filing_to_nse_bars,
    evaluate_company_snapshot,
)
from catalyst_terminal.forensics_engine.contracts import DEFAULT_THRESHOLDS
from catalyst_terminal.forensics_engine.events import NSE_CLOSE_IST
from catalyst_terminal.nse_client.contracts import (
    IST,
    ConsolidationScope,
    FilingRevisionType,
    normalize_nse_symbol,
)
from catalyst_terminal.pit_store import PitStore, StoredFiling

_H1_QUALITY_RISK_CODES: frozenset[str] = frozenset(
    {"LOW_CFO_TO_PAT", "HIGH_ACCRUALS", "HIGH_DEBT_TO_EQUITY"}
)
_H2_GOVERNANCE_RISK_CODES: frozenset[str] = frozenset(
    {
        "PROMOTER_PLEDGE_HIGH",
        "AUDITOR_RESIGNATION",
        "CREDIT_RATING_DOWNGRADE",
        "DEFAULT_OR_DEBT_STRESS",
        "REVISION_CHURN_HIGH",
    }
)
_H2_GOVERNANCE_WATCH_CODES: frozenset[str] = frozenset({"INSIDER_CLUSTER_SELLING"})
_EVENT_STUDY_IGNORED_CALENDAR_CODES: frozenset[str] = frozenset(
    {"PRE_EARNINGS_BINARY_RISK", "PRE_EARNINGS_UPCOMING"}
)
_REACTION_OFFSETS: tuple[int, ...] = (0, 1, 2, 3, 4, 5)
_DRIFT_OFFSETS: tuple[int, ...] = (5, 20)


def _json_default(obj: Any) -> Any:
    if isinstance(obj, Enum):
        return obj.value
    if isinstance(obj, (date, datetime)):
        return obj.isoformat()
    if isinstance(obj, frozenset):
        return sorted(obj)
    if is_dataclass(obj) and not isinstance(obj, type):
        return asdict(obj)
    raise TypeError(f"Unsupported type for JSON serialization: {type(obj).__name__}")


def _thresholds_sha256(thresholds: ForensicsThresholds) -> str:
    canonical = json.dumps(asdict(thresholds), sort_keys=True, default=_json_default)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _evaluate_symbol_as_of(
    store: PitStore,
    symbol: str,
    as_of_utc: datetime,
    thresholds: ForensicsThresholds,
) -> CompanyForensicReport:
    consol_snap = store.query_as_of(
        symbol,
        as_of_utc,
        consolidation_scope=ConsolidationScope.CONSOLIDATED,
    )
    sa_snap = store.query_as_of(
        symbol,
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

    prior_pledge = store.get_prior_pledge(symbol, as_of_utc=as_of_utc)
    rev_count = store.count_recent_revisions(
        symbol,
        as_of_utc=as_of_utc,
        lookback_days=thresholds.revision_churn_lookback_days,
        consolidation_scope=scope_used,
    )
    return evaluate_company_snapshot(
        primary_snap,
        standalone_snapshot=compare_sa,
        prior_pledge=prior_pledge,
        revision_count_180d=rev_count,
        thresholds=thresholds,
        scope_label_override=scope_override,
    )


def _month_end_signals(trading_dates: Sequence[date]) -> tuple[tuple[date, date], ...]:
    signals: list[tuple[date, date]] = []
    for idx in range(len(trading_dates) - 1):
        cur = trading_dates[idx]
        nxt = trading_dates[idx + 1]
        if (cur.year, cur.month) != (nxt.year, nxt.month):
            signals.append((cur, nxt))
    return tuple(signals)


def _is_h1_excluded(report: CompanyForensicReport) -> bool:
    return any(
        f.severity == ForensicFlagSeverity.RISK and f.code in _H1_QUALITY_RISK_CODES
        for f in report.flags
    )


def _is_h2_excluded(report: CompanyForensicReport) -> bool:
    return any(
        (f.severity == ForensicFlagSeverity.RISK and f.code in _H2_GOVERNANCE_RISK_CODES)
        or (f.severity == ForensicFlagSeverity.WATCH and f.code in _H2_GOVERNANCE_WATCH_CODES)
        for f in report.flags
    )


def _pre_earnings_meeting_date(report: CompanyForensicReport) -> date | None:
    for f in report.flags:
        if f.severity == ForensicFlagSeverity.RISK and f.code == "PRE_EARNINGS_BINARY_RISK":
            return f.period_end
    return None


def _dedupe_filings(
    filings: Sequence[StoredFiling],
) -> tuple[tuple[StoredFiling, ...], int]:
    chosen: dict[tuple[str, date | None, date, FilingRevisionType], StoredFiling] = {}
    deduped = 0
    for filing in filings:
        eff_utc = filing.effective_available_at_utc
        if eff_utc is None:
            continue
        release_ist = eff_utc.astimezone(IST).date()
        key = (filing.symbol, filing.period_end, release_ist, filing.revision_type)
        prev = chosen.get(key)
        if prev is None:
            chosen[key] = filing
        else:
            deduped += 1
            if (
                prev.consolidation_scope != ConsolidationScope.CONSOLIDATED
                and filing.consolidation_scope == ConsolidationScope.CONSOLIDATED
            ):
                chosen[key] = filing
    ordered = sorted(
        chosen.values(),
        key=lambda f: (
            f.effective_available_at_utc.isoformat() if f.effective_available_at_utc else "",
            f.symbol,
            f.seq_id,
        ),
    )
    return tuple(ordered), deduped


def _run_event_study(
    *,
    store: PitStore,
    filings_in_window: Sequence[StoredFiling],
    bar_lookup: Mapping[str, Mapping[date, OhlcvBar]],
    bench_by_date: Mapping[date, BenchmarkBar],
    trading_dates: Sequence[date],
    thresholds: ForensicsThresholds,
) -> EventStudyResult:
    deduped_filings, deduped_count = _dedupe_filings(filings_in_window)
    date_index = {d: i for i, d in enumerate(trading_dates)}
    observations: list[EventStudyObservation] = []
    skipped_anchor = 0
    skipped_bench = 0

    for filing in deduped_filings:
        eff_utc = filing.effective_available_at_utc
        if eff_utc is None:
            continue
        try:
            align = align_filing_to_nse_bars(eff_utc, trading_dates)
        except ForensicsValidationError:
            skipped_anchor += 1
            continue

        r_idx = date_index.get(align.event_reaction_date)
        a_idx = date_index.get(align.actionable_entry_date)
        if r_idx is None or a_idx is None or r_idx < 1:
            skipped_anchor += 1
            continue

        pre_date = trading_dates[r_idx - 1]
        sym_bars = bar_lookup.get(filing.symbol, {})
        stock_pre = sym_bars.get(pre_date)
        if stock_pre is None:
            skipped_anchor += 1
            continue
        bench_pre = bench_by_date.get(pre_date)
        if bench_pre is None:
            skipped_bench += 1
            continue

        report = _evaluate_symbol_as_of(store, filing.symbol, eff_utc, thresholds)
        bucket_flags = tuple(
            f for f in report.flags if f.code not in _EVENT_STUDY_IGNORED_CALENDAR_CODES
        )
        if any(f.severity == ForensicFlagSeverity.RISK for f in bucket_flags):
            bucket = "RISK"
        elif any(f.severity == ForensicFlagSeverity.WATCH for f in bucket_flags):
            bucket = "WATCH"
        else:
            bucket = "CLEAN_INFO"

        reaction_ars: list[tuple[str, float | None]] = []
        for offset in _REACTION_OFFSETS:
            tgt_idx = r_idx + offset
            label = f"T+{offset}"
            if tgt_idx >= len(trading_dates):
                reaction_ars.append((label, None))
                continue
            tgt_dt = trading_dates[tgt_idx]
            s_tgt = sym_bars.get(tgt_dt)
            b_tgt = bench_by_date.get(tgt_dt)
            if s_tgt is None or b_tgt is None:
                reaction_ars.append((label, None))
            else:
                s_ret = (s_tgt.close / stock_pre.close) - 1.0
                b_ret = (b_tgt.close / bench_pre.close) - 1.0
                reaction_ars.append((label, s_ret - b_ret))

        drift_ars: list[tuple[str, float | None]] = []
        s_entry = sym_bars.get(align.actionable_entry_date)
        b_entry = bench_by_date.get(align.actionable_entry_date)
        b_anchor_px = b_entry.open if (b_entry is not None and b_entry.open is not None) else None
        for offset in _DRIFT_OFFSETS:
            tgt_idx = a_idx + offset
            label = f"OPEN_TO_T+{offset}"
            if (
                s_entry is None
                or b_anchor_px is None
                or tgt_idx >= len(trading_dates)
            ):
                drift_ars.append((label, None))
                continue
            tgt_dt = trading_dates[tgt_idx]
            s_tgt = sym_bars.get(tgt_dt)
            b_tgt = bench_by_date.get(tgt_dt)
            if s_tgt is None or b_tgt is None:
                drift_ars.append((label, None))
            else:
                s_ret = (s_tgt.close / s_entry.open) - 1.0
                b_ret = (b_tgt.close / b_anchor_px) - 1.0
                drift_ars.append((label, s_ret - b_ret))

        observations.append(
            EventStudyObservation(
                symbol=filing.symbol,
                period_end=filing.period_end,
                release_date_ist=eff_utc.astimezone(IST).date(),
                revision_type=filing.revision_type,
                effective_available_at_utc=eff_utc,
                event_reaction_date=align.event_reaction_date,
                actionable_entry_date=align.actionable_entry_date,
                severity_bucket=bucket,
                flag_codes=tuple(f.code for f in report.flags),
                reaction_abnormal_returns=tuple(reaction_ars),
                drift_abnormal_returns=tuple(drift_ars),
            )
        )

    grouped: dict[tuple[str, str], list[float]] = {}
    for obs in observations:
        for label, val in (*obs.reaction_abnormal_returns, *obs.drift_abnormal_returns):
            if val is not None:
                grouped.setdefault((obs.severity_bucket, label), []).append(val)

    summaries = tuple(
        EventHorizonSummary(
            severity_bucket=bucket,
            horizon=horizon,
            n_events=len(vals),
            mean=statistics.mean(vals),
            median=statistics.median(vals),
            hit_rate_negative=sum(1 for v in vals if v < 0.0) / len(vals),
            min_return=min(vals),
            max_return=max(vals),
        )
        for (bucket, horizon), vals in sorted(grouped.items())
    )
    return EventStudyResult(
        observations=tuple(observations),
        summaries=summaries,
        skipped_missing_anchor_count=skipped_anchor,
        skipped_missing_benchmark_count=skipped_bench,
        deduped_count=deduped_count,
    )


def _find_next_post_result_entry(
    *,
    filings_by_symbol: Mapping[str, Sequence[StoredFiling]],
    symbol: str,
    as_of_utc: datetime,
    nearest_meeting_date: date | None,
    expires_before: date | None,
    trading_dates: Sequence[date],
) -> tuple[date, datetime] | None:
    sym_filings = filings_by_symbol.get(symbol, ())
    prior_periods = [
        f.period_end
        for f in sym_filings
        if f.effective_available_at_utc is not None
        and f.effective_available_at_utc <= as_of_utc
        and f.period_end is not None
    ]
    latest_prior_end = max(prior_periods) if prior_periods else None
    for filing in sym_filings:
        eff = filing.effective_available_at_utc
        if eff is None or eff <= as_of_utc:
            continue
        try:
            align = align_filing_to_nse_bars(eff, trading_dates)
        except ForensicsValidationError:
            return None
        if expires_before is not None and align.actionable_entry_date >= expires_before:
            return None
        is_fresh_period = (
            filing.revision_type in {FilingRevisionType.ORIGINAL, FilingRevisionType.NEW}
            and filing.period_end is not None
            and (latest_prior_end is None or filing.period_end > latest_prior_end)
        )
        if nearest_meeting_date is not None and align.event_reaction_date < nearest_meeting_date:
            if not is_fresh_period:
                continue
        elif (
            filing.revision_type == FilingRevisionType.REVISION
            and not is_fresh_period
            and nearest_meeting_date is not None
            and eff.astimezone(IST).date() < nearest_meeting_date
        ):
            continue
        return align.actionable_entry_date, eff
    return None


def _judge_verdict(
    *,
    hypothesis_id: HypothesisId,
    baseline_1x: StressScenarioResult,
    strategy_1x: StressScenarioResult,
    p_adj: float,
    n_days: int,
    is_exploratory: bool,
) -> tuple[HypothesisVerdict, str]:
    if hypothesis_id == HypothesisId.H0_BASELINE:
        return HypothesisVerdict.HYPOTHESIS_REJECTED, "Reference unfiltered baseline B0"
    if n_days < 20:
        return HypothesisVerdict.HYPOTHESIS_REJECTED, "Insufficient paired trading days (<20)"
    b_aft = baseline_1x.after_tax
    h_aft = strategy_1x.after_tax
    sharpe_improved = (
        h_aft.sharpe is not None and b_aft.sharpe is not None and h_aft.sharpe > b_aft.sharpe
    )
    dd_improved = (
        h_aft.max_drawdown > b_aft.max_drawdown
        and h_aft.twr_cagr is not None
        and b_aft.twr_cagr is not None
        and h_aft.twr_cagr >= b_aft.twr_cagr
    )
    if p_adj < 0.05 and (sharpe_improved or dd_improved):
        if is_exploratory:
            return (
                HypothesisVerdict.EXPLORATORY_SIGNAL_UNVERIFIED,
                f"Bonferroni p_adj={p_adj:.4f} < 0.05 on exploratory sample (not proven alpha)",
            )
        return (
            HypothesisVerdict.HYPOTHESIS_SUPPORTED,
            f"Bonferroni p_adj={p_adj:.4f} < 0.05 with improved net after-tax risk/return",
        )
    return (
        HypothesisVerdict.HYPOTHESIS_REJECTED,
        f"Did not clear Bonferroni p_adj < 0.05 (p_adj={p_adj:.4f}) or net Sharpe/DD gate",
    )


def run_preregistered_ablation(
    *,
    store: PitStore,
    bars_by_symbol: Mapping[str, Sequence[OhlcvBar]],
    benchmark: BenchmarkSeries,
    start_date: date,
    end_date: date,
    config: ExecutionFrictionConfig | None = None,
    thresholds: ForensicsThresholds = DEFAULT_THRESHOLDS,
    stress_multipliers: Sequence[float] = DEFAULT_STRESS_MULTIPLIERS,
    block_size: int = 5,
    n_resamples: int = 2000,
    seed: int = 20261231,
    delistings_included: bool = False,
    pit_constituents_supplied: bool = False,
) -> AblationAuditReport:
    """Run locked H0/B0 + H1..H5 pre-registered ablation and Event Study audit."""
    if thresholds != DEFAULT_THRESHOLDS:
        raise AblationValidationError(
            "Pre-registered ablation requires locked DEFAULT_THRESHOLDS (no parameter sweeping)"
        )
    if start_date > end_date:
        raise AblationValidationError("start_date must be <= end_date")
    cfg = config if config is not None else ExecutionFrictionConfig()

    bench_in_window = tuple(
        b for b in benchmark.bars if start_date <= b.session_date <= end_date
    )
    if len(bench_in_window) < 2:
        raise AblationValidationError(
            "benchmark must contain at least 2 sessions within [start_date, end_date]"
        )
    trading_dates = tuple(b.session_date for b in bench_in_window)
    bench_by_date = {b.session_date: b for b in bench_in_window}

    loaded_syms = sorted(bars_by_symbol.keys())
    valid_bars: dict[str, tuple[OhlcvBar, ...]] = {}
    quarantined: list[QuarantinedSymbol] = []
    missing_counts: list[tuple[str, int]] = []
    seen_raw_by_norm: dict[str, str] = {}
    for raw_sym in loaded_syms:
        sym = normalize_nse_symbol(raw_sym)
        if sym in seen_raw_by_norm:
            raise AblationValidationError(
                f"Normalized symbol collision for {sym!r}: "
                f"{seen_raw_by_norm[sym]!r} vs {raw_sym!r}"
            )
        seen_raw_by_norm[sym] = raw_sym
        raw_series = bars_by_symbol[raw_sym]
        if not raw_series:
            quarantined.append(
                QuarantinedSymbol(sym, "EMPTY_SERIES", "No OHLCV bars supplied")
            )
            continue
        check = validate_split_continuity(raw_series)
        if not check.is_valid:
            if check.quarantine is not None:
                quarantined.append(check.quarantine)
            continue
        valid_bars[sym] = check.bars
        present_dates = {b.session_date for b in check.bars}
        missing_n = sum(1 for d in trading_dates if d not in present_dates)
        missing_counts.append((sym, missing_n))

    valid_symbols = tuple(sorted(valid_bars.keys()))
    if not valid_symbols:
        raise AblationValidationError("No valid non-quarantined symbols remain for ablation")

    bar_lookup: dict[str, dict[date, OhlcvBar]] = {
        sym: {b.session_date: b for b in sym_bars} for sym, sym_bars in valid_bars.items()
    }
    data_integrity = DataIntegrityReport(
        loaded_symbols=tuple(loaded_syms),
        valid_symbols=valid_symbols,
        quarantined=tuple(quarantined),
        missing_dates_by_symbol=tuple(missing_counts),
        benchmark_name=benchmark.name,
        benchmark_series_type=benchmark.series_type,
    )

    actual_start = trading_dates[0]
    actual_end = trading_dates[-1]
    window_start_utc = datetime.combine(actual_start, time(0, 0, 0), tzinfo=IST).astimezone(UTC)
    window_end_utc = datetime.combine(actual_end, time(23, 59, 59, 999999), tzinfo=IST).astimezone(
        UTC
    )
    filings_in_window = store.list_financial_filings(
        valid_symbols,
        start_utc=window_start_utc,
        end_utc=window_end_utc,
    )
    filings_by_symbol: dict[str, list[StoredFiling]] = {}
    for filing in filings_in_window:
        filings_by_symbol.setdefault(filing.symbol, []).append(filing)

    event_study = _run_event_study(
        store=store,
        filings_in_window=filings_in_window,
        bar_lookup=bar_lookup,
        bench_by_date=bench_by_date,
        trading_dates=trading_dates,
        thresholds=thresholds,
    )

    signal_pairs = _month_end_signals(trading_dates)
    eval_cache: dict[tuple[str, date], CompanyForensicReport] = {}
    eligible_by_signal: dict[date, tuple[str, ...]] = {}
    for sig_date, _ in signal_pairs:
        as_of_utc = datetime.combine(sig_date, NSE_CLOSE_IST, tzinfo=IST).astimezone(UTC)
        elig = tuple(sym for sym in valid_symbols if sig_date in bar_lookup[sym])
        eligible_by_signal[sig_date] = elig
        for sym in elig:
            eval_cache[(sym, sig_date)] = _evaluate_symbol_as_of(
                store, sym, as_of_utc, thresholds
            )

    specs: tuple[tuple[HypothesisId, str], ...] = (
        (HypothesisId.H0_BASELINE, "Unfiltered equal-weight baseline B0"),
        (HypothesisId.H1_QUALITY, "Earnings Quality Screen (LOW_CFO/ACCRUALS/DE RISK)"),
        (
            HypothesisId.H2_GOVERNANCE,
            "Governance/Distress Screen (Pledge/Auditor/Rating/Default/Churn RISK + Insider WATCH)",
        ),
        (
            HypothesisId.H3_EVENT_DEFERRAL,
            "Event-Window Deferral (PRE_EARNINGS_BINARY_RISK <7d held in 0% cash)",
        ),
        (HypothesisId.H4_QUALITY_GOVERNANCE, "Combined Quality + Governance (H1 + H2)"),
        (HypothesisId.H5_FULL_OVERLAY, "Full Forensic + Event Overlay (H1 + H2 + H3)"),
    )

    span_days = (actual_end - actual_start).days
    is_short_window = span_days < SHORT_WINDOW_MIN_DAYS
    survivorship_caveat = (not delistings_included) or (not pit_constituents_supplied)
    is_exploratory = is_short_window or survivorship_caveat
    markers: list[str] = []
    if is_short_window:
        markers.append("[SHORT_WINDOW_EXPLORATORY]")
    if survivorship_caveat:
        markers.append("[SURVIVORSHIP_BIAS_CAVEAT]")
    verdict_tag = (
        VerdictTag.UNVERIFIED_EXPLORATORY if is_exploratory else VerdictTag.FULL_SAMPLE_AUDIT
    )

    hypothesis_results: list[HypothesisResult] = []
    baseline_1x: StressScenarioResult | None = None

    for hid, label in specs:
        plans: list[RebalancePlan] = []
        deferred_list: list[DeferredEntry] = []
        excluded_total = 0

        for idx, (sig_date, exec_date) in enumerate(signal_pairs):
            next_exec = signal_pairs[idx + 1][1] if (idx + 1) < len(signal_pairs) else None
            elig = eligible_by_signal[sig_date]
            as_of_utc = datetime.combine(sig_date, NSE_CLOSE_IST, tzinfo=IST).astimezone(UTC)

            if hid == HypothesisId.H0_BASELINE:
                surviving = elig
                defer_events = False
            elif hid == HypothesisId.H1_QUALITY:
                surviving = tuple(s for s in elig if not _is_h1_excluded(eval_cache[(s, sig_date)]))
                excluded_total += len(elig) - len(surviving)
                defer_events = False
            elif hid == HypothesisId.H2_GOVERNANCE:
                surviving = tuple(s for s in elig if not _is_h2_excluded(eval_cache[(s, sig_date)]))
                excluded_total += len(elig) - len(surviving)
                defer_events = False
            elif hid == HypothesisId.H3_EVENT_DEFERRAL:
                surviving = elig
                defer_events = True
            elif hid == HypothesisId.H4_QUALITY_GOVERNANCE:
                surviving = tuple(
                    s
                    for s in elig
                    if not _is_h1_excluded(eval_cache[(s, sig_date)])
                    and not _is_h2_excluded(eval_cache[(s, sig_date)])
                )
                excluded_total += len(elig) - len(surviving)
                defer_events = False
            else:
                surviving = tuple(
                    s
                    for s in elig
                    if not _is_h1_excluded(eval_cache[(s, sig_date)])
                    and not _is_h2_excluded(eval_cache[(s, sig_date)])
                )
                excluded_total += len(elig) - len(surviving)
                defer_events = True

            if not surviving:
                plans.append(RebalancePlan(sig_date, exec_date, ()))
                continue

            slot_weight = 1.0 / len(surviving)
            if not defer_events:
                plans.append(
                    RebalancePlan(sig_date, exec_date, tuple((s, slot_weight) for s in surviving))
                )
            else:
                active_targets: list[tuple[str, float]] = []
                keep_held: set[str] = set()
                for sym in surviving:
                    sig_report = eval_cache[(sym, sig_date)]
                    if any(
                        f.severity == ForensicFlagSeverity.RISK
                        and f.code == "PRE_EARNINGS_BINARY_RISK"
                        for f in sig_report.flags
                    ):
                        keep_held.add(sym)
                        bm_dt = _pre_earnings_meeting_date(sig_report)
                        trigger = _find_next_post_result_entry(
                            filings_by_symbol=filings_by_symbol,
                            symbol=sym,
                            as_of_utc=as_of_utc,
                            nearest_meeting_date=bm_dt,
                            expires_before=next_exec,
                            trading_dates=trading_dates,
                        )
                        if trigger is not None:
                            post_entry, trigger_eff_utc = trigger
                            if hid == HypothesisId.H5_FULL_OVERLAY:
                                post_rep = _evaluate_symbol_as_of(
                                    store, sym, trigger_eff_utc, thresholds
                                )
                                if _is_h1_excluded(post_rep) or _is_h2_excluded(post_rep):
                                    continue
                            deferred_list.append(
                                DeferredEntry(
                                    symbol=sym,
                                    entry_date=post_entry,
                                    target_weight=slot_weight,
                                    expires_before=next_exec,
                                )
                            )
                    else:
                        active_targets.append((sym, slot_weight))
                plans.append(
                    RebalancePlan(
                        sig_date,
                        exec_date,
                        tuple(active_targets),
                        held_no_churn_symbols=frozenset(keep_held),
                    )
                )

        stress_res = simulate_portfolio_stress(
            trading_dates=trading_dates,
            bars_by_symbol=valid_bars,
            rebalance_plans=plans,
            deferred_entries=deferred_list,
            config=cfg,
            multipliers=stress_multipliers,
        )
        run_1x = next(
            (sr for sr in stress_res if math.isclose(sr.slippage_multiplier, 1.0)),
            stress_res[0],
        )
        if hid == HypothesisId.H0_BASELINE:
            baseline_1x = run_1x
            boot_res = None
            verdict = HypothesisVerdict.HYPOTHESIS_REJECTED
            reason = "Reference unfiltered baseline B0"
        else:
            assert baseline_1x is not None
            first_exec = plans[0].execution_date if plans else None
            excess = [
                h.after_tax_daily_return - b.after_tax_daily_return
                for h, b in zip(run_1x.equity_curve[1:], baseline_1x.equity_curve[1:], strict=True)
                if first_exec is None or h.session_date >= first_exec
            ]
            boot_res = circular_block_bootstrap_test(
                excess,
                n_hypotheses=PREREGISTERED_N_HYPOTHESES,
                block_size=block_size,
                n_resamples=n_resamples,
                seed=seed,
            )
            verdict, reason = _judge_verdict(
                hypothesis_id=hid,
                baseline_1x=baseline_1x,
                strategy_1x=run_1x,
                p_adj=boot_res.p_adj_bonferroni,
                n_days=boot_res.n_days,
                is_exploratory=is_exploratory,
            )
        hypothesis_results.append(
            HypothesisResult(
                hypothesis_id=hid,
                label=label,
                verdict=verdict,
                stress_results=stress_res,
                bootstrap_vs_baseline_1x=boot_res,
                excluded_symbol_months=excluded_total,
                reason=reason,
            )
        )

    return AblationAuditReport(
        start_date=actual_start,
        end_date=actual_end,
        span_calendar_days=span_days,
        is_short_window=is_short_window,
        delistings_included=delistings_included,
        pit_constituents_supplied=pit_constituents_supplied,
        survivorship_caveat=survivorship_caveat,
        verdict_tag=verdict_tag,
        exploratory_markers=tuple(markers),
        hypothesis_spec_version=HYPOTHESIS_SPEC_VERSION,
        thresholds_sha256=_thresholds_sha256(thresholds),
        n_hypotheses=PREREGISTERED_N_HYPOTHESES,
        benchmark_name=benchmark.name,
        benchmark_series_type=benchmark.series_type,
        cost_model=cfg.cost_model,
        stress_multipliers=tuple(stress_multipliers),
        data_integrity=data_integrity,
        hypotheses=tuple(hypothesis_results),
        event_study=event_study,
    )


def format_ablation_json(report: AblationAuditReport) -> str:
    """Serialize AblationAuditReport strictly with allow_nan=False."""
    return json.dumps(asdict(report), indent=2, default=_json_default, allow_nan=False)

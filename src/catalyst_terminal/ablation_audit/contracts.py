"""Frozen typed contracts and invariants for catalyst_terminal.ablation_audit."""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, datetime
from enum import StrEnum

from catalyst_terminal.forensics_engine.contracts import DEFAULT_COST_MODEL, CostModel
from catalyst_terminal.nse_client.contracts import FilingRevisionType

HYPOTHESIS_SPEC_VERSION = "v1.0"
PREREGISTERED_N_HYPOTHESES = 5
SHORT_WINDOW_MIN_DAYS = 1095
DEFAULT_STRESS_MULTIPLIERS: tuple[float, ...] = (1.0, 2.0, 3.0)


class AblationError(Exception):
    """Base error for Catalyst-Terminal ablation and event-study audit."""


class AblationValidationError(AblationError):
    """Raised on invalid OHLCV bars, cash yield, thresholds, or bootstrap arguments."""


class BenchmarkSeriesType(StrEnum):
    """Explicit return basis distinguishing total-return vs price-only index benchmarks."""

    TRI = "TRI"
    PRICE_RETURN_ONLY = "PRICE_RETURN_ONLY"


class HypothesisId(StrEnum):
    """Fixed pre-registered hypothesis matrix (H0 baseline + 5 ablations)."""

    H0_BASELINE = "H0_BASELINE"
    H1_QUALITY = "H1_QUALITY"
    H2_GOVERNANCE = "H2_GOVERNANCE"
    H3_EVENT_DEFERRAL = "H3_EVENT_DEFERRAL"
    H4_QUALITY_GOVERNANCE = "H4_QUALITY_GOVERNANCE"
    H5_FULL_OVERLAY = "H5_FULL_OVERLAY"


class HypothesisVerdict(StrEnum):
    """Honest outcome classification defaulting to HYPOTHESIS_REJECTED."""

    HYPOTHESIS_SUPPORTED = "HYPOTHESIS_SUPPORTED"
    EXPLORATORY_SIGNAL_UNVERIFIED = "EXPLORATORY_SIGNAL_UNVERIFIED"
    HYPOTHESIS_REJECTED = "HYPOTHESIS_REJECTED"


class VerdictTag(StrEnum):
    """Sample-quality tag preventing sub-3y or survivorship-biased alpha claims."""

    FULL_SAMPLE_AUDIT = "FULL_SAMPLE_AUDIT"
    UNVERIFIED_EXPLORATORY = "UNVERIFIED_EXPLORATORY"


def _require_pos_finite(value: float, name: str) -> None:
    if isinstance(value, bool) or not math.isfinite(value) or value <= 0.0:
        raise AblationValidationError(f"{name} must be positive and finite, got {value!r}")


def _require_non_neg_finite(value: float, name: str) -> None:
    if isinstance(value, bool) or not math.isfinite(value) or value < 0.0:
        raise AblationValidationError(f"{name} must be non-negative and finite, got {value!r}")


@dataclass(frozen=True, slots=True)
class OhlcvBar:
    """Single split-adjusted daily bar requiring real positive finite Open and Close."""

    symbol: str
    session_date: date
    open: float
    high: float | None
    low: float | None
    close: float
    volume: float | None

    def __post_init__(self) -> None:
        if not self.symbol.strip():
            raise AblationValidationError("symbol must be non-empty")
        _require_pos_finite(self.open, "open")
        _require_pos_finite(self.close, "close")
        if self.high is not None:
            _require_pos_finite(self.high, "high")
            if self.high < max(self.open, self.close):
                raise AblationValidationError(
                    f"high {self.high} < max(open, close) for {self.symbol} {self.session_date}"
                )
        if self.low is not None:
            _require_pos_finite(self.low, "low")
            if self.low > min(self.open, self.close):
                raise AblationValidationError(
                    f"low {self.low} > min(open, close) for {self.symbol} {self.session_date}"
                )
        if self.volume is not None:
            _require_non_neg_finite(self.volume, "volume")


@dataclass(frozen=True, slots=True)
class QuarantinedSymbol:
    """Symbol excluded from simulation after failing split-continuity or ordering checks."""

    symbol: str
    reason: str
    detail: str
    first_bad_date: date | None = None
    observed_ratio: float | None = None


@dataclass(frozen=True, slots=True)
class SplitCheckResult:
    """Outcome of validate_split_continuity on one symbol's sparse OHLCV series."""

    symbol: str
    is_valid: bool
    bars: tuple[OhlcvBar, ...]
    quarantine: QuarantinedSymbol | None = None


@dataclass(frozen=True, slots=True)
class BenchmarkBar:
    """Single benchmark index observation (explicitly paired with BenchmarkSeriesType)."""

    session_date: date
    close: float
    open: float | None = None

    def __post_init__(self) -> None:
        _require_pos_finite(self.close, "benchmark close")
        if self.open is not None:
            _require_pos_finite(self.open, "benchmark open")


@dataclass(frozen=True, slots=True)
class BenchmarkSeries:
    """Validated strictly increasing benchmark series retaining TRI vs PRICE_RETURN_ONLY."""

    name: str
    series_type: BenchmarkSeriesType
    bars: tuple[BenchmarkBar, ...]


@dataclass(frozen=True, slots=True)
class DataIntegrityReport:
    """Audit summary of valid vs quarantined symbols and sparse gaps."""

    loaded_symbols: tuple[str, ...]
    valid_symbols: tuple[str, ...]
    quarantined: tuple[QuarantinedSymbol, ...]
    missing_dates_by_symbol: tuple[tuple[str, int], ...]
    benchmark_name: str
    benchmark_series_type: BenchmarkSeriesType


@dataclass(frozen=True, slots=True)
class ExecutionFrictionConfig:
    """Delivery execution friction enforcing hard-coded 0.0% uninvested cash yield."""

    cost_model: CostModel = DEFAULT_COST_MODEL
    slippage_bps_one_way: float = 15.0
    cash_yield_annual: float = 0.0
    allow_fractional_shares: bool = False
    initial_capital_inr: float = 1_000_000.0
    risk_free_rate_annual: float = 0.0

    def __post_init__(self) -> None:
        _require_non_neg_finite(self.slippage_bps_one_way, "slippage_bps_one_way")
        _require_pos_finite(self.initial_capital_inr, "initial_capital_inr")
        _require_non_neg_finite(self.risk_free_rate_annual, "risk_free_rate_annual")
        if isinstance(self.cash_yield_annual, bool) or self.cash_yield_annual != 0.0:
            raise AblationValidationError(
                f"Synthetic cash yield is prohibited (must be 0.0), got {self.cash_yield_annual!r}"
            )


@dataclass(frozen=True, slots=True)
class PortfolioDayPoint:
    """Daily sparse mark-to-market snapshot of simulated equity and cash."""

    session_date: date
    pre_tax_equity: float
    after_tax_equity: float
    cash_inr: float
    pre_tax_daily_return: float
    after_tax_daily_return: float
    stale_valuation_days: int


@dataclass(frozen=True, slots=True)
class PerformanceMetrics:
    """Risk/return statistics reported identically for Pre-Tax and After-Tax series."""

    total_return: float
    twr_cagr: float | None
    xirr: float | None
    max_drawdown: float
    annualized_vol: float | None
    sharpe: float | None
    sortino: float | None
    calmar: float | None
    turnover_annualized: float | None
    total_charges_inr: float
    total_tax_inr: float
    trade_count: int
    avg_cash_weight: float
    max_stale_valuation_days: int


@dataclass(frozen=True, slots=True)
class StressScenarioResult:
    """Simulation output under one slippage multiplier (1x / 2x / 3x)."""

    slippage_multiplier: float
    slippage_bps_one_way: float
    pre_tax: PerformanceMetrics
    after_tax: PerformanceMetrics
    equity_curve: tuple[PortfolioDayPoint, ...]
    blocked_missing_open_trades: int
    deferred_entries: int


@dataclass(frozen=True, slots=True)
class BootstrapTestResult:
    """Seeded circular block-bootstrap test on paired excess daily returns (r_Hi - r_B0)."""

    n_days: int
    obs_mean_daily_excess: float
    block_size: int
    n_resamples: int
    n_hypotheses: int
    seed: int
    raw_p_value: float
    p_adj_bonferroni: float
    ci_low_95: float
    ci_high_95: float
    detail: str = ""


@dataclass(frozen=True, slots=True)
class HypothesisResult:
    """Outcome of evaluating one hypothesis (H0..H5) across slippage stress scenarios."""

    hypothesis_id: HypothesisId
    label: str
    verdict: HypothesisVerdict
    stress_results: tuple[StressScenarioResult, ...]
    bootstrap_vs_baseline_1x: BootstrapTestResult | None
    excluded_symbol_months: int
    reason: str


@dataclass(frozen=True, slots=True)
class EventStudyObservation:
    """Single de-duplicated financial filing release aligned to reaction and entry bars."""

    symbol: str
    period_end: date | None
    release_date_ist: date
    revision_type: FilingRevisionType
    effective_available_at_utc: datetime
    event_reaction_date: date
    actionable_entry_date: date
    severity_bucket: str
    flag_codes: tuple[str, ...]
    reaction_abnormal_returns: tuple[tuple[str, float | None], ...]
    drift_abnormal_returns: tuple[tuple[str, float | None], ...]


@dataclass(frozen=True, slots=True)
class EventHorizonSummary:
    """Aggregated benchmark-adjusted abnormal return stats for one (severity, horizon)."""

    severity_bucket: str
    horizon: str
    n_events: int
    mean: float
    median: float
    hit_rate_negative: float
    min_return: float
    max_return: float


@dataclass(frozen=True, slots=True)
class EventStudyResult:
    """Complete Event Study output across de-duplicated financial releases."""

    observations: tuple[EventStudyObservation, ...]
    summaries: tuple[EventHorizonSummary, ...]
    skipped_missing_anchor_count: int
    skipped_missing_benchmark_count: int
    deduped_count: int


@dataclass(frozen=True, slots=True)
class AblationAuditReport:
    """Self-describing pre-registered ablation and event-study audit report."""

    start_date: date
    end_date: date
    span_calendar_days: int
    is_short_window: bool
    delistings_included: bool
    pit_constituents_supplied: bool
    survivorship_caveat: bool
    verdict_tag: VerdictTag
    exploratory_markers: tuple[str, ...]
    hypothesis_spec_version: str
    thresholds_sha256: str
    n_hypotheses: int
    benchmark_name: str
    benchmark_series_type: BenchmarkSeriesType
    cost_model: CostModel
    stress_multipliers: tuple[float, ...]
    data_integrity: DataIntegrityReport
    hypotheses: tuple[HypothesisResult, ...]
    event_study: EventStudyResult

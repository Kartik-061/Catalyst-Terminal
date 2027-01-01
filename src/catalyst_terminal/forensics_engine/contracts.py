"""Pure typed contracts, thresholds, and cost model for catalyst_terminal.forensics_engine."""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, datetime
from enum import StrEnum
from typing import Literal


class ForensicsValidationError(Exception):
    """Raised when inputs to forensics_engine violate timestamp, calendar, or bound rules."""


class SectorRegime(StrEnum):
    """Dual taxonomy + industry classification governing which financial ratios apply."""

    INDAS_CORPORATE = "INDAS_CORPORATE"
    SECTOR_EXEMPT_BANKING = "SECTOR_EXEMPT_BANKING"
    SECTOR_EXEMPT_FINANCIALS = "SECTOR_EXEMPT_FINANCIALS"
    SECTOR_EXEMPT_INSURANCE = "SECTOR_EXEMPT_INSURANCE"


class MetricAvailability(StrEnum):
    """Explicit reason why a deterministic metric is present or degraded to None."""

    AVAILABLE = "AVAILABLE"
    UNAVAILABLE_Q1_Q3_OMITTED = "UNAVAILABLE_Q1_Q3_OMITTED"
    UNAVAILABLE_MISSING_FACT = "UNAVAILABLE_MISSING_FACT"
    UNAVAILABLE_ZERO_DENOMINATOR = "UNAVAILABLE_ZERO_DENOMINATOR"
    UNAVAILABLE_DURATION_MISMATCH = "UNAVAILABLE_DURATION_MISMATCH"
    EXEMPT_SECTOR = "EXEMPT_SECTOR"


class ForensicFlagSeverity(StrEnum):
    """Deterministic severity ordering for forensic and event-risk flags."""

    RISK = "RISK"
    WATCH = "WATCH"
    INFO = "INFO"


@dataclass(frozen=True, slots=True)
class MetricResult:
    """Single deterministic metric preserving exact span/instant provenance."""

    name: str
    value: float | None
    availability: MetricAvailability
    period_start: date | None = None
    period_end: date | None = None
    duration_days: int | None = None
    detail: str = ""


@dataclass(frozen=True, slots=True)
class ForensicFlag:
    """Objective evidence flag raised by quality, governance, or event checks."""

    code: str
    severity: ForensicFlagSeverity
    detail: str
    period_end: date | None = None
    source_seq_id: str | None = None


@dataclass(frozen=True, slots=True)
class BarAlignment:
    """Zero-lookahead alignment of an exchange filing timestamp to NSE trading sessions."""

    effective_available_at_utc: datetime
    effective_available_at_ist: datetime
    is_after_market_close: bool
    event_reaction_date: date
    actionable_entry_date: date
    actionable_entry_bar_type: Literal["NEXT_OPEN"] = "NEXT_OPEN"


@dataclass(frozen=True, slots=True)
class NetPnlEstimate:
    """After-cost, after-tax Indian delivery equity trade outcome (zero synthetic cash yield)."""

    buy_notional_inr: float
    sell_notional_inr: float
    gross_pnl_inr: float
    stt_inr: float
    stamp_duty_inr: float
    cdsl_dp_inr: float
    charges_inr: float
    tax_inr: float
    net_pnl_inr: float
    is_ltcg: bool


def _require_pos_finite(value: float, name: str) -> None:
    if isinstance(value, bool) or not math.isfinite(value) or value <= 0.0:
        raise ForensicsValidationError(f"{name} must be positive and finite, got {value!r}")


def _require_non_neg_finite(value: float, name: str) -> None:
    if isinstance(value, bool) or not math.isfinite(value) or value < 0.0:
        raise ForensicsValidationError(f"{name} must be non-negative and finite, got {value!r}")


def _require_pos_int(value: int, name: str) -> None:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ForensicsValidationError(f"{name} must be positive int, got {value!r}")


def _require_non_neg_int(value: int, name: str) -> None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ForensicsValidationError(f"{name} must be non-negative int, got {value!r}")


@dataclass(frozen=True, slots=True)
class ForensicsThresholds:
    """Pre-registered V1 defaults for earnings quality, governance, and event-risk flags."""

    accrual_watch_ratio: float = 0.05
    accrual_risk_ratio: float = 0.10
    cfo_pat_watch_min: float = 0.60
    cfo_pat_risk_min: float = 0.30
    dso_watch_days: float = 120.0
    dso_spike_days: float = 20.0
    de_watch_ratio: float = 1.0
    de_risk_ratio: float = 2.0
    icr_watch_min: float = 3.0
    icr_risk_min: float = 1.5
    consol_standalone_cfo_gap_ratio: float = 0.50
    min_cfo_divergence_inr: float = 500_000_000.0
    gnpa_watch_ratio: float = 0.03
    gnpa_risk_ratio: float = 0.05
    gnpa_spike_ratio: float = 0.005
    promoter_pledge_watch_pct: float = 10.0
    promoter_pledge_risk_pct: float = 25.0
    promoter_pledge_spike_pp: float = 5.0
    insider_sell_lookback_days: int = 90
    insider_sell_min_txns: int = 2
    insider_sell_min_inr: float = 50_000_000.0
    revision_churn_lookback_days: int = 180
    pre_earnings_risk_days: int = 7
    pre_earnings_watch_days: int = 14
    announcement_lookback_days: int = 90
    extra_financial_exempt_symbols: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        _require_pos_finite(self.accrual_watch_ratio, "accrual_watch_ratio")
        _require_pos_finite(self.accrual_risk_ratio, "accrual_risk_ratio")
        _require_pos_finite(self.cfo_pat_watch_min, "cfo_pat_watch_min")
        _require_pos_finite(self.cfo_pat_risk_min, "cfo_pat_risk_min")
        _require_pos_finite(self.dso_watch_days, "dso_watch_days")
        _require_pos_finite(self.dso_spike_days, "dso_spike_days")
        _require_pos_finite(self.de_watch_ratio, "de_watch_ratio")
        _require_pos_finite(self.de_risk_ratio, "de_risk_ratio")
        _require_pos_finite(self.icr_watch_min, "icr_watch_min")
        _require_pos_finite(self.icr_risk_min, "icr_risk_min")
        _require_pos_finite(
            self.consol_standalone_cfo_gap_ratio, "consol_standalone_cfo_gap_ratio"
        )
        _require_pos_finite(self.min_cfo_divergence_inr, "min_cfo_divergence_inr")
        _require_pos_finite(self.gnpa_watch_ratio, "gnpa_watch_ratio")
        _require_pos_finite(self.gnpa_risk_ratio, "gnpa_risk_ratio")
        _require_pos_finite(self.gnpa_spike_ratio, "gnpa_spike_ratio")
        _require_pos_finite(self.promoter_pledge_watch_pct, "promoter_pledge_watch_pct")
        _require_pos_finite(self.promoter_pledge_risk_pct, "promoter_pledge_risk_pct")
        _require_pos_finite(self.promoter_pledge_spike_pp, "promoter_pledge_spike_pp")
        _require_pos_finite(self.insider_sell_min_inr, "insider_sell_min_inr")
        _require_pos_int(self.insider_sell_lookback_days, "insider_sell_lookback_days")
        _require_pos_int(self.insider_sell_min_txns, "insider_sell_min_txns")
        _require_pos_int(self.revision_churn_lookback_days, "revision_churn_lookback_days")
        _require_non_neg_int(self.pre_earnings_risk_days, "pre_earnings_risk_days")
        _require_non_neg_int(self.pre_earnings_watch_days, "pre_earnings_watch_days")
        _require_pos_int(self.announcement_lookback_days, "announcement_lookback_days")
        if self.accrual_watch_ratio > self.accrual_risk_ratio:
            raise ForensicsValidationError("accrual_watch_ratio must be <= accrual_risk_ratio")
        if self.cfo_pat_risk_min > self.cfo_pat_watch_min:
            raise ForensicsValidationError("cfo_pat_risk_min must be <= cfo_pat_watch_min")
        if self.de_watch_ratio > self.de_risk_ratio:
            raise ForensicsValidationError("de_watch_ratio must be <= de_risk_ratio")
        if self.icr_risk_min > self.icr_watch_min:
            raise ForensicsValidationError("icr_risk_min must be <= icr_watch_min")
        if self.gnpa_watch_ratio > self.gnpa_risk_ratio:
            raise ForensicsValidationError("gnpa_watch_ratio must be <= gnpa_risk_ratio")
        if self.promoter_pledge_watch_pct > self.promoter_pledge_risk_pct:
            raise ForensicsValidationError(
                "promoter_pledge_watch_pct must be <= promoter_pledge_risk_pct"
            )
        if self.pre_earnings_risk_days > self.pre_earnings_watch_days:
            raise ForensicsValidationError(
                "pre_earnings_risk_days must be <= pre_earnings_watch_days"
            )


@dataclass(frozen=True, slots=True)
class CostModel:
    """Indian delivery equity statutory charges and tax rates (as of 2026-12-31)."""

    stcg_tax_rate: float = 0.208
    ltcg_tax_rate: float = 0.13
    cdsl_dp_per_sell_inr: float = 17.70
    stt_delivery_rate_per_leg: float = 0.001
    stamp_duty_buy_rate: float = 0.00015

    def __post_init__(self) -> None:
        _require_non_neg_finite(self.stcg_tax_rate, "stcg_tax_rate")
        _require_non_neg_finite(self.ltcg_tax_rate, "ltcg_tax_rate")
        _require_non_neg_finite(self.cdsl_dp_per_sell_inr, "cdsl_dp_per_sell_inr")
        _require_non_neg_finite(self.stt_delivery_rate_per_leg, "stt_delivery_rate_per_leg")
        _require_non_neg_finite(self.stamp_duty_buy_rate, "stamp_duty_buy_rate")


DEFAULT_THRESHOLDS = ForensicsThresholds()
DEFAULT_COST_MODEL = CostModel()


@dataclass(frozen=True, slots=True)
class CompanyForensicReport:
    """Deterministic multi-axis forensic & catalyst report for one Point-in-Time snapshot."""

    symbol: str
    as_of_utc: datetime
    sector_regime: SectorRegime
    consolidation_scope_used: Literal[
        "CONSOLIDATED",
        "STANDALONE_FALLBACK",
        "STANDALONE_NEWER_THAN_CONSOL",
        "NONE",
    ]
    primary_period_end: date | None
    primary_seq_id: str | None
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

"""Pure earnings-quality, governance, event-risk, and 15:30 IST alignment engine."""

from __future__ import annotations

from catalyst_terminal.forensics_engine.contracts import (
    BarAlignment,
    CompanyForensicReport,
    CostModel,
    ForensicFlag,
    ForensicFlagSeverity,
    ForensicsThresholds,
    ForensicsValidationError,
    MetricAvailability,
    MetricResult,
    NetPnlEstimate,
    SectorRegime,
)
from catalyst_terminal.forensics_engine.events import (
    NSE_CLOSE_IST,
    align_filing_to_nse_bars,
    estimate_net_equity_pnl,
)
from catalyst_terminal.forensics_engine.scorer import evaluate_company_snapshot
from catalyst_terminal.forensics_engine.sector import classify_sector_regime

__all__ = [
    "NSE_CLOSE_IST",
    "BarAlignment",
    "CompanyForensicReport",
    "CostModel",
    "ForensicFlag",
    "ForensicFlagSeverity",
    "ForensicsThresholds",
    "ForensicsValidationError",
    "MetricAvailability",
    "MetricResult",
    "NetPnlEstimate",
    "SectorRegime",
    "align_filing_to_nse_bars",
    "classify_sector_regime",
    "estimate_net_equity_pnl",
    "evaluate_company_snapshot",
]

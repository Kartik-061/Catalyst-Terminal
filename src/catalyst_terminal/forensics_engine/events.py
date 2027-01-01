"""Event-risk classifiers, 15:30 IST bar alignment, and Indian delivery cost/tax helper."""

from __future__ import annotations

import math
import re
from collections.abc import Sequence
from datetime import UTC, date, datetime, time, timedelta

from catalyst_terminal.forensics_engine.contracts import (
    DEFAULT_COST_MODEL,
    BarAlignment,
    CostModel,
    ForensicFlag,
    ForensicFlagSeverity,
    ForensicsThresholds,
    ForensicsValidationError,
    NetPnlEstimate,
)
from catalyst_terminal.nse_client.contracts import IST
from catalyst_terminal.pit_store.queries import AsOfSnapshot

NSE_CLOSE_IST = time(15, 30, 0)

_REG_AUTH = (
    r"(?:sebi|rbi|income\s+tax|\bi\.t\.\b|"
    r"\bit\s+(?:act|dept|department|notice|order|raid|search|survey|authorit\w*)\b|"
    r"gst|enforcement\s+directorate|\bed\b|cbi|sfio|customs|tax\s+authorit\w*|tribunal)"
)
_REG_ACT = (
    r"(?:show[\s-]+cause|\bscn\b|adjudicat\w*|penalt\w*|\bfine\b|\bfined\b|"
    r"search\s+and\s+seizure|\bed\s+search\b|\braid\w*\b|\bsearch\b|investigat\w*|"
    r"demand\s+order|prosecut\w*|freez\w*|restrain\w*)"
)
_REG_EXPLICIT_ENF_RE = re.compile(
    r"(?:show[\s-]+cause|\bscn\b|adjudicat\w*|penalt\w*|\bfine[d]?\b|"
    r"demand\s+order|prosecut\w*|restrain\w*|freez\w*|search\s+and\s+seizure|\braid\w*\b)",
    re.IGNORECASE,
)
_REG_NEGATION_RE = re.compile(r"\bno\s+(?:fine|penalty)\b", re.IGNORECASE)
_REG_HARD_ACT_RE = re.compile(
    r"(?:show[\s-]+cause|\bscn\b|adjudicat\w*|demand\s+order|prosecut\w*|"
    r"search\s+and\s+seizure|\braid\w*\b|investigat\w*)",
    re.IGNORECASE,
)
_REG_BOILERPLATE_RE = re.compile(
    r"(?:trading\s+window|depositories\s+and\s+participants|not\s+debarred|"
    r"reconstitution|regulation\s+74\s*\(5\)|takeover\s+regulations)",
    re.IGNORECASE,
)
_DEFAULT_NEG_RE = re.compile(r"\bno\s+default\b", re.IGNORECASE)
_DOWNGRADE_NEG_RE = re.compile(r"\bno\s+downgrad\w*", re.IGNORECASE)

_ANNOUNCEMENT_RULES: tuple[tuple[str, ForensicFlagSeverity, re.Pattern[str]], ...] = (
    (
        "AUDITOR_RESIGNATION",
        ForensicFlagSeverity.RISK,
        re.compile(
            r"\b(?:statutory\s+)?auditor\b.{0,40}\bresign|"
            r"\bresignation\s+of\s+(?:the\s+)?(?:statutory\s+)?auditor\b",
            re.IGNORECASE | re.DOTALL,
        ),
    ),
    (
        "CREDIT_RATING_DOWNGRADE",
        ForensicFlagSeverity.RISK,
        re.compile(
            r"\brating\b.{0,80}\bdowngrad|\bdowngrad\w*\b.{0,80}\brating",
            re.IGNORECASE | re.DOTALL,
        ),
    ),
    (
        "DEFAULT_OR_DEBT_STRESS",
        ForensicFlagSeverity.RISK,
        re.compile(
            r"\bdefault\b.{0,80}\b(loan|debt|interest|principal|npa)\b",
            re.IGNORECASE | re.DOTALL,
        ),
    ),
    (
        "REGULATORY_OR_TAX_NOTICE",
        ForensicFlagSeverity.WATCH,
        re.compile(
            rf"\b(?:{_REG_AUTH})\b.{{0,120}}\b(?:{_REG_ACT})\b|"
            rf"\b(?:{_REG_ACT})\b.{{0,120}}\b(?:{_REG_AUTH})\b",
            re.IGNORECASE | re.DOTALL,
        ),
    ),
    (
        "RESTATEMENT_OR_REVISION",
        ForensicFlagSeverity.WATCH,
        re.compile(r"\b(restatement|restated financial|revised financial)\b", re.IGNORECASE),
    ),
)


def evaluate_events(
    snapshot: AsOfSnapshot,
    *,
    thresholds: ForensicsThresholds,
) -> tuple[ForensicFlag, ...]:
    """Flag upcoming board meetings (<N days) and material trailing announcements."""
    flags: list[ForensicFlag] = []
    as_of_ist_date = snapshot.as_of_utc.astimezone(IST).date()

    upcoming_dates = sorted(
        bm.meeting_date
        for bm in snapshot.board_meetings
        if bm.meeting_date is not None
        and bm.meeting_date >= as_of_ist_date
        and bm.announced_ts_utc is not None
        and bm.announced_ts_utc <= snapshot.as_of_utc
    )
    if upcoming_dates:
        nearest = upcoming_dates[0]
        days_away = (nearest - as_of_ist_date).days
        if days_away < thresholds.pre_earnings_risk_days:
            flags.append(
                ForensicFlag(
                    "PRE_EARNINGS_BINARY_RISK",
                    ForensicFlagSeverity.RISK,
                    f"Board meeting on {nearest.isoformat()} ({days_away}d away)",
                    period_end=nearest,
                )
            )
        elif days_away <= thresholds.pre_earnings_watch_days:
            flags.append(
                ForensicFlag(
                    "PRE_EARNINGS_UPCOMING",
                    ForensicFlagSeverity.WATCH,
                    f"Board meeting on {nearest.isoformat()} ({days_away}d away)",
                    period_end=nearest,
                )
            )

    ann_cutoff = snapshot.as_of_utc - timedelta(days=thresholds.announcement_lookback_days)
    seen_codes: set[str] = set()
    for ann in snapshot.announcements:
        ts = ann.exchange_diss_ts_utc or ann.announcement_ts_utc
        if ts is None or ts < ann_cutoff or ts > snapshot.as_of_utc:
            continue
        haystack = f"{ann.desc} {ann.text}"
        for code, severity, pattern in _ANNOUNCEMENT_RULES:
            if code in seen_codes:
                continue
            if code == "DEFAULT_OR_DEBT_STRESS" and _DEFAULT_NEG_RE.search(haystack):
                continue
            if code == "CREDIT_RATING_DOWNGRADE" and _DOWNGRADE_NEG_RE.search(haystack):
                continue
            if code == "REGULATORY_OR_TAX_NOTICE":
                if _REG_BOILERPLATE_RE.search(haystack) and not _REG_EXPLICIT_ENF_RE.search(
                    haystack
                ):
                    continue
                if _REG_NEGATION_RE.search(haystack) and not _REG_HARD_ACT_RE.search(haystack):
                    continue
            if pattern.search(haystack):
                seen_codes.add(code)
                flags.append(
                    ForensicFlag(
                        code,
                        severity,
                        f"Matched disclosure: {ann.desc[:60]}",
                        period_end=ts.astimezone(IST).date(),
                        source_seq_id=ann.seq_id,
                    )
                )

    return tuple(flags)


def align_filing_to_nse_bars(
    effective_available_at_utc: datetime,
    trading_calendar: Sequence[date],
) -> BarAlignment:
    """Align a UTC filing timestamp to NSE reaction and next-open actionable bars (15:30 IST)."""
    if effective_available_at_utc.tzinfo is None or effective_available_at_utc.utcoffset() is None:
        raise ForensicsValidationError("effective_available_at_utc must be timezone-aware")
    sessions = sorted(set(trading_calendar))
    if not sessions:
        raise ForensicsValidationError("trading_calendar must contain at least one trading session")

    utc_dt = effective_available_at_utc.astimezone(UTC)
    ist_dt = utc_dt.astimezone(IST)
    ist_date = ist_dt.date()
    session_set = set(sessions)

    next_sessions = [d for d in sessions if d > ist_date]
    if not next_sessions:
        raise ForensicsValidationError(
            f"No trading session strictly after {ist_date.isoformat()} in calendar"
        )
    next_session = next_sessions[0]

    if ist_date in session_set and ist_dt.time() < NSE_CLOSE_IST:
        return BarAlignment(
            effective_available_at_utc=utc_dt,
            effective_available_at_ist=ist_dt,
            is_after_market_close=False,
            event_reaction_date=ist_date,
            actionable_entry_date=next_session,
            actionable_entry_bar_type="NEXT_OPEN",
        )

    return BarAlignment(
        effective_available_at_utc=utc_dt,
        effective_available_at_ist=ist_dt,
        is_after_market_close=True,
        event_reaction_date=next_session,
        actionable_entry_date=next_session,
        actionable_entry_bar_type="NEXT_OPEN",
    )


def estimate_net_equity_pnl(
    *,
    buy_notional_inr: float,
    sell_notional_inr: float,
    is_ltcg: bool,
    cost_model: CostModel = DEFAULT_COST_MODEL,
) -> NetPnlEstimate:
    """Compute conservative net Indian delivery PnL (never emits negative-tax rebates)."""
    if not isinstance(is_ltcg, bool):
        raise ForensicsValidationError(f"is_ltcg must be bool, got {is_ltcg!r}")
    if (
        isinstance(buy_notional_inr, bool)
        or isinstance(sell_notional_inr, bool)
        or not isinstance(buy_notional_inr, (int, float))
        or not isinstance(sell_notional_inr, (int, float))
        or not math.isfinite(buy_notional_inr)
        or not math.isfinite(sell_notional_inr)
        or buy_notional_inr <= 0.0
        or sell_notional_inr < 0.0
    ):
        raise ForensicsValidationError(
            f"Invalid notionals: buy={buy_notional_inr!r}, sell={sell_notional_inr!r}"
        )

    gross_pnl = sell_notional_inr - buy_notional_inr
    stt = (buy_notional_inr + sell_notional_inr) * cost_model.stt_delivery_rate_per_leg
    stamp_duty = buy_notional_inr * cost_model.stamp_duty_buy_rate
    cdsl_dp = cost_model.cdsl_dp_per_sell_inr
    charges = stt + stamp_duty + cdsl_dp
    tax_rate = cost_model.ltcg_tax_rate if is_ltcg else cost_model.stcg_tax_rate
    tax_inr = max(0.0, gross_pnl) * tax_rate
    net_pnl = gross_pnl - charges - tax_inr
    return NetPnlEstimate(
        buy_notional_inr=buy_notional_inr,
        sell_notional_inr=sell_notional_inr,
        gross_pnl_inr=gross_pnl,
        stt_inr=stt,
        stamp_duty_inr=stamp_duty,
        cdsl_dp_inr=cdsl_dp,
        charges_inr=charges,
        tax_inr=tax_inr,
        net_pnl_inr=net_pnl,
        is_ltcg=is_ltcg,
    )

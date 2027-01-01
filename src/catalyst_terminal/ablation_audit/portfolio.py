"""Deterministic FIFO Indian delivery equity simulator (0.0% cash yield, T+1 Open)."""

from __future__ import annotations

import calendar
import itertools
import math
import statistics
from collections import deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date

from catalyst_terminal.ablation_audit.contracts import (
    DEFAULT_STRESS_MULTIPLIERS,
    AblationValidationError,
    ExecutionFrictionConfig,
    OhlcvBar,
    PerformanceMetrics,
    PortfolioDayPoint,
    StressScenarioResult,
)


@dataclass(frozen=True, slots=True)
class RebalancePlan:
    """Single rebalance signal executed strictly at execution_date Open (> signal_date)."""

    signal_date: date
    execution_date: date
    target_slots: tuple[tuple[str, float], ...]
    held_no_churn_symbols: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        if self.execution_date <= self.signal_date:
            raise AblationValidationError(
                f"execution_date {self.execution_date} must be strictly after "
                f"signal_date {self.signal_date}"
            )
        total_w = 0.0
        for sym, w in self.target_slots:
            if not sym.strip():
                raise AblationValidationError("target_slots contains empty symbol")
            if isinstance(w, bool) or not math.isfinite(w) or w < 0.0:
                raise AblationValidationError(f"Invalid target weight {w!r} for {sym}")
            total_w += w
        if total_w > 1.0 + 1e-9:
            raise AblationValidationError(f"target_slots weights sum to {total_w:.6f} > 1.0")


@dataclass(frozen=True, slots=True)
class DeferredEntry:
    """Post-earnings deferred entry executed at actionable_entry_date Open."""

    symbol: str
    entry_date: date
    target_weight: float
    expires_before: date | None = None

    def __post_init__(self) -> None:
        if not self.symbol.strip():
            raise AblationValidationError("DeferredEntry symbol must be non-empty")
        if (
            isinstance(self.target_weight, bool)
            or not math.isfinite(self.target_weight)
            or self.target_weight <= 0.0
            or self.target_weight > 1.0
        ):
            raise AblationValidationError(
                f"DeferredEntry target_weight must be in (0, 1], got {self.target_weight!r}"
            )


@dataclass(slots=True)
class _Lot:
    buy_date: date
    qty: float
    unit_exec_price: float


def _add_12_months(dt: date) -> date:
    next_year = dt.year + 1
    max_day = calendar.monthrange(next_year, dt.month)[1]
    return date(next_year, dt.month, min(dt.day, max_day))


def _size_qty(raw_qty: float, *, allow_fractional: bool) -> float:
    if raw_qty <= 0.0:
        return 0.0
    if allow_fractional:
        return raw_qty
    return float(math.floor(raw_qty + 1e-12))


def _buy_affordable_qty(
    budget_inr: float,
    unit_exec_px: float,
    *,
    buy_charge_rate: float,
    allow_fractional: bool,
) -> float:
    if budget_inr <= 0.0 or unit_exec_px <= 0.0:
        return 0.0
    per_share = unit_exec_px * (1.0 + buy_charge_rate)
    raw = budget_inr / per_share
    qty = _size_qty(raw, allow_fractional=allow_fractional)
    if not allow_fractional:
        while qty > 0.0 and qty * per_share > budget_inr:
            qty -= 1.0
    return qty


def _compute_metrics(
    *,
    curve: Sequence[PortfolioDayPoint],
    use_after_tax: bool,
    initial_capital: float,
    total_traded_notional: float,
    total_charges: float,
    total_tax: float,
    trade_count: int,
    risk_free_rate_annual: float,
) -> PerformanceMetrics:
    equities = [p.after_tax_equity if use_after_tax else p.pre_tax_equity for p in curve]
    daily_rets = [
        p.after_tax_daily_return if use_after_tax else p.pre_tax_daily_return for p in curve[1:]
    ]
    end_eq = equities[-1]
    total_return = (end_eq / initial_capital) - 1.0
    span_days = (curve[-1].session_date - curve[0].session_date).days
    twr_cagr: float | None = None
    xirr: float | None = None
    if span_days > 0 and initial_capital > 0.0 and end_eq > 0.0:
        twr_cagr = (end_eq / initial_capital) ** (365.25 / span_days) - 1.0
        xirr = twr_cagr

    peak = initial_capital
    max_dd = 0.0
    for eq in equities:
        if eq > peak:
            peak = eq
        if peak > 0.0:
            dd = (eq / peak) - 1.0
            if dd < max_dd:
                max_dd = dd

    rf_daily = risk_free_rate_annual / 252.0
    ann_vol: float | None = None
    sharpe: float | None = None
    sortino: float | None = None
    if len(daily_rets) >= 2:
        stdev = statistics.stdev(daily_rets)
        ann_vol = stdev * math.sqrt(252.0)
        mean_excess = statistics.mean(daily_rets) - rf_daily
        if ann_vol > 0.0:
            sharpe = (mean_excess * 252.0) / ann_vol
        downside_sq = [min(0.0, r - rf_daily) ** 2 for r in daily_rets]
        dd_dev = math.sqrt(sum(downside_sq) / len(downside_sq)) * math.sqrt(252.0)
        if dd_dev > 0.0:
            sortino = (mean_excess * 252.0) / dd_dev

    calmar = (twr_cagr / abs(max_dd)) if (twr_cagr is not None and max_dd < 0.0) else None
    mean_eq = statistics.mean(equities)
    turnover_ann: float | None = None
    if span_days > 0 and mean_eq > 0.0:
        turnover_ann = (total_traded_notional / (2.0 * mean_eq)) * (365.25 / span_days)
    cash_weights = [
        (p.cash_inr / eq) if eq > 0.0 else 0.0 for p, eq in zip(curve, equities, strict=True)
    ]
    max_stale = max(p.stale_valuation_days for p in curve)
    return PerformanceMetrics(
        total_return=total_return,
        twr_cagr=twr_cagr,
        xirr=xirr,
        max_drawdown=max_dd,
        annualized_vol=ann_vol,
        sharpe=sharpe,
        sortino=sortino,
        calmar=calmar,
        turnover_annualized=turnover_ann,
        total_charges_inr=total_charges,
        total_tax_inr=total_tax,
        trade_count=trade_count,
        avg_cash_weight=statistics.mean(cash_weights),
        max_stale_valuation_days=max_stale,
    )


def _run_single_pass(
    *,
    trading_dates: Sequence[date],
    bar_lookup: Mapping[str, Mapping[date, OhlcvBar]],
    plans_by_exec: Mapping[date, RebalancePlan],
    deferred_by_entry: Mapping[date, tuple[DeferredEntry, ...]],
    config: ExecutionFrictionConfig,
    slip_rate: float,
    apply_tax: bool,
) -> tuple[list[PortfolioDayPoint], float, float, float, int, int, int]:
    cost_model = config.cost_model
    buy_charge_rate = cost_model.stt_delivery_rate_per_leg + cost_model.stamp_duty_buy_rate
    cash_inr = config.initial_capital_inr
    lots_by_sym: dict[str, deque[_Lot]] = {}
    last_close: dict[str, float] = {}
    stale_streak: dict[str, int] = {}
    total_traded_notional = 0.0
    total_charges = 0.0
    total_tax = 0.0
    trade_count = 0
    blocked_missing = 0
    deferred_entered = 0

    def _held_qty(sym: str) -> float:
        return sum(lot.qty for lot in lots_by_sym.get(sym, ()))

    def _estimate_sell_tax(sym: str, qty_to_sell: float, dt: date, sell_exec_px: float) -> float:
        if not apply_tax:
            return 0.0
        lots = lots_by_sym.get(sym)
        if not lots:
            return 0.0
        remaining = qty_to_sell
        est_tax = 0.0
        for lot in lots:
            if remaining <= 1e-12:
                break
            take = min(remaining, lot.qty)
            gross_pnl = take * (sell_exec_px - lot.unit_exec_price)
            if gross_pnl > 0.0:
                is_ltcg = dt >= _add_12_months(lot.buy_date)
                rate = cost_model.ltcg_tax_rate if is_ltcg else cost_model.stcg_tax_rate
                est_tax += gross_pnl * rate
            remaining -= take
        return est_tax

    def _sell(sym: str, qty_to_sell: float, dt: date, open_px: float) -> None:
        nonlocal cash_inr, total_traded_notional, total_charges, total_tax, trade_count
        lots = lots_by_sym.get(sym)
        if not lots or qty_to_sell <= 1e-12:
            return
        available = sum(lot.qty for lot in lots)
        actual_qty = min(qty_to_sell, available)
        if not config.allow_fractional_shares:
            actual_qty = float(math.floor(actual_qty + 1e-12))
            if actual_qty <= 0.0:
                return
        sell_exec_px = open_px * (1.0 - slip_rate)
        sell_notional = actual_qty * sell_exec_px
        remaining = actual_qty
        sell_tax = 0.0
        while remaining > 1e-12 and lots:
            lot = lots[0]
            take = min(remaining, lot.qty)
            gross_pnl = take * (sell_exec_px - lot.unit_exec_price)
            if apply_tax and gross_pnl > 0.0:
                is_ltcg = dt >= _add_12_months(lot.buy_date)
                rate = cost_model.ltcg_tax_rate if is_ltcg else cost_model.stcg_tax_rate
                sell_tax += gross_pnl * rate
            lot.qty -= take
            remaining -= take
            if lot.qty <= 1e-12:
                lots.popleft()
        if not lots:
            lots_by_sym.pop(sym, None)
            stale_streak.pop(sym, None)

        sell_stt = sell_notional * cost_model.stt_delivery_rate_per_leg
        charges = sell_stt + cost_model.cdsl_dp_per_sell_inr
        # Prevent fee-induced negative cash insolvency on tiny/crashed full exits.
        max_outflow = max(0.0, cash_inr + sell_notional)
        if charges + sell_tax > max_outflow:
            eff_tax = min(sell_tax, max_outflow)
            eff_charges = max(0.0, max_outflow - eff_tax)
            sell_tax = eff_tax
            charges = eff_charges
        cash_inr = max(0.0, cash_inr + sell_notional - charges - sell_tax)
        total_traded_notional += sell_notional
        total_charges += charges
        total_tax += sell_tax
        trade_count += 1

    def _buy(sym: str, budget_inr: float, dt: date, open_px: float) -> bool:
        nonlocal cash_inr, total_traded_notional, total_charges, trade_count
        usable = min(budget_inr, cash_inr)
        buy_exec_px = open_px * (1.0 + slip_rate)
        qty = _buy_affordable_qty(
            usable,
            buy_exec_px,
            buy_charge_rate=buy_charge_rate,
            allow_fractional=config.allow_fractional_shares,
        )
        if qty <= 0.0:
            return False
        buy_notional = qty * buy_exec_px
        charges = buy_notional * buy_charge_rate
        cash_inr -= buy_notional + charges
        lots_by_sym.setdefault(sym, deque()).append(_Lot(dt, qty, buy_exec_px))
        total_traded_notional += buy_notional
        total_charges += charges
        trade_count += 1
        return True

    def _pre_exec_equity(dt: date) -> float:
        eq = cash_inr
        for sym in list(lots_by_sym.keys()):
            qty = _held_qty(sym)
            bar = bar_lookup.get(sym, {}).get(dt)
            px = bar.open if bar is not None else last_close.get(sym, 0.0)
            eq += qty * px
        return eq

    curve: list[PortfolioDayPoint] = []
    prev_eq = config.initial_capital_inr

    for dt in trading_dates:
        plan = plans_by_exec.get(dt)
        if plan is not None:
            pre_eq = _pre_exec_equity(dt)
            target_map = dict(plan.target_slots)
            all_syms = sorted(set(lots_by_sym.keys()) | set(target_map.keys()))
            buy_requests: list[tuple[str, float, float]] = []

            for sym in all_syms:
                if sym in plan.held_no_churn_symbols and _held_qty(sym) > 0.0:
                    continue
                cur_qty = _held_qty(sym)
                target_w = target_map.get(sym, 0.0)
                bar = bar_lookup.get(sym, {}).get(dt)
                if bar is None:
                    if cur_qty > 0.0 or target_w > 0.0:
                        blocked_missing += 1
                    continue
                target_notional = pre_eq * target_w
                cur_notional = cur_qty * bar.open
                if target_w == 0.0 and cur_qty > 0.0:
                    _sell(sym, cur_qty, dt, bar.open)
                elif cur_notional > target_notional + 1e-6 and cur_qty > 0.0:
                    desired_qty = _size_qty(
                        target_notional / bar.open,
                        allow_fractional=config.allow_fractional_shares,
                    )
                    if cur_qty > desired_qty:
                        trim_qty = cur_qty - desired_qty
                        sell_exec_px = bar.open * (1.0 - slip_rate)
                        gross_sale = trim_qty * sell_exec_px
                        est_stt = gross_sale * cost_model.stt_delivery_rate_per_leg
                        est_tax = _estimate_sell_tax(sym, trim_qty, dt, sell_exec_px)
                        if gross_sale - est_stt - est_tax > cost_model.cdsl_dp_per_sell_inr:
                            _sell(sym, trim_qty, dt, bar.open)
                elif target_notional > cur_notional + 1e-6:
                    buy_requests.append((sym, target_notional - cur_notional, bar.open))

            total_buy_demand = sum(req[1] for req in buy_requests)
            if total_buy_demand > 0.0 and cash_inr > 0.0:
                scale = min(1.0, cash_inr / total_buy_demand)
                for sym, demand, open_px in buy_requests:
                    _buy(sym, demand * scale, dt, open_px)

        for entry in deferred_by_entry.get(dt, ()):
            if entry.expires_before is not None and dt >= entry.expires_before:
                continue
            if _held_qty(entry.symbol) > 0.0:
                continue
            bar = bar_lookup.get(entry.symbol, {}).get(dt)
            if bar is None:
                blocked_missing += 1
                continue
            pre_eq = _pre_exec_equity(dt)
            if _buy(entry.symbol, pre_eq * entry.target_weight, dt, bar.open):
                deferred_entered += 1

        # Update sparse last-known Close strictly from bars present on dt (zero .fillna!)
        for sym, sym_bars in bar_lookup.items():
            bar = sym_bars.get(dt)
            if bar is not None:
                last_close[sym] = bar.close

        held_value = 0.0
        for sym in lots_by_sym:
            bar = bar_lookup.get(sym, {}).get(dt)
            if bar is None:
                stale_streak[sym] = stale_streak.get(sym, 0) + 1
            else:
                stale_streak[sym] = 0
            px = bar.close if bar is not None else last_close.get(sym, 0.0)
            held_value += _held_qty(sym) * px
        stale_held = max((stale_streak.get(sym, 0) for sym in lots_by_sym), default=0)

        eq = cash_inr + held_value
        daily_ret = (eq / prev_eq - 1.0) if prev_eq > 0.0 else 0.0
        prev_eq = eq
        curve.append(
            PortfolioDayPoint(
                session_date=dt,
                pre_tax_equity=eq,
                after_tax_equity=eq,
                cash_inr=cash_inr,
                pre_tax_daily_return=daily_ret,
                after_tax_daily_return=daily_ret,
                stale_valuation_days=stale_held,
            )
        )

    return (
        curve,
        total_traded_notional,
        total_charges,
        total_tax,
        trade_count,
        blocked_missing,
        deferred_entered,
    )


def simulate_portfolio_stress(
    *,
    trading_dates: Sequence[date],
    bars_by_symbol: Mapping[str, Sequence[OhlcvBar]],
    rebalance_plans: Sequence[RebalancePlan],
    deferred_entries: Sequence[DeferredEntry] = (),
    config: ExecutionFrictionConfig | None = None,
    multipliers: Sequence[float] = DEFAULT_STRESS_MULTIPLIERS,
) -> tuple[StressScenarioResult, ...]:
    """Run exact Pre-Tax and After-Tax FIFO simulations across 1x/2x/3x slippage stress."""
    cfg = config if config is not None else ExecutionFrictionConfig()
    if not trading_dates:
        raise AblationValidationError("trading_dates must be non-empty")
    for prev, cur in itertools.pairwise(trading_dates):
        if cur <= prev:
            raise AblationValidationError("trading_dates must be strictly increasing")
    if not multipliers:
        raise AblationValidationError("multipliers must be non-empty")
    for m in multipliers:
        if isinstance(m, bool) or not math.isfinite(m) or m <= 0.0:
            raise AblationValidationError(f"Invalid slippage multiplier: {m!r}")

    bar_lookup: dict[str, dict[date, OhlcvBar]] = {
        sym: {bar.session_date: bar for bar in sym_bars} for sym, sym_bars in bars_by_symbol.items()
    }
    plans_by_exec: dict[date, RebalancePlan] = {}
    for plan in rebalance_plans:
        if plan.execution_date in plans_by_exec:
            raise AblationValidationError(
                f"Duplicate rebalance plan on execution_date {plan.execution_date}"
            )
        plans_by_exec[plan.execution_date] = plan

    deferred_map: dict[date, list[DeferredEntry]] = {}
    for entry in deferred_entries:
        deferred_map.setdefault(entry.entry_date, []).append(entry)
    deferred_by_entry: dict[date, tuple[DeferredEntry, ...]] = {
        dt: tuple(sorted(entries, key=lambda e: e.symbol)) for dt, entries in deferred_map.items()
    }

    results: list[StressScenarioResult] = []
    for mult in multipliers:
        bps = cfg.slippage_bps_one_way * mult
        slip_rate = bps / 10_000.0
        if slip_rate >= 1.0:
            raise AblationValidationError(
                f"Effective slippage rate {slip_rate:.4f} must be < 1.0 "
                f"(bps={cfg.slippage_bps_one_way}, mult={mult})"
            )
        pre_curve, pre_turn, pre_chg, _, pre_trades, _, _ = _run_single_pass(
            trading_dates=trading_dates,
            bar_lookup=bar_lookup,
            plans_by_exec=plans_by_exec,
            deferred_by_entry=deferred_by_entry,
            config=cfg,
            slip_rate=slip_rate,
            apply_tax=False,
        )
        aft_curve, aft_turn, aft_chg, aft_tax, aft_trades, blocked, entered = _run_single_pass(
            trading_dates=trading_dates,
            bar_lookup=bar_lookup,
            plans_by_exec=plans_by_exec,
            deferred_by_entry=deferred_by_entry,
            config=cfg,
            slip_rate=slip_rate,
            apply_tax=True,
        )
        merged_curve = tuple(
            PortfolioDayPoint(
                session_date=a.session_date,
                pre_tax_equity=p.pre_tax_equity,
                after_tax_equity=a.after_tax_equity,
                cash_inr=a.cash_inr,
                pre_tax_daily_return=p.pre_tax_daily_return,
                after_tax_daily_return=a.after_tax_daily_return,
                stale_valuation_days=a.stale_valuation_days,
            )
            for p, a in zip(pre_curve, aft_curve, strict=True)
        )
        pre_metrics = _compute_metrics(
            curve=pre_curve,
            use_after_tax=False,
            initial_capital=cfg.initial_capital_inr,
            total_traded_notional=pre_turn,
            total_charges=pre_chg,
            total_tax=0.0,
            trade_count=pre_trades,
            risk_free_rate_annual=cfg.risk_free_rate_annual,
        )
        aft_metrics = _compute_metrics(
            curve=aft_curve,
            use_after_tax=True,
            initial_capital=cfg.initial_capital_inr,
            total_traded_notional=aft_turn,
            total_charges=aft_chg,
            total_tax=aft_tax,
            trade_count=aft_trades,
            risk_free_rate_annual=cfg.risk_free_rate_annual,
        )
        results.append(
            StressScenarioResult(
                slippage_multiplier=mult,
                slippage_bps_one_way=bps,
                pre_tax=pre_metrics,
                after_tax=aft_metrics,
                equity_curve=merged_curve,
                blocked_missing_open_trades=blocked,
                deferred_entries=entered,
            )
        )
    return tuple(results)

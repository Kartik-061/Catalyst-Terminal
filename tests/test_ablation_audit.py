"""Offline RED->GREEN tests for catalyst_terminal.ablation_audit (100% tmp_path)."""

from __future__ import annotations

import ast
import json
import math
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

from catalyst_terminal.ablation_audit.contracts import (
    AblationValidationError,
    BenchmarkBar,
    BenchmarkSeries,
    BenchmarkSeriesType,
    ExecutionFrictionConfig,
    HypothesisId,
    HypothesisVerdict,
    OhlcvBar,
    VerdictTag,
)
from catalyst_terminal.ablation_audit.ohlcv import (
    load_benchmark_csv,
    load_ohlcv_csv,
    load_ohlcv_directory,
    validate_split_continuity,
)
from catalyst_terminal.ablation_audit.portfolio import (
    DeferredEntry,
    RebalancePlan,
    simulate_portfolio_stress,
)
from catalyst_terminal.ablation_audit.runner import (
    format_ablation_json,
    run_preregistered_ablation,
)
from catalyst_terminal.ablation_audit.statistics import circular_block_bootstrap_test
from catalyst_terminal.forensics_engine.contracts import ForensicsThresholds
from catalyst_terminal.nse_client.contracts import (
    AvailabilitySource,
    BoardMeetingRecord,
    ConsolidationScope,
    FilingMetadata,
    FilingRevisionType,
    FilingTaxonomy,
    IndexConstituentRecord,
    IntegratedFilingsBatch,
    ParsedXbrlFiling,
    PitInsiderRecord,
    XbrlFactRecord,
)
from catalyst_terminal.pit_store import PitStore


def _trading_days(start: date, count: int) -> list[date]:
    days: list[date] = []
    cur = start
    while len(days) < count:
        if cur.weekday() < 5:
            days.append(cur)
        cur += timedelta(days=1)
    return days


def test_ohlcv_bar_validation_rejects_bad_values_and_inverted_bounds() -> None:
    d = date(2026, 1, 2)
    with pytest.raises(AblationValidationError, match="open"):
        OhlcvBar("AAA", d, 0.0, 10.0, 9.0, 9.5, 100.0)
    with pytest.raises(AblationValidationError, match="close"):
        OhlcvBar("AAA", d, 10.0, 10.5, 9.0, math.nan, 100.0)
    with pytest.raises(AblationValidationError, match="high"):
        OhlcvBar("AAA", d, 10.0, 9.5, 9.0, 10.0, 100.0)
    with pytest.raises(AblationValidationError, match="low"):
        OhlcvBar("AAA", d, 10.0, 11.0, 10.5, 10.0, 100.0)
    with pytest.raises(AblationValidationError, match="volume"):
        OhlcvBar("AAA", d, 10.0, 11.0, 9.0, 10.0, -1.0)
    with pytest.raises(AblationValidationError, match="open"):
        OhlcvBar("AAA", d, True, 11.0, 9.0, 10.0, 10.0)  # bool rejected!


def test_ohlcv_csv_and_split_continuity_quarantines_unadjusted_jump(tmp_path: Path) -> None:
    good = tmp_path / "AAA.csv"
    good.write_text(
        "date,open,high,low,close,volume\n"
        "2026-01-02,100,102,99,101,1000\n"
        "2026-01-05,101,104,100,103,1200\n",
        encoding="utf-8",
    )
    bad_split = tmp_path / "SPLITCO.csv"
    bad_split.write_text(
        "date,open,high,low,close,volume\n"
        "2026-01-02,100,102,99,100,1000\n"
        "2026-01-05,16,17,15,16,5000\n",  # 6.25x overnight drop -> unadjusted split!
        encoding="utf-8",
    )
    missing_open = tmp_path / "NOOPEN.csv"
    missing_open.write_text(
        "date,open,close\n2026-01-02,,100\n",
        encoding="utf-8",
    )
    with pytest.raises(AblationValidationError, match="open"):
        load_ohlcv_csv(missing_open)

    dup_bars = (
        OhlcvBar("DUP", date(2026, 1, 2), 100.0, 101.0, 99.0, 100.0, 10.0),
        OhlcvBar("DUP", date(2026, 1, 2), 101.0, 102.0, 100.0, 101.0, 10.0),
    )
    dup_res = validate_split_continuity(dup_bars)
    assert not dup_res.is_valid
    assert dup_res.quarantine is not None
    assert dup_res.quarantine.reason == "DUPLICATE_DATE"

    # Directory load quarantines SPLITCO cleanly while preserving AAA
    loaded_dir = tmp_path / "bars"
    loaded_dir.mkdir()
    (loaded_dir / "AAA.csv").write_text(good.read_text(encoding="utf-8"), encoding="utf-8")
    (loaded_dir / "SPLITCO.csv").write_text(
        bad_split.read_text(encoding="utf-8"), encoding="utf-8"
    )
    by_sym, quarantined = load_ohlcv_directory(loaded_dir)
    assert list(by_sym.keys()) == ["AAA"]
    assert len(quarantined) == 1
    assert quarantined[0].symbol == "SPLITCO"
    assert quarantined[0].reason == "UNADJUSTED_SPLIT_OR_GLITCH"

    # Rejects close->open jump even when close recovers
    open_jump = (
        OhlcvBar("JMP", date(2026, 1, 2), 100.0, 101.0, 99.0, 100.0, 10.0),
        OhlcvBar("JMP", date(2026, 1, 5), 600.0, 610.0, 95.0, 102.0, 10.0),
    )
    jmp_res = validate_split_continuity(open_jump)
    assert not jmp_res.is_valid
    assert jmp_res.quarantine is not None
    assert jmp_res.quarantine.reason == "UNADJUSTED_SPLIT_OR_GLITCH"


def test_benchmark_csv_preserves_series_type_and_rejects_duplicates(tmp_path: Path) -> None:
    bench_csv = tmp_path / "midcap150.csv"
    bench_csv.write_text(
        "date,open,close\n2026-01-02,1000,1010\n2026-01-05,1012,1020\n",
        encoding="utf-8",
    )
    series = load_benchmark_csv(
        bench_csv,
        series_type=BenchmarkSeriesType.PRICE_RETURN_ONLY,
        benchmark_name="NIFTY MIDCAP 150",
    )
    assert series.series_type == BenchmarkSeriesType.PRICE_RETURN_ONLY
    assert len(series.bars) == 2

    bad_bench = tmp_path / "bad_bench.csv"
    bad_bench.write_text(
        "date,close\n2026-01-05,1020\n2026-01-02,1010\n",
        encoding="utf-8",
    )
    with pytest.raises(AblationValidationError, match="strictly increasing"):
        load_benchmark_csv(bad_bench, series_type=BenchmarkSeriesType.TRI)


def test_circular_block_bootstrap_determinism_bonferroni_and_constant_guard() -> None:
    # Zero excess & constant non-zero excess both yield p=1.0, p_adj=1.0
    zero_res = circular_block_bootstrap_test([0.0] * 40, seed=42)
    assert zero_res.raw_p_value == 1.0
    assert zero_res.p_adj_bonferroni == 1.0
    assert zero_res.detail == "ZERO_VARIANCE_EXCESS_RETURN"

    const_pos = circular_block_bootstrap_test([0.005] * 40, seed=42)
    assert const_pos.raw_p_value == 1.0
    assert const_pos.p_adj_bonferroni == 1.0
    assert const_pos.detail == "ZERO_VARIANCE_EXCESS_RETURN"

    # Insufficient sample (< 20 days)
    short_res = circular_block_bootstrap_test([0.01, -0.002] * 5, seed=42)
    assert short_res.raw_p_value == 1.0
    assert short_res.p_adj_bonferroni == 1.0
    assert short_res.detail == "INSUFFICIENT_OBSERVATIONS"

    # Strong positive varying series -> deterministic repeatability + Bonferroni multiplier 5x
    strong = [0.004 if i % 4 != 0 else 0.001 for i in range(120)]
    r1 = circular_block_bootstrap_test(
        strong, n_hypotheses=5, block_size=5, n_resamples=1000, seed=20261231
    )
    r2 = circular_block_bootstrap_test(
        strong, n_hypotheses=5, block_size=5, n_resamples=1000, seed=20261231
    )
    assert r1 == r2
    assert r1.raw_p_value < 0.01
    assert math.isclose(r1.p_adj_bonferroni, min(1.0, r1.raw_p_value * 5), rel_tol=1e-12)
    assert r1.ci_low_95 > 0.0

    # Validation guards
    with pytest.raises(AblationValidationError, match="n_resamples"):
        circular_block_bootstrap_test(strong, n_resamples=500)
    with pytest.raises(AblationValidationError, match="block_size"):
        circular_block_bootstrap_test(strong, block_size=0)
    with pytest.raises(AblationValidationError, match="n_hypotheses"):
        circular_block_bootstrap_test(strong, n_hypotheses=0)
    with pytest.raises(AblationValidationError, match="finite"):
        circular_block_bootstrap_test([0.01] * 25 + [math.nan])


def test_execution_friction_rejects_nonzero_cash_yield() -> None:
    with pytest.raises(AblationValidationError, match="cash yield"):
        ExecutionFrictionConfig(cash_yield_annual=0.065)
    with pytest.raises(AblationValidationError, match="cash yield"):
        ExecutionFrictionConfig(cash_yield_annual=True)


def test_portfolio_fifo_stcg_ltcg_loss_floor_integer_shares_and_stress() -> None:
    # Day 0: 2025-01-02 (signal), Day 1: 2025-01-03 (buy STCG/LTCG lot at Open=100)
    # Day 2: 2025-07-03 (sell 1 lot at Open=120 -> STCG 20.8% gain)
    # Day 3: 2026-01-05 (sell remaining at Open=150 -> LTCG 13.0% >= 12 calendar months)
    d_sig = date(2025, 1, 2)
    d_buy = date(2025, 1, 3)
    d_mid = date(2025, 7, 3)
    d_ltcg = date(2026, 1, 5)
    dates = (d_sig, d_buy, d_mid, d_ltcg)
    bars = {
        "AAA": (
            OhlcvBar("AAA", d_sig, 100.0, 101.0, 99.0, 100.0, 1000.0),
            OhlcvBar("AAA", d_buy, 100.0, 102.0, 99.0, 101.0, 1000.0),
            OhlcvBar("AAA", d_mid, 120.0, 121.0, 119.0, 120.0, 1000.0),
            OhlcvBar("AAA", d_ltcg, 150.0, 152.0, 149.0, 150.0, 1000.0),
        )
    }
    plans = (
        RebalancePlan(d_sig, d_buy, (("AAA", 1.0),)),
        RebalancePlan(d_buy, d_mid, (("AAA", 0.5),)),
        RebalancePlan(d_mid, d_ltcg, ()),
    )
    cfg = ExecutionFrictionConfig(
        slippage_bps_one_way=0.0,
        cash_yield_annual=0.0,
        allow_fractional_shares=False,
        initial_capital_inr=10_000.0,
    )
    res_zero = simulate_portfolio_stress(
        trading_dates=dates,
        bars_by_symbol=bars,
        rebalance_plans=plans,
        config=cfg,
        multipliers=(1.0,),
    )[0]
    # Integer buy at 100.0 with STT 0.1% + stamp 0.015% => 100.115/share => 99 shares max
    assert res_zero.after_tax.trade_count == 3
    assert res_zero.after_tax.total_tax_inr > 0.0
    # Exact check: 99 bought @ 100 -> 50 sold @ 120 (gain 1000 * 0.208 = 208) or 49/50 split
    # Target 0.5 of equity after day-1 (~10,000 + 99*19) -> keep 49 shares, sell 50 shares STCG
    # Or keep 50, sell 49 -> check tax matches either exact FIFO split + LTCG 13% on rest!
    expected_stcg_50 = 50 * 20.0 * 0.208 + 49 * 50.0 * 0.13
    expected_stcg_49 = 49 * 20.0 * 0.208 + 50 * 50.0 * 0.13
    assert math.isclose(res_zero.after_tax.total_tax_inr, expected_stcg_50, abs_tol=1e-6) or (
        math.isclose(res_zero.after_tax.total_tax_inr, expected_stcg_49, abs_tol=1e-6)
    )
    assert res_zero.pre_tax.total_tax_inr == 0.0
    assert res_zero.pre_tax.total_return > res_zero.after_tax.total_return

    # Loss trade -> tax == 0.0, charges > 0.0 (no negative-tax rebate!)
    loss_bars = {
        "AAA": (
            OhlcvBar("AAA", d_sig, 100.0, 101.0, 99.0, 100.0, 1000.0),
            OhlcvBar("AAA", d_buy, 100.0, 101.0, 99.0, 100.0, 1000.0),
            OhlcvBar("AAA", d_mid, 80.0, 81.0, 79.0, 80.0, 1000.0),
        )
    }
    loss_res = simulate_portfolio_stress(
        trading_dates=(d_sig, d_buy, d_mid),
        bars_by_symbol=loss_bars,
        rebalance_plans=(
            RebalancePlan(d_sig, d_buy, (("AAA", 1.0),)),
            RebalancePlan(d_buy, d_mid, ()),
        ),
        config=cfg,
        multipliers=(1.0,),
    )[0]
    assert loss_res.after_tax.total_tax_inr == 0.0
    assert loss_res.after_tax.total_charges_inr > 17.70
    assert loss_res.after_tax.total_return < -0.19

    # 1x / 2x / 3x slippage monotonicity
    stress_cfg = ExecutionFrictionConfig(
        slippage_bps_one_way=15.0,
        cash_yield_annual=0.0,
        initial_capital_inr=100_000.0,
    )
    s1, s2, s3 = simulate_portfolio_stress(
        trading_dates=dates,
        bars_by_symbol=bars,
        rebalance_plans=plans,
        config=stress_cfg,
        multipliers=(1.0, 2.0, 3.0),
    )
    assert s1.after_tax.total_return >= s2.after_tax.total_return >= s3.after_tax.total_return


def test_portfolio_sparse_halt_mtm_missing_open_block_and_deferred_entry() -> None:
    d0, d1, d2, d3, d4 = _trading_days(date(2026, 1, 1), 5)
    # AAA trades d0, d1, halts on d2 (missing bar), resumes d3, d4
    # BBB has NO bar on d1 (missing T+1 Open -> blocked trade!), trades d2, d3, d4
    bars = {
        "AAA": (
            OhlcvBar("AAA", d0, 100.0, 101.0, 99.0, 100.0, 100.0),
            OhlcvBar("AAA", d1, 100.0, 105.0, 99.0, 104.0, 100.0),
            OhlcvBar("AAA", d3, 106.0, 108.0, 105.0, 107.0, 100.0),
            OhlcvBar("AAA", d4, 107.0, 109.0, 106.0, 108.0, 100.0),
        ),
        "BBB": (
            OhlcvBar("BBB", d0, 50.0, 51.0, 49.0, 50.0, 100.0),
            OhlcvBar("BBB", d2, 52.0, 53.0, 51.0, 52.0, 100.0),
            OhlcvBar("BBB", d3, 53.0, 54.0, 52.0, 53.0, 100.0),
            OhlcvBar("BBB", d4, 54.0, 55.0, 53.0, 54.0, 100.0),
        ),
    }
    plans = (RebalancePlan(d0, d1, (("AAA", 0.5), ("BBB", 0.5))),)
    deferred = (DeferredEntry("BBB", entry_date=d3, target_weight=0.5, expires_before=None),)
    cfg = ExecutionFrictionConfig(slippage_bps_one_way=0.0, initial_capital_inr=10_000.0)
    res = simulate_portfolio_stress(
        trading_dates=(d0, d1, d2, d3, d4),
        bars_by_symbol=bars,
        rebalance_plans=plans,
        deferred_entries=deferred,
        config=cfg,
        multipliers=(1.0,),
    )[0]
    assert res.blocked_missing_open_trades == 1  # BBB missing d1 Open!
    assert res.deferred_entries == 1  # BBB entered on d3 Open!
    assert res.after_tax.max_stale_valuation_days == 1  # AAA halted on d2
    assert res.equity_curve[2].stale_valuation_days == 1
    assert res.equity_curve[3].stale_valuation_days == 0
    assert res.after_tax.trade_count == 2  # AAA d1 + BBB d3


def _utc(y: int, m: int, d: int, hh: int = 0, mm: int = 0, ss: int = 0) -> datetime:
    return datetime(y, m, d, hh, mm, ss, tzinfo=UTC)


def _make_bars(
    symbol: str,
    dates: list[date],
    *,
    start_px: float,
    daily_mult: float,
    skip_before: date | None = None,
) -> tuple[OhlcvBar, ...]:
    out: list[OhlcvBar] = []
    px = start_px
    for d in dates:
        if skip_before is not None and d < skip_before:
            px *= daily_mult
            continue
        out.append(OhlcvBar(symbol, d, px, px * 1.01, px * 0.99, px * 1.001, 1000.0))
        px *= daily_mult
    return tuple(out)


def test_runner_h1_h5_weighting_sector_exempt_event_study_and_honesty_tags() -> None:
    # ~3 months (~65 trading days) starting 2026-01-01 -> SHORT_WINDOW_EXPLORATORY!
    dates = _trading_days(date(2026, 1, 1), 70)
    # GOODCO: clean Ind-AS corporate
    # BADQUAL: Ind-AS corporate with LOW_CFO_TO_PAT RISK (CFO=100, PAT=1000)
    # BANKCO: Financial Services with same low CFO/PAT -> SECTOR_EXEMPT_BANKING passes H1!
    # INSIDER: clean financials, 2 insider SELLs totaling INR 6 Cr -> WATCH triggers H2!
    # LATEIPO: starts trading mid-period (not eligible on Jan signal_date!)
    # EVENTCO: upcoming board meeting on 2026-02-03 (<7d from Jan 30 signal) -> deferred in H3/H5!
    bars = {
        "GOODCO": _make_bars("GOODCO", dates, start_px=100.0, daily_mult=1.002),
        "BADQUAL": _make_bars("BADQUAL", dates, start_px=100.0, daily_mult=0.997),
        "BANKCO": _make_bars("BANKCO", dates, start_px=100.0, daily_mult=1.001),
        "INSIDER": _make_bars("INSIDER", dates, start_px=100.0, daily_mult=0.999),
        "EVENTCO": _make_bars("EVENTCO", dates, start_px=100.0, daily_mult=1.003),
        "LATEIPO": _make_bars(
            "LATEIPO", dates, start_px=100.0, daily_mult=1.001, skip_before=dates[30]
        ),
    }
    bench_bars = tuple(
        BenchmarkBar(d, close=1000.0 * (1.001**i), open=999.0 * (1.001**i))
        for i, d in enumerate(dates)
    )
    benchmark = BenchmarkSeries(
        name="NIFTY MIDCAP 150",
        series_type=BenchmarkSeriesType.PRICE_RETURN_ONLY,
        bars=bench_bars,
    )

    with PitStore(":memory:") as store:
        store.upsert_securities(
            (
                IndexConstituentRecord("GOODCO", "Good Co", "IT", "EQ", "INE001A01001", "MID150"),
                IndexConstituentRecord("BADQUAL", "Bad Qual", "IT", "EQ", "INE002A01001", "MID150"),
                IndexConstituentRecord(
                    "BANKCO", "Bank Co", "Financial Services", "EQ", "INE003A01001", "MID150"
                ),
                IndexConstituentRecord(
                    "INSIDER", "Insider Co", "IT", "EQ", "INE004A01001", "MID150"
                ),
                IndexConstituentRecord(
                    "EVENTCO", "Event Co", "IT", "EQ", "INE005A01001", "MID150"
                ),
                IndexConstituentRecord(
                    "LATEIPO", "Late IPO", "IT", "EQ", "INE006A01001", "MID150"
                ),
            ),
            updated_at_utc=_utc(2026, 1, 1),
        )

        # BADQUAL: Consolidated + Standalone on same release_date_ist (event study dedup!)
        # Release on 2026-01-20 11:00 UTC = 16:30 IST (>= 15:30 IST -> reaction 2026-01-21,
        # pre_event_close = 2026-01-20 Close!)
        bad_consol_meta = FilingMetadata(
            "b_c1",
            "BADQUAL",
            "Bad Qual",
            "financials",
            FilingRevisionType.ORIGINAL,
            ConsolidationScope.CONSOLIDATED,
            date(2025, 9, 30),
            False,
            _utc(2026, 1, 20, 11, 0, 0),
            None,
            _utc(2026, 1, 20, 11, 0, 0),
            _utc(2026, 1, 20, 11, 0, 0),
            AvailabilitySource.BROADCAST,
            None,
            None,
            None,
            False,
        )
        bad_sa_meta = FilingMetadata(
            "b_s1",
            "BADQUAL",
            "Bad Qual",
            "financials",
            FilingRevisionType.ORIGINAL,
            ConsolidationScope.STANDALONE,
            date(2025, 9, 30),
            False,
            _utc(2026, 1, 20, 11, 5, 0),
            None,
            _utc(2026, 1, 20, 11, 5, 0),
            _utc(2026, 1, 20, 11, 5, 0),
            AvailabilitySource.BROADCAST,
            None,
            None,
            None,
            False,
        )
        bad_xbrl = ParsedXbrlFiling(
            taxonomy=FilingTaxonomy.INDAS,
            symbol="BADQUAL",
            isin="INE002A01001",
            scrip_code=None,
            consolidation_scope=ConsolidationScope.CONSOLIDATED,
            period_start=date(2025, 4, 1),
            period_end=date(2025, 9, 30),
            board_meeting_approval_date=date(2026, 1, 20),
            reporting_quarter="Second",
            level_of_rounding="Lakhs",
            audited=False,
            facts=(
                XbrlFactRecord(
                    "ProfitLossForPeriod",
                    date(2025, 4, 1),
                    date(2025, 9, 30),
                    None,
                    183,
                    "INR",
                    None,
                    1_000_000_000.0,
                    None,
                ),
                XbrlFactRecord(
                    "CashFlowsFromUsedInOperatingActivities",
                    date(2025, 4, 1),
                    date(2025, 9, 30),
                    None,
                    183,
                    "INR",
                    None,
                    100_000_000.0,
                    None,
                ),
            ),
            raw_sha256="a" * 64,
        )
        store.ingest_integrated_batch(
            IntegratedFilingsBatch(
                "BADQUAL",
                (bad_consol_meta, bad_sa_meta),
                {"b_c1": bad_xbrl},
                (),
                0,
                (),
                False,
            ),
            ingested_at_utc=_utc(2026, 1, 20, 12, 0, 0),
        )
        # BANKCO with same low CFO/PAT -> Banking taxonomy + Financial Services exempt!
        bank_meta = FilingMetadata(
            "bk1",
            "BANKCO",
            "Bank Co",
            "financials",
            FilingRevisionType.ORIGINAL,
            ConsolidationScope.CONSOLIDATED,
            date(2025, 9, 30),
            False,
            _utc(2026, 1, 21, 5, 0, 0),
            None,
            _utc(2026, 1, 21, 5, 0, 0),
            _utc(2026, 1, 21, 5, 0, 0),
            AvailabilitySource.BROADCAST,
            None,
            None,
            None,
            False,
        )
        bank_xbrl = ParsedXbrlFiling(
            taxonomy=FilingTaxonomy.BANKING,
            symbol="BANKCO",
            isin="INE003A01001",
            scrip_code=None,
            consolidation_scope=ConsolidationScope.CONSOLIDATED,
            period_start=date(2025, 4, 1),
            period_end=date(2025, 9, 30),
            board_meeting_approval_date=date(2026, 1, 21),
            reporting_quarter="Second",
            level_of_rounding="Lakhs",
            audited=False,
            facts=bad_xbrl.facts,
            raw_sha256="b" * 64,
        )
        store.ingest_integrated_batch(
            IntegratedFilingsBatch("BANKCO", (bank_meta,), {"bk1": bank_xbrl}, (), 0, (), False),
            ingested_at_utc=_utc(2026, 1, 21, 6, 0, 0),
        )
        # INSIDER: 2 insider sells totaling 6 Cr -> WATCH triggers H2
        store.upsert_pit_insiders(
            (
                PitInsiderRecord(
                    "d1",
                    "INSIDER",
                    "Promoter A",
                    "Promoter",
                    "Market Sale",
                    "SELL",
                    1000.0,
                    30_000_000.0,
                    date(2026, 1, 10),
                    date(2026, 1, 10),
                    _utc(2026, 1, 12, 10, 0, 0),
                    None,
                ),
                PitInsiderRecord(
                    "d2",
                    "INSIDER",
                    "Promoter B",
                    "Promoter",
                    "Market Sale",
                    "SELL",
                    1000.0,
                    30_000_000.0,
                    date(2026, 1, 15),
                    date(2026, 1, 15),
                    _utc(2026, 1, 16, 10, 0, 0),
                    None,
                ),
            )
        )
        # EVENTCO: BM 2026-02-03 (<7d from Jan 30 signal), result 2026-02-03 17:00 IST
        store.upsert_board_meetings(
            (
                BoardMeetingRecord(
                    "EVENTCO",
                    "INE005A01001",
                    "Event Co",
                    date(2026, 2, 3),
                    "Results",
                    "Q3",
                    _utc(2026, 1, 20, 10, 0, 0),
                    None,
                ),
            ),
            seen_at_utc=_utc(2026, 1, 20, 10, 0, 0),
        )
        ev_meta = FilingMetadata(
            "ev1",
            "EVENTCO",
            "Event Co",
            "financials",
            FilingRevisionType.ORIGINAL,
            ConsolidationScope.CONSOLIDATED,
            date(2025, 12, 31),
            False,
            _utc(2026, 2, 3, 11, 30, 0),
            None,
            _utc(2026, 2, 3, 11, 30, 0),
            _utc(2026, 2, 3, 11, 30, 0),
            AvailabilitySource.BROADCAST,
            None,
            None,
            None,
            False,
        )
        store.ingest_integrated_batch(
            IntegratedFilingsBatch("EVENTCO", (ev_meta,), {}, (), 0, (), False),
            ingested_at_utc=_utc(2026, 2, 3, 12, 0, 0),
        )

        # Reject non-default thresholds (anti-HARKing lock!)
        with pytest.raises(AblationValidationError, match="DEFAULT_THRESHOLDS"):
            run_preregistered_ablation(
                store=store,
                bars_by_symbol=bars,
                benchmark=benchmark,
                start_date=dates[0],
                end_date=dates[-1],
                thresholds=ForensicsThresholds(cfo_pat_risk_min=0.45),
                n_resamples=1000,
            )

        report = run_preregistered_ablation(
            store=store,
            bars_by_symbol=bars,
            benchmark=benchmark,
            start_date=dates[0],
            end_date=dates[-1],
            n_resamples=1000,
            seed=20261231,
            delistings_included=False,
            pit_constituents_supplied=False,
        )

    assert report.verdict_tag == VerdictTag.UNVERIFIED_EXPLORATORY
    assert "[SHORT_WINDOW_EXPLORATORY]" in report.exploratory_markers
    assert "[SURVIVORSHIP_BIAS_CAVEAT]" in report.exploratory_markers
    assert report.survivorship_caveat is True
    assert report.benchmark_series_type == BenchmarkSeriesType.PRICE_RETURN_ONLY
    assert report.n_hypotheses == 5
    assert len(report.thresholds_sha256) == 64

    by_id = {h.hypothesis_id: h for h in report.hypotheses}
    assert set(by_id.keys()) == {
        HypothesisId.H0_BASELINE,
        HypothesisId.H1_QUALITY,
        HypothesisId.H2_GOVERNANCE,
        HypothesisId.H3_EVENT_DEFERRAL,
        HypothesisId.H4_QUALITY_GOVERNANCE,
        HypothesisId.H5_FULL_OVERLAY,
    }
    # H1 excluded BADQUAL (NOT BANKCO -> SECTOR_EXEMPT_BANKING untouched!)
    assert by_id[HypothesisId.H1_QUALITY].excluded_symbol_months >= 2
    # H2 excluded INSIDER via native WATCH severity!
    assert by_id[HypothesisId.H2_GOVERNANCE].excluded_symbol_months >= 2
    # H3 deferred EVENTCO post-result entry to actionable_entry_date Open!
    assert by_id[HypothesisId.H3_EVENT_DEFERRAL].stress_results[0].deferred_entries == 1
    # Never emits HYPOTHESIS_SUPPORTED on exploratory window!
    for h in report.hypotheses:
        assert h.verdict != HypothesisVerdict.HYPOTHESIS_SUPPORTED

    # Event study de-duped BADQUAL Consolidated + Standalone on 2026-01-20!
    assert report.event_study.deduped_count == 1
    bad_obs = [o for o in report.event_study.observations if o.symbol == "BADQUAL"]
    assert len(bad_obs) == 1
    assert bad_obs[0].severity_bucket == "RISK"
    assert bad_obs[0].event_reaction_date == date(2026, 1, 21)
    assert dict(bad_obs[0].reaction_abnormal_returns)["T+0"] is not None
    assert dict(bad_obs[0].drift_abnormal_returns)["OPEN_TO_T+5"] is not None

    # JSON serialization strictly allow_nan=False
    payload = json.loads(format_ablation_json(report))
    assert payload["verdict_tag"] == "UNVERIFIED_EXPLORATORY"
    assert payload["benchmark_series_type"] == "PRICE_RETURN_ONLY"


def test_no_mcp_or_http_imports_in_ablation_audit() -> None:
    mod_dir = Path(__file__).parent.parent / "src" / "catalyst_terminal" / "ablation_audit"
    banned = {"mcp", "bigdata", "httpx", "requests", "urllib", "openai", "anthropic"}
    for py_file in mod_dir.rglob("*.py"):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert alias.name.split(".")[0] not in banned
            if isinstance(node, ast.ImportFrom) and node.module:
                assert node.module.split(".")[0] not in banned


def test_ohlcv_edge_cases_and_unsorted_quarantine(tmp_path: Path) -> None:
    unsorted = (
        OhlcvBar("UNSRT", date(2026, 1, 5), 100.0, None, None, 101.0, None),
        OhlcvBar("UNSRT", date(2026, 1, 2), 100.0, None, None, 100.0, None),
    )
    res = validate_split_continuity(unsorted)
    assert not res.is_valid
    assert res.quarantine is not None
    assert res.quarantine.reason == "UNSORTED_DATE"

    with pytest.raises(AblationValidationError, match="max_overnight_jump_ratio"):
        validate_split_continuity(unsorted[:1], max_overnight_jump_ratio=1.0)
    with pytest.raises(AblationValidationError, match="at least one"):
        validate_split_continuity(())

    bad_ext = tmp_path / "bars.txt"
    bad_ext.write_text("x", encoding="utf-8")
    with pytest.raises(AblationValidationError, match=r"\.csv"):
        load_ohlcv_csv(bad_ext)
    with pytest.raises(AblationValidationError, match=r"\.csv"):
        load_benchmark_csv(bad_ext, series_type=BenchmarkSeriesType.TRI)

    missing_cols = tmp_path / "nocols.csv"
    missing_cols.write_text("date,close\n2026-01-02,100\n", encoding="utf-8")
    with pytest.raises(AblationValidationError, match="open"):
        load_ohlcv_csv(missing_cols)

    bad_date = tmp_path / "baddate.csv"
    bad_date.write_text("date,open,close\nnot-a-date,10,11\n", encoding="utf-8")
    with pytest.raises(AblationValidationError, match="ISO date"):
        load_ohlcv_csv(bad_date)

    nan_open = tmp_path / "nanopen.csv"
    nan_open.write_text("date,open,close\n2026-01-02,nan,11\n", encoding="utf-8")
    with pytest.raises(AblationValidationError, match="positive"):
        load_ohlcv_csv(nan_open)

    nan_high = tmp_path / "nanhigh.csv"
    nan_high.write_text("date,open,high,close\n2026-01-02,10,inf,11\n", encoding="utf-8")
    with pytest.raises(AblationValidationError, match="finite"):
        load_ohlcv_csv(nan_high)

    empty_csv = tmp_path / "empty.csv"
    empty_csv.write_text("date,open,close\n\n", encoding="utf-8")
    with pytest.raises(AblationValidationError, match="no bars"):
        load_ohlcv_csv(empty_csv)
    with pytest.raises(AblationValidationError, match="no bars"):
        load_benchmark_csv(empty_csv, series_type=BenchmarkSeriesType.TRI)

    missing_dir = tmp_path / "nope"
    with pytest.raises(AblationValidationError, match="does not exist"):
        load_ohlcv_directory(missing_dir)


def test_portfolio_validation_and_held_no_churn_prevents_forced_sell() -> None:
    d0, d1, d2 = _trading_days(date(2026, 1, 1), 3)
    with pytest.raises(AblationValidationError, match="strictly after"):
        RebalancePlan(d1, d1, ())
    with pytest.raises(AblationValidationError, match="sum to"):
        RebalancePlan(d0, d1, (("AAA", 0.7), ("BBB", 0.5)))
    with pytest.raises(AblationValidationError, match="target_weight"):
        DeferredEntry("AAA", d1, 0.0)

    bars = {
        "AAA": (
            OhlcvBar("AAA", d0, 100.0, 101.0, 99.0, 100.0, 100.0),
            OhlcvBar("AAA", d1, 100.0, 101.0, 99.0, 100.0, 100.0),
            OhlcvBar("AAA", d2, 105.0, 106.0, 104.0, 105.0, 100.0),
        )
    }
    res = simulate_portfolio_stress(
        trading_dates=(d0, d1, d2),
        bars_by_symbol=bars,
        rebalance_plans=(
            RebalancePlan(d0, d1, (("AAA", 1.0),)),
            # d2 keeps AAA untouched even though target_slots is empty!
            RebalancePlan(d1, d2, (), held_no_churn_symbols=frozenset({"AAA"})),
        ),
        config=ExecutionFrictionConfig(slippage_bps_one_way=0.0, initial_capital_inr=10_000.0),
        multipliers=(1.0,),
    )[0]
    assert res.after_tax.trade_count == 1  # zero forced sell on d2!
    assert res.after_tax.total_return > 0.04


def test_runner_verdicts_standalone_first_dedupe_and_quarantine() -> None:
    from catalyst_terminal.ablation_audit.runner import _dedupe_filings, _judge_verdict
    from catalyst_terminal.pit_store.queries import StoredFiling

    dates = _trading_days(date(2026, 1, 1), 65)
    # SPLITCO has >5x jump -> quarantined cleanly while GOODCO runs
    bars = {
        "GOODCO": _make_bars("GOODCO", dates, start_px=100.0, daily_mult=1.001),
        "SPLITCO": (
            OhlcvBar("SPLITCO", dates[0], 100.0, 101.0, 99.0, 100.0, 100.0),
            OhlcvBar("SPLITCO", dates[1], 10.0, 11.0, 9.0, 10.0, 100.0),
        ),
        "EMPTYCO": (),
    }
    bench = BenchmarkSeries(
        name="MIDCAP 150 TRI",
        series_type=BenchmarkSeriesType.TRI,
        bars=tuple(BenchmarkBar(d, close=1000.0 * (1.001**i)) for i, d in enumerate(dates)),
    )
    with PitStore(":memory:") as store:
        report = run_preregistered_ablation(
            store=store,
            bars_by_symbol=bars,
            benchmark=bench,
            start_date=dates[0],
            end_date=dates[-1],
            n_resamples=1000,
        )
    assert report.benchmark_series_type == BenchmarkSeriesType.TRI
    assert len(report.data_integrity.quarantined) == 2
    assert {q.symbol for q in report.data_integrity.quarantined} == {"SPLITCO", "EMPTYCO"}

    # _dedupe_filings replaces earlier STANDALONE with later CONSOLIDATED on same release key
    sa = StoredFiling(
        seq_id="1",
        raw_seq_id="1",
        symbol="AAA",
        company_name="AAA Ltd",
        filing_category="financials",
        revision_type=FilingRevisionType.ORIGINAL,
        consolidation_scope=ConsolidationScope.STANDALONE,
        taxonomy=FilingTaxonomy.INDAS,
        period_start=date(2025, 4, 1),
        period_end=date(2025, 9, 30),
        board_meeting_approval_date=date(2026, 1, 20),
        reporting_quarter="Second",
        level_of_rounding="Lakhs",
        audited=False,
        effective_available_at_utc=_utc(2026, 1, 20, 10, 0, 0),
        availability_source=AvailabilitySource.BROADCAST,
        raw_sha256=None,
        revision_remark=None,
        is_legacy=False,
        facts=(),
    )
    consol = StoredFiling(
        seq_id="2",
        raw_seq_id="2",
        symbol="AAA",
        company_name="AAA Ltd",
        filing_category="financials",
        revision_type=FilingRevisionType.ORIGINAL,
        consolidation_scope=ConsolidationScope.CONSOLIDATED,
        taxonomy=FilingTaxonomy.INDAS,
        period_start=date(2025, 4, 1),
        period_end=date(2025, 9, 30),
        board_meeting_approval_date=date(2026, 1, 20),
        reporting_quarter="Second",
        level_of_rounding="Lakhs",
        audited=False,
        effective_available_at_utc=_utc(2026, 1, 20, 10, 5, 0),
        availability_source=AvailabilitySource.BROADCAST,
        raw_sha256=None,
        revision_remark=None,
        is_legacy=False,
        facts=(),
    )
    kept, dropped = _dedupe_filings((sa, consol))
    assert dropped == 1
    assert len(kept) == 1
    assert kept[0].consolidation_scope == ConsolidationScope.CONSOLIDATED

    # _judge_verdict distinguishes FULL_SAMPLE SUPPORTED vs EXPLORATORY vs REJECTED
    base_res = simulate_portfolio_stress(
        trading_dates=dates[:25],
        bars_by_symbol={"GOODCO": _make_bars("GOODCO", dates[:25], start_px=100.0, daily_mult=1.0)},
        rebalance_plans=(RebalancePlan(dates[0], dates[1], (("GOODCO", 1.0),)),),
        config=ExecutionFrictionConfig(slippage_bps_one_way=0.0),
        multipliers=(1.0,),
    )[0]
    win_res = simulate_portfolio_stress(
        trading_dates=dates[:25],
        bars_by_symbol={
            "GOODCO": _make_bars("GOODCO", dates[:25], start_px=100.0, daily_mult=1.005)
        },
        rebalance_plans=(RebalancePlan(dates[0], dates[1], (("GOODCO", 1.0),)),),
        config=ExecutionFrictionConfig(slippage_bps_one_way=0.0),
        multipliers=(1.0,),
    )[0]
    v_sup, _ = _judge_verdict(
        hypothesis_id=HypothesisId.H1_QUALITY,
        baseline_1x=base_res,
        strategy_1x=win_res,
        p_adj=0.01,
        n_days=24,
        is_exploratory=False,
    )
    v_exp, _ = _judge_verdict(
        hypothesis_id=HypothesisId.H1_QUALITY,
        baseline_1x=base_res,
        strategy_1x=win_res,
        p_adj=0.01,
        n_days=24,
        is_exploratory=True,
    )
    v_short, _ = _judge_verdict(
        hypothesis_id=HypothesisId.H1_QUALITY,
        baseline_1x=base_res,
        strategy_1x=win_res,
        p_adj=0.01,
        n_days=10,
        is_exploratory=False,
    )
    assert v_sup == HypothesisVerdict.HYPOTHESIS_SUPPORTED
    assert v_exp == HypothesisVerdict.EXPLORATORY_SIGNAL_UNVERIFIED
    assert v_short == HypothesisVerdict.HYPOTHESIS_REJECTED


def test_portfolio_rebalance_scaling_does_not_double_count_buy_charges() -> None:
    d0, d1 = _trading_days(date(2026, 1, 1), 2)
    bars = {
        "AAA": (
            OhlcvBar("AAA", d0, 100.0, 100.0, 100.0, 100.0, 1000.0),
            OhlcvBar("AAA", d1, 100.0, 100.0, 100.0, 100.0, 1000.0),
        ),
        "BBB": (
            OhlcvBar("BBB", d0, 100.0, 100.0, 100.0, 100.0, 1000.0),
            OhlcvBar("BBB", d1, 100.0, 100.0, 100.0, 100.0, 1000.0),
        ),
    }
    cfg = ExecutionFrictionConfig(
        slippage_bps_one_way=0.0,
        allow_fractional_shares=True,
        initial_capital_inr=1_000.0,
    )
    res = simulate_portfolio_stress(
        trading_dates=(d0, d1),
        bars_by_symbol=bars,
        rebalance_plans=(RebalancePlan(d0, d1, (("AAA", 0.5), ("BBB", 0.5))),),
        config=cfg,
        multipliers=(1.0,),
    )[0]
    # Budget is already charge-inclusive inside _buy(); cash left should be ~0, NOT ~₹1.15!
    assert res.equity_curve[1].cash_inr < 0.01


def test_portfolio_skips_partial_micro_trim_below_dp_fee_but_executes_full_exit() -> None:
    d0, d1, d2, d3 = _trading_days(date(2026, 1, 1), 4)
    # Buy 100 shares @ 10.0 on d1 (cost 1001.15 out of 1005.00 -> cash 3.85).
    # On d2, target_w=0.99 trims 1 share (gross sale ₹10.00 <= ₹17.70 CDSL DP) -> must SKIP!
    # On d3, target_w=0.0 forces full exit -> MUST execute!
    bars = {
        "AAA": tuple(
            OhlcvBar("AAA", d, 10.0, 10.0, 10.0, 10.0, 1000.0) for d in (d0, d1, d2, d3)
        )
    }
    cfg = ExecutionFrictionConfig(
        slippage_bps_one_way=0.0,
        allow_fractional_shares=False,
        initial_capital_inr=1_005.0,
    )
    res = simulate_portfolio_stress(
        trading_dates=(d0, d1, d2, d3),
        bars_by_symbol=bars,
        rebalance_plans=(
            RebalancePlan(d0, d1, (("AAA", 1.0),)),
            RebalancePlan(d1, d2, (("AAA", 0.99),)),
            RebalancePlan(d2, d3, ()),
        ),
        config=cfg,
        multipliers=(1.0,),
    )[0]
    assert res.equity_curve[2].cash_inr >= 0.0
    assert res.after_tax.trade_count == 2  # buy d1 + full exit d3; micro-trim d2 skipped!


def test_runner_bootstrap_slices_from_first_execution_date_not_idle_cash() -> None:
    # Jan 2026 has 22 weekdays -> first execution_date is 2026-02-02 (index 22).
    # Total 35 trading days leaves only 13 sessions from first execution_date onward (< 20!).
    dates = _trading_days(date(2026, 1, 1), 35)
    bars = {"GOODCO": _make_bars("GOODCO", dates, start_px=100.0, daily_mult=1.002)}
    bench = BenchmarkSeries(
        name="MIDCAP 150 TRI",
        series_type=BenchmarkSeriesType.TRI,
        bars=tuple(BenchmarkBar(d, close=1000.0 * (1.001**i)) for i, d in enumerate(dates)),
    )
    with PitStore(":memory:") as store:
        report = run_preregistered_ablation(
            store=store,
            bars_by_symbol=bars,
            benchmark=bench,
            start_date=dates[0],
            end_date=dates[-1],
            n_resamples=1000,
        )
    h1 = next(h for h in report.hypotheses if h.hypothesis_id == HypothesisId.H1_QUALITY)
    assert h1.bootstrap_vs_baseline_1x is not None
    assert h1.bootstrap_vs_baseline_1x.n_days == 13
    assert h1.bootstrap_vs_baseline_1x.detail == "INSUFFICIENT_OBSERVATIONS"
    assert h1.bootstrap_vs_baseline_1x.raw_p_value == 1.0


def test_runner_rejects_normalized_symbol_key_collisions() -> None:
    dates = _trading_days(date(2026, 1, 1), 10)
    bars = {
        "COFORGE": _make_bars("COFORGE", dates, start_px=100.0, daily_mult=1.001),
        "COFORGE.NS": _make_bars("COFORGE.NS", dates, start_px=100.0, daily_mult=1.001),
    }
    bench = BenchmarkSeries(
        name="MIDCAP 150 TRI",
        series_type=BenchmarkSeriesType.TRI,
        bars=tuple(BenchmarkBar(d, close=1000.0) for d in dates),
    )
    with PitStore(":memory:") as store:
        with pytest.raises(AblationValidationError, match="COFORGE"):
            run_preregistered_ablation(
                store=store,
                bars_by_symbol=bars,
                benchmark=bench,
                start_date=dates[0],
                end_date=dates[-1],
                n_resamples=1000,
            )


def test_event_study_ignores_same_day_earnings_calendar_flag_for_bucketing() -> None:
    dates = _trading_days(date(2026, 1, 1), 35)
    release_dt = date(2026, 1, 20)
    release_utc = _utc(2026, 1, 20, 11, 0, 0)  # 16:30 IST on meeting_date == release_dt!
    bars = {"CLEANEV": _make_bars("CLEANEV", dates, start_px=100.0, daily_mult=1.002)}
    bench = BenchmarkSeries(
        name="MIDCAP 150 TRI",
        series_type=BenchmarkSeriesType.TRI,
        bars=tuple(BenchmarkBar(d, close=1000.0 * (1.001**i)) for i, d in enumerate(dates)),
    )
    with PitStore(":memory:") as store:
        store.upsert_securities(
            (IndexConstituentRecord("CLEANEV", "Clean Ev", "IT", "EQ", "INE001A01001", "M150"),),
            updated_at_utc=_utc(2026, 1, 1),
        )
        store.upsert_board_meetings(
            (
                BoardMeetingRecord(
                    "CLEANEV",
                    "INE001A01001",
                    "Clean Ev",
                    release_dt,
                    "Results",
                    "Q3 results meeting",
                    _utc(2026, 1, 10, 10, 0, 0),
                    None,
                ),
            ),
            seen_at_utc=_utc(2026, 1, 10, 10, 0, 0),
        )
        store.ingest_integrated_batch(
            IntegratedFilingsBatch(
                "CLEANEV",
                (
                    FilingMetadata(
                        "e1",
                        "CLEANEV",
                        "Clean Ev",
                        "financials",
                        FilingRevisionType.ORIGINAL,
                        ConsolidationScope.CONSOLIDATED,
                        date(2025, 12, 31),
                        False,
                        release_utc,
                        None,
                        release_utc,
                        release_utc,
                        AvailabilitySource.BROADCAST,
                        None,
                        None,
                        None,
                        False,
                    ),
                ),
                {},
                (),
                0,
                (),
                False,
            ),
            ingested_at_utc=release_utc,
        )
        report = run_preregistered_ablation(
            store=store,
            bars_by_symbol=bars,
            benchmark=bench,
            start_date=dates[0],
            end_date=dates[-1],
            n_resamples=1000,
        )
    assert len(report.event_study.observations) == 1
    obs = report.event_study.observations[0]
    assert obs.severity_bucket == "CLEAN_INFO"
    assert "PRE_EARNINGS_BINARY_RISK" in obs.flag_codes  # preserved for auditability!


def test_v1_3_actual_benchmark_span_and_bootstrap_block_size_guard() -> None:
    from catalyst_terminal.ablation_audit.statistics import circular_block_bootstrap_test

    # C1: Requested 2020..2026 with only 30 actual benchmark days MUST stay SHORT_WINDOW!
    dates = _trading_days(date(2026, 1, 1), 30)
    bars = {"AAA": _make_bars("AAA", dates, start_px=100.0, daily_mult=1.001)}
    bench = BenchmarkSeries(
        name="MIDCAP 150 TRI",
        series_type=BenchmarkSeriesType.TRI,
        bars=tuple(BenchmarkBar(d, close=1000.0 * (1.001**i)) for i, d in enumerate(dates)),
    )
    with PitStore(":memory:") as store:
        rep = run_preregistered_ablation(
            store=store,
            bars_by_symbol=bars,
            benchmark=bench,
            start_date=date(2020, 1, 1),
            end_date=date(2026, 12, 31),
            delistings_included=True,
            pit_constituents_supplied=True,
            n_resamples=1000,
        )
    assert rep.is_short_window is True
    assert rep.verdict_tag == VerdictTag.UNVERIFIED_EXPLORATORY
    assert rep.start_date == dates[0]
    assert rep.end_date == dates[-1]
    assert rep.span_calendar_days == (dates[-1] - dates[0]).days

    # C2: block_size >= n must NOT collapse to false-positive p_adj ~ 0.0025
    res = circular_block_bootstrap_test([0.001] * 19 + [0.002], block_size=20, n_resamples=2000)
    assert res.raw_p_value == 1.0
    assert res.p_adj_bonferroni == 1.0
    assert res.detail == "BLOCK_SIZE_EXCEEDS_SAMPLE"


def test_v1_3_portfolio_negative_cash_and_pre_tax_cash_weight_isolation() -> None:
    d0, d1, d2, d3 = _trading_days(date(2026, 1, 1), 4)

    # A-M1a: crashed full exit (6 @ ₹1 < ₹17.70 DP) must not produce negative cash
    crash_bars = {
        "CRASH": (
            OhlcvBar("CRASH", d0, 15.0, 15.0, 15.0, 15.0, 100.0),
            OhlcvBar("CRASH", d1, 15.0, 15.0, 15.0, 15.0, 100.0),
            OhlcvBar("CRASH", d2, 1.0, 1.0, 1.0, 1.0, 100.0),
        )
    }
    crash_res = simulate_portfolio_stress(
        trading_dates=(d0, d1, d2),
        bars_by_symbol=crash_bars,
        rebalance_plans=(
            RebalancePlan(d0, d1, (("CRASH", 1.0),)),
            RebalancePlan(d1, d2, ()),
        ),
        config=ExecutionFrictionConfig(slippage_bps_one_way=0.0, initial_capital_inr=100.0),
        multipliers=(1.0,),
    )[0]
    assert crash_res.equity_curve[-1].cash_inr >= 0.0

    # A-M1b: partial micro-trim with gain tax pushing net proceeds < ₹0 must skip trim
    gain_bars = {
        "GAIN": (
            OhlcvBar("GAIN", d0, 1.0, 1.0, 1.0, 1.0, 1000.0),
            OhlcvBar("GAIN", d1, 1.0, 1.0, 1.0, 1.0, 1000.0),
            OhlcvBar("GAIN", d2, 18.0, 18.0, 18.0, 18.0, 1000.0),
        )
    }
    trim_res = simulate_portfolio_stress(
        trading_dates=(d0, d1, d2),
        bars_by_symbol=gain_bars,
        rebalance_plans=(
            RebalancePlan(d0, d1, (("GAIN", 1.0),)),
            RebalancePlan(d1, d2, (("GAIN", 0.99),)),
        ),
        config=ExecutionFrictionConfig(slippage_bps_one_way=0.0, initial_capital_inr=100.115),
        multipliers=(1.0,),
    )[0]
    assert trim_res.equity_curve[-1].cash_inr >= 0.0
    assert trim_res.after_tax.trade_count == 1  # micro-trim skipped!

    # A-M2: pre_tax avg_cash_weight uses pre_curve cash, NOT after_tax cash
    iso_bars = {
        "ISO": (
            OhlcvBar("ISO", d0, 100.0, 100.0, 100.0, 100.0, 1000.0),
            OhlcvBar("ISO", d1, 100.0, 200.0, 100.0, 200.0, 1000.0),
            OhlcvBar("ISO", d2, 200.0, 200.0, 200.0, 200.0, 1000.0),
            OhlcvBar("ISO", d3, 200.0, 200.0, 200.0, 200.0, 1000.0),
        )
    }
    iso_res = simulate_portfolio_stress(
        trading_dates=(d0, d1, d2, d3),
        bars_by_symbol=iso_bars,
        rebalance_plans=(
            RebalancePlan(d0, d1, (("ISO", 1.0),)),
            RebalancePlan(d1, d2, ()),
        ),
        config=ExecutionFrictionConfig(slippage_bps_one_way=0.0, initial_capital_inr=10_000.0),
        multipliers=(1.0,),
    )[0]
    assert iso_res.pre_tax.avg_cash_weight == pytest.approx(iso_res.after_tax.avg_cash_weight)

    # Unbounded slippage multiplier * bps >= 10_000 rejected
    with pytest.raises(AblationValidationError, match="slip"):
        simulate_portfolio_stress(
            trading_dates=(d0, d1),
            bars_by_symbol=iso_bars,
            rebalance_plans=(),
            config=ExecutionFrictionConfig(slippage_bps_one_way=5000.0),
            multipliers=(3.0,),
        )


def test_v1_3_event_study_bench_open_none_and_h3_h5_deferral_rescreen() -> None:
    from catalyst_terminal.nse_client.contracts import ParsedXbrlFiling, XbrlFactRecord

    dates = _trading_days(date(2026, 1, 1), 60)
    # A-M3: benchmark open=None with +5% overnight gap -> OPEN_TO_T+5 must be None (no fake -5%)
    rel_utc = _utc(2026, 1, 15, 11, 0, 0)
    bench_bars = tuple(
        BenchmarkBar(d, open=None, close=(105.0 if i >= 11 else 100.0))
        for i, d in enumerate(dates)
    )
    bench = BenchmarkSeries("IDX", BenchmarkSeriesType.PRICE_RETURN_ONLY, bench_bars)
    flat_bars = {
        "FLAT": tuple(OhlcvBar("FLAT", d, 100.0, 100.0, 100.0, 100.0, 1000.0) for d in dates),
    }
    with PitStore(":memory:") as store:
        store.ingest_integrated_batch(
            IntegratedFilingsBatch(
                "FLAT",
                (
                    FilingMetadata(
                        "f1", "FLAT", "Flat", "financials", FilingRevisionType.ORIGINAL,
                        ConsolidationScope.CONSOLIDATED, date(2025, 12, 31), False,
                        rel_utc, None, rel_utc, rel_utc, AvailabilitySource.BROADCAST,
                        None, None, None, False,
                    ),
                ),
                {}, (), 0, (), False,
            ),
            ingested_at_utc=rel_utc,
        )
        rep_es = run_preregistered_ablation(
            store=store,
            bars_by_symbol=flat_bars,
            benchmark=bench,
            start_date=dates[0],
            end_date=dates[-1],
            n_resamples=1000,
        )
    obs = rep_es.event_study.observations[0]
    assert dict(obs.drift_abnormal_returns)["OPEN_TO_T+5"] is None

    # A-M4: Prior-quarter REVISION before meeting does NOT trigger early entry;
    # and H5 re-evaluates H1/H2 at post-earnings eff (skipping newly flagged LOW_CFO_TO_PAT RISK).
    jan_end = date(2026, 1, 30)  # Friday EOM
    bm_date = date(2026, 2, 5)
    early_rev_utc = _utc(2026, 2, 2, 4, 30, 0)  # 10:00 IST before bm_date
    bad_q_utc = _utc(2026, 2, 5, 11, 30, 0)  # 17:00 IST on bm_date
    ev_bars = {
        "EVENTCO": tuple(OhlcvBar("EVENTCO", d, 100.0, 100.0, 100.0, 100.0, 1000.0) for d in dates),
    }
    bench_full = BenchmarkSeries(
        "IDX",
        BenchmarkSeriesType.TRI,
        tuple(BenchmarkBar(d, open=1000.0, close=1000.0) for d in dates),
    )
    bad_xbrl = ParsedXbrlFiling(
        taxonomy=FilingTaxonomy.INDAS,
        symbol="EVENTCO",
        isin="INE000A01001",
        scrip_code="1",
        consolidation_scope=ConsolidationScope.CONSOLIDATED,
        period_start=date(2025, 10, 1),
        period_end=date(2025, 12, 31),
        board_meeting_approval_date=bm_date,
        reporting_quarter="Second quarter",
        level_of_rounding="Lakhs",
        audited=False,
        facts=(
            XbrlFactRecord(
                "CashFlowsFromUsedInOperatingActivities",
                date(2025, 10, 1), date(2025, 12, 31), None, 92,
                "iso4217:INR", "-5", 10.0, None,
            ),
            XbrlFactRecord(
                "ProfitLossForPeriod",
                date(2025, 10, 1), date(2025, 12, 31), None, 92,
                "iso4217:INR", "-5", 1000.0, None,
            ),
        ),
        raw_sha256="b" * 64,
    )
    with PitStore(":memory:") as store:
        store.upsert_securities(
            (IndexConstituentRecord("EVENTCO", "Event Co", "IT", "EQ", "INE000A01001", "M150"),),
            updated_at_utc=_utc(2026, 1, 1),
        )
        store.upsert_board_meetings(
            (
                BoardMeetingRecord(
                    "EVENTCO", "INE000A01001", "Event Co", bm_date, "Results", "Q3",
                    _utc(2026, 1, 25, 10, 0, 0), None,
                ),
            ),
            seen_at_utc=_utc(2026, 1, 25, 10, 0, 0),
        )
        store.ingest_integrated_batch(
            IntegratedFilingsBatch(
                "EVENTCO",
                (
                    FilingMetadata(
                        "old_orig", "EVENTCO", "Event Co", "financials",
                        FilingRevisionType.ORIGINAL, ConsolidationScope.CONSOLIDATED,
                        date(2025, 9, 30), False,
                        _utc(2025, 11, 10, 10, 0, 0), None, None,
                        _utc(2025, 11, 10, 10, 0, 0), AvailabilitySource.BROADCAST,
                        None, None, None, False,
                    ),
                    FilingMetadata(
                        "rev_early", "EVENTCO", "Event Co", "financials",
                        FilingRevisionType.REVISION, ConsolidationScope.CONSOLIDATED,
                        date(2025, 9, 30), False,
                        early_rev_utc, None, None, early_rev_utc,
                        AvailabilitySource.BROADCAST, None, None, None, False,
                    ),
                    FilingMetadata(
                        "bad_q", "EVENTCO", "Event Co", "financials",
                        FilingRevisionType.ORIGINAL, ConsolidationScope.CONSOLIDATED,
                        date(2025, 12, 31), False,
                        bad_q_utc, None, None, bad_q_utc,
                        AvailabilitySource.BROADCAST, None, None, None, False,
                    ),
                ),
                {"bad_q": bad_xbrl}, (), 0, (), False,
            ),
            ingested_at_utc=bad_q_utc,
        )
        assert jan_end in dates
        rep_ev = run_preregistered_ablation(
            store=store,
            bars_by_symbol=ev_bars,
            benchmark=bench_full,
            start_date=dates[0],
            end_date=dates[-1],
            config=ExecutionFrictionConfig(slippage_bps_one_way=0.0),
            n_resamples=1000,
        )
    h3 = next(h for h in rep_ev.hypotheses if h.hypothesis_id == HypothesisId.H3_EVENT_DEFERRAL)
    h5 = next(h for h in rep_ev.hypotheses if h.hypothesis_id == HypothesisId.H5_FULL_OVERLAY)
    # H3 must wait until 2026-02-06 (after bm_date=2026-02-05), NOT enter on 2026-02-03!
    h3_curve = {p.session_date: p.cash_inr for p in h3.stress_results[0].equity_curve}
    assert h3_curve[date(2026, 2, 3)] == pytest.approx(1_000_000.0)
    assert h3_curve[date(2026, 2, 6)] < 1_000_000.0
    # H5 must NOT buy EVENTCO after bad_q triggers LOW_CFO_TO_PAT RISK!
    assert h5.stress_results[0].deferred_entries == 0





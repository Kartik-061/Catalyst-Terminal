"""Seeded circular block-bootstrap test with Bonferroni correction (pure stdlib)."""

from __future__ import annotations

import math
import random
from collections.abc import Sequence

from catalyst_terminal.ablation_audit.contracts import (
    PREREGISTERED_N_HYPOTHESES,
    AblationValidationError,
    BootstrapTestResult,
)

MIN_BOOTSTRAP_DAYS = 20
MIN_BOOTSTRAP_RESAMPLES = 1000


def _quantile(sorted_values: Sequence[float], q: float) -> float:
    if not sorted_values:
        return 0.0
    if len(sorted_values) == 1:
        return sorted_values[0]
    pos = q * (len(sorted_values) - 1)
    lo = math.floor(pos)
    hi = math.ceil(pos)
    if lo == hi:
        return sorted_values[lo]
    frac = pos - lo
    return sorted_values[lo] * (1.0 - frac) + sorted_values[hi] * frac


def circular_block_bootstrap_test(
    excess_daily_returns: Sequence[float],
    *,
    n_hypotheses: int = PREREGISTERED_N_HYPOTHESES,
    block_size: int = 5,
    n_resamples: int = 2000,
    seed: int = 20261231,
) -> BootstrapTestResult:
    """One-sided H_a: E[d_t] > 0 circular block bootstrap centered under H_0."""
    if isinstance(n_hypotheses, bool) or not isinstance(n_hypotheses, int) or n_hypotheses <= 0:
        raise AblationValidationError(f"n_hypotheses must be positive int, got {n_hypotheses!r}")
    if isinstance(block_size, bool) or not isinstance(block_size, int) or block_size <= 0:
        raise AblationValidationError(f"block_size must be positive int, got {block_size!r}")
    if (
        isinstance(n_resamples, bool)
        or not isinstance(n_resamples, int)
        or n_resamples < MIN_BOOTSTRAP_RESAMPLES
    ):
        raise AblationValidationError(
            f"n_resamples must be >= {MIN_BOOTSTRAP_RESAMPLES}, got {n_resamples!r}"
        )
    if isinstance(seed, bool) or not isinstance(seed, int):
        raise AblationValidationError(f"seed must be int, got {seed!r}")

    values: list[float] = []
    for raw in excess_daily_returns:
        if isinstance(raw, bool) or not math.isfinite(raw):
            raise AblationValidationError(
                f"excess_daily_returns must contain finite floats, got {raw!r}"
            )
        values.append(float(raw))

    n = len(values)
    if n < MIN_BOOTSTRAP_DAYS:
        obs_mean = sum(values) / n if n > 0 else 0.0
        return BootstrapTestResult(
            n_days=n,
            obs_mean_daily_excess=obs_mean,
            block_size=block_size,
            n_resamples=n_resamples,
            n_hypotheses=n_hypotheses,
            seed=seed,
            raw_p_value=1.0,
            p_adj_bonferroni=1.0,
            ci_low_95=obs_mean,
            ci_high_95=obs_mean,
            detail="INSUFFICIENT_OBSERVATIONS",
        )

    if block_size >= n:
        obs_mean = sum(values) / n
        return BootstrapTestResult(
            n_days=n,
            obs_mean_daily_excess=obs_mean,
            block_size=block_size,
            n_resamples=n_resamples,
            n_hypotheses=n_hypotheses,
            seed=seed,
            raw_p_value=1.0,
            p_adj_bonferroni=1.0,
            ci_low_95=obs_mean,
            ci_high_95=obs_mean,
            detail="BLOCK_SIZE_EXCEEDS_SAMPLE",
        )

    first = values[0]
    if all(v == first for v in values):
        return BootstrapTestResult(
            n_days=n,
            obs_mean_daily_excess=first,
            block_size=block_size,
            n_resamples=n_resamples,
            n_hypotheses=n_hypotheses,
            seed=seed,
            raw_p_value=1.0,
            p_adj_bonferroni=1.0,
            ci_low_95=first,
            ci_high_95=first,
            detail="ZERO_VARIANCE_EXCESS_RETURN",
        )

    obs_mean = sum(values) / n
    centered = [v - obs_mean for v in values]
    rng = random.Random(seed)
    num_blocks = math.ceil(n / block_size)

    exceed_count = 0
    boot_raw_means: list[float] = []
    for _ in range(n_resamples):
        raw_total = 0.0
        centered_total = 0.0
        remaining = n
        for _ in range(num_blocks):
            start = rng.randrange(n)
            take = block_size if remaining >= block_size else remaining
            for offset in range(take):
                idx = (start + offset) % n
                raw_total += values[idx]
                centered_total += centered[idx]
            remaining -= take
        if (centered_total / n) >= obs_mean:
            exceed_count += 1
        boot_raw_means.append(raw_total / n)

    boot_raw_means.sort()
    raw_p = (1 + exceed_count) / (n_resamples + 1)
    p_adj = min(1.0, raw_p * n_hypotheses)
    return BootstrapTestResult(
        n_days=n,
        obs_mean_daily_excess=obs_mean,
        block_size=block_size,
        n_resamples=n_resamples,
        n_hypotheses=n_hypotheses,
        seed=seed,
        raw_p_value=raw_p,
        p_adj_bonferroni=p_adj,
        ci_low_95=_quantile(boot_raw_means, 0.025),
        ci_high_95=_quantile(boot_raw_means, 0.975),
        detail="",
    )

"""Strict sparse OHLCV & benchmark CSV loaders plus validate_split_continuity guard."""

from __future__ import annotations

import csv
import io
import math
import os
from collections.abc import Sequence
from datetime import date
from pathlib import Path

from catalyst_terminal.ablation_audit.contracts import (
    AblationValidationError,
    BenchmarkBar,
    BenchmarkSeries,
    BenchmarkSeriesType,
    OhlcvBar,
    QuarantinedSymbol,
    SplitCheckResult,
)
from catalyst_terminal.nse_client.contracts import NseValidationError, normalize_nse_symbol


def _check_symlink_free(path: Path) -> None:
    if "\x00" in str(path):
        raise AblationValidationError(f"NUL byte in path: {path!r}")
    abs_path = Path(os.path.abspath(path))
    for candidate in (abs_path, *abs_path.parents):
        if candidate.is_symlink() or candidate.is_junction():
            raise AblationValidationError(f"Refusing symlink or junction path: {candidate}")


def _parse_iso_date(raw: str, context: str) -> date:
    text = raw.strip()
    if not text:
        raise AblationValidationError(f"Missing date in {context}")
    try:
        return date.fromisoformat(text)
    except ValueError as exc:
        raise AblationValidationError(f"Invalid ISO date {raw!r} in {context}") from exc


def _parse_req_pos_float(raw: str, field_name: str, context: str) -> float:
    text = raw.strip()
    if not text:
        raise AblationValidationError(f"Missing required {field_name} in {context}")
    try:
        value = float(text)
    except ValueError as exc:
        raise AblationValidationError(f"Invalid {field_name} {raw!r} in {context}") from exc
    if not math.isfinite(value) or value <= 0.0:
        raise AblationValidationError(
            f"{field_name} must be positive and finite, got {raw!r} in {context}"
        )
    return value


def _parse_opt_float(raw: str | None, field_name: str, context: str) -> float | None:
    if raw is None:
        return None
    text = raw.strip()
    if not text:
        return None
    try:
        value = float(text)
    except ValueError as exc:
        raise AblationValidationError(f"Invalid {field_name} {raw!r} in {context}") from exc
    if not math.isfinite(value):
        raise AblationValidationError(f"{field_name} must be finite, got {raw!r} in {context}")
    return value


def _norm_sym(raw: str, context: str) -> str:
    try:
        return normalize_nse_symbol(raw)
    except NseValidationError as exc:
        raise AblationValidationError(f"Invalid symbol {raw!r} in {context}") from exc


def validate_split_continuity(
    bars: Sequence[OhlcvBar],
    *,
    max_overnight_jump_ratio: float = 5.0,
) -> SplitCheckResult:
    """Reject duplicate/unsorted dates and quarantine >max_overnight_jump_ratio glitches."""
    if (
        isinstance(max_overnight_jump_ratio, bool)
        or not math.isfinite(max_overnight_jump_ratio)
        or max_overnight_jump_ratio <= 1.0
    ):
        raise AblationValidationError(
            f"max_overnight_jump_ratio must be finite and > 1.0, got {max_overnight_jump_ratio!r}"
        )
    if not bars:
        raise AblationValidationError("validate_split_continuity requires at least one bar")

    symbol = bars[0].symbol
    if any(b.symbol != symbol for b in bars):
        raise AblationValidationError("validate_split_continuity requires bars from one symbol")

    min_ratio = 1.0 / max_overnight_jump_ratio
    prev = bars[0]
    for cur in bars[1:]:
        if cur.session_date == prev.session_date:
            return SplitCheckResult(
                symbol=symbol,
                is_valid=False,
                bars=tuple(bars),
                quarantine=QuarantinedSymbol(
                    symbol=symbol,
                    reason="DUPLICATE_DATE",
                    detail=f"Duplicate bar on {cur.session_date.isoformat()}",
                    first_bad_date=cur.session_date,
                ),
            )
        if cur.session_date < prev.session_date:
            return SplitCheckResult(
                symbol=symbol,
                is_valid=False,
                bars=tuple(bars),
                quarantine=QuarantinedSymbol(
                    symbol=symbol,
                    reason="UNSORTED_DATE",
                    detail=(
                        f"Date {cur.session_date.isoformat()} precedes "
                        f"{prev.session_date.isoformat()}"
                    ),
                    first_bad_date=cur.session_date,
                ),
            )
        open_ratio = cur.open / prev.close
        close_ratio = cur.close / prev.close
        worst_ratio = max(open_ratio, close_ratio)
        lowest_ratio = min(open_ratio, close_ratio)
        if worst_ratio > max_overnight_jump_ratio or lowest_ratio < min_ratio:
            flagged_ratio = (
                worst_ratio if worst_ratio > max_overnight_jump_ratio else lowest_ratio
            )
            return SplitCheckResult(
                symbol=symbol,
                is_valid=False,
                bars=tuple(bars),
                quarantine=QuarantinedSymbol(
                    symbol=symbol,
                    reason="UNADJUSTED_SPLIT_OR_GLITCH",
                    detail=(
                        f"Overnight jump {flagged_ratio:.4f}x on {cur.session_date.isoformat()} "
                        f"exceeds {max_overnight_jump_ratio:.2f}x bound"
                    ),
                    first_bad_date=cur.session_date,
                    observed_ratio=flagged_ratio,
                ),
            )
        prev = cur

    return SplitCheckResult(symbol=symbol, is_valid=True, bars=tuple(bars), quarantine=None)


def load_ohlcv_csv(
    path: Path | str,
    *,
    symbol: str | None = None,
) -> tuple[OhlcvBar, ...]:
    """Load split-adjusted daily OHLCV CSV requiring positive finite Open and Close."""
    csv_path = Path(path)
    _check_symlink_free(csv_path)
    if csv_path.suffix.lower() != ".csv":
        raise AblationValidationError(f"Refusing non-.csv OHLCV file: {csv_path.name!r}")
    if not csv_path.is_file():
        raise AblationValidationError(f"OHLCV CSV does not exist: {csv_path}")

    default_sym = _norm_sym(symbol, csv_path.name) if symbol is not None else None
    text = csv_path.read_text(encoding="utf-8-sig")
    reader = csv.DictReader(io.StringIO(text, newline=""))
    headers = (
        {c.strip().lower() for c in reader.fieldnames if c is not None}
        if reader.fieldnames is not None
        else set()
    )
    if not {"date", "open", "close"}.issubset(headers):
        raise AblationValidationError(
            f"OHLCV CSV {csv_path.name} missing required columns date/open/close"
        )

    bars: list[OhlcvBar] = []
    for raw_row in reader:
        row = {k.strip().lower(): (v if v is not None else "") for k, v in raw_row.items() if k}
        if not any(v.strip() for v in row.values()):
            continue
        row_sym_raw = row.get("symbol", "").strip()
        row_sym = (
            _norm_sym(row_sym_raw, csv_path.name)
            if row_sym_raw
            else (
                default_sym if default_sym is not None else _norm_sym(csv_path.stem, csv_path.name)
            )
        )
        session_date = _parse_iso_date(row.get("date", ""), csv_path.name)
        open_px = _parse_req_pos_float(row.get("open", ""), "open", csv_path.name)
        close_px = _parse_req_pos_float(row.get("close", ""), "close", csv_path.name)
        high_px = _parse_opt_float(row.get("high"), "high", csv_path.name)
        low_px = _parse_opt_float(row.get("low"), "low", csv_path.name)
        vol = _parse_opt_float(row.get("volume"), "volume", csv_path.name)
        bars.append(OhlcvBar(row_sym, session_date, open_px, high_px, low_px, close_px, vol))

    if not bars:
        raise AblationValidationError(f"OHLCV CSV {csv_path.name} contains no bars")
    return tuple(bars)


def load_ohlcv_directory(
    dir_path: Path | str,
    *,
    max_overnight_jump_ratio: float = 5.0,
) -> tuple[dict[str, tuple[OhlcvBar, ...]], tuple[QuarantinedSymbol, ...]]:
    """Load all *.csv OHLCV files, validating split continuity and quarantining bad symbols."""
    root = Path(dir_path)
    _check_symlink_free(root)
    if not root.is_dir():
        raise AblationValidationError(f"OHLCV directory does not exist: {root}")

    grouped: dict[str, list[OhlcvBar]] = {}
    for entry in sorted(root.iterdir(), key=lambda p: p.name):
        if entry.suffix.lower() != ".csv":
            continue
        for bar in load_ohlcv_csv(entry):
            grouped.setdefault(bar.symbol, []).append(bar)

    valid: dict[str, tuple[OhlcvBar, ...]] = {}
    quarantined: list[QuarantinedSymbol] = []
    for sym in sorted(grouped.keys()):
        res = validate_split_continuity(
            grouped[sym], max_overnight_jump_ratio=max_overnight_jump_ratio
        )
        if res.is_valid:
            valid[sym] = res.bars
        elif res.quarantine is not None:
            quarantined.append(res.quarantine)
    return valid, tuple(quarantined)


def load_benchmark_csv(
    path: Path | str,
    *,
    series_type: BenchmarkSeriesType,
    benchmark_name: str = "NIFTY MIDCAP 150",
) -> BenchmarkSeries:
    """Load benchmark daily CSV preserving explicit TRI vs PRICE_RETURN_ONLY label."""
    if not benchmark_name.strip():
        raise AblationValidationError("benchmark_name must be non-empty")
    csv_path = Path(path)
    _check_symlink_free(csv_path)
    if csv_path.suffix.lower() != ".csv":
        raise AblationValidationError(f"Refusing non-.csv benchmark file: {csv_path.name!r}")
    if not csv_path.is_file():
        raise AblationValidationError(f"Benchmark CSV does not exist: {csv_path}")

    text = csv_path.read_text(encoding="utf-8-sig")
    reader = csv.DictReader(io.StringIO(text, newline=""))
    headers = (
        {c.strip().lower() for c in reader.fieldnames if c is not None}
        if reader.fieldnames is not None
        else set()
    )
    if not {"date", "close"}.issubset(headers):
        raise AblationValidationError(
            f"Benchmark CSV {csv_path.name} missing required columns date/close"
        )

    bars: list[BenchmarkBar] = []
    prev_date: date | None = None
    for raw_row in reader:
        row = {k.strip().lower(): (v if v is not None else "") for k, v in raw_row.items() if k}
        if not any(v.strip() for v in row.values()):
            continue
        dt = _parse_iso_date(row.get("date", ""), csv_path.name)
        if prev_date is not None and dt <= prev_date:
            raise AblationValidationError(
                f"Benchmark CSV dates must be strictly increasing: "
                f"{dt.isoformat()} after {prev_date.isoformat()}"
            )
        prev_date = dt
        close_px = _parse_req_pos_float(row.get("close", ""), "close", csv_path.name)
        open_raw = row.get("open")
        open_px = _parse_opt_float(open_raw, "open", csv_path.name)
        bars.append(BenchmarkBar(session_date=dt, close=close_px, open=open_px))

    if not bars:
        raise AblationValidationError(f"Benchmark CSV {csv_path.name} contains no bars")
    return BenchmarkSeries(name=benchmark_name.strip(), series_type=series_type, bars=tuple(bars))

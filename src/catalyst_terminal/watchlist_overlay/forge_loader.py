"""Strictly read-only Forge-Terminal CSV watchlist loader (never touches DB/.env/keys)."""

from __future__ import annotations

import csv
import io
import math
import os
import re
from datetime import date
from pathlib import Path

from catalyst_terminal.nse_client.contracts import NseValidationError, normalize_nse_symbol
from catalyst_terminal.watchlist_overlay.contracts import (
    ForgeWatchlistSnapshot,
    OverlayValidationError,
)

_FILENAME_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})-(seed|rotation)\.csv$")
_SELL_CLEAR_EPS = 0.02  # Matches 2-decimal quantity rounding in Forge-Terminal logs.


def _check_symlink_free(path: Path) -> None:
    if "\x00" in str(path):
        raise OverlayValidationError(f"NUL byte in path: {path!r}")
    abs_path = Path(os.path.abspath(path))
    for candidate in (abs_path, *abs_path.parents):
        if candidate.is_symlink() or candidate.is_junction():
            raise OverlayValidationError(f"Refusing symlink or junction path: {candidate}")


def _validate_csv_file(
    path: Path,
    expected_kind: str | None = None,
    *,
    require_exists: bool = True,
) -> tuple[str, str]:
    _check_symlink_free(path)
    if path.suffix.lower() != ".csv":
        raise OverlayValidationError(f"Refusing non-.csv file: {path.name!r}")
    match = _FILENAME_RE.fullmatch(path.name)
    if match is None:
        raise OverlayValidationError(
            f"CSV filename does not match YYYY-MM-DD-(seed|rotation).csv pattern: {path.name!r}"
        )
    file_date, kind = match.group(1), match.group(2)
    try:
        date.fromisoformat(file_date)
    except ValueError as exc:
        raise OverlayValidationError(f"Invalid calendar date in CSV filename: {path.name!r}") from (
            exc
        )
    if expected_kind is not None and kind != expected_kind:
        raise OverlayValidationError(f"Expected {expected_kind} CSV, got {path.name!r}")
    if require_exists and not path.is_file():
        raise OverlayValidationError(f"CSV file does not exist: {path}")
    return file_date, kind


def _parse_positive_qty(raw: str, context: str) -> float:
    try:
        qty = float(raw.strip())
    except ValueError as exc:
        raise OverlayValidationError(f"Invalid qty {raw!r} in {context}") from exc
    if not math.isfinite(qty) or qty <= 0.0:
        raise OverlayValidationError(f"Non-positive or non-finite qty {raw!r} in {context}")
    return qty


def _strip_comments(text: str) -> str:
    lines = [
        line for line in text.splitlines() if line.strip() and not line.lstrip().startswith("#")
    ]
    return "\n".join(lines)


def _norm_sym(raw: str, context: str) -> str:
    try:
        return normalize_nse_symbol(raw)
    except NseValidationError as exc:
        raise OverlayValidationError(f"Invalid symbol {raw!r} in {context}") from exc


def load_forge_active_holdings(
    records_dir: Path | str,
    *,
    rotation_csv: Path | None = None,
) -> ForgeWatchlistSnapshot:
    """Reconstruct active Forge-Terminal holdings strictly read-only from seed + rotation CSVs."""
    raw_dir = str(records_dir)
    if not raw_dir or raw_dir != raw_dir.strip():
        raise OverlayValidationError(f"Invalid records_dir: {records_dir!r}")
    root = Path(raw_dir)
    _check_symlink_free(root)
    if not root.is_dir():
        raise OverlayValidationError(f"Forge records directory does not exist: {root}")

    cutoff_name: str | None = None
    cutoff_date: str | None = None
    if rotation_csv is not None:
        cutoff_date, _ = _validate_csv_file(
            rotation_csv,
            expected_kind="rotation",
            require_exists=False,
        )
        if rotation_csv.resolve().parent != root.resolve():
            raise OverlayValidationError(
                f"rotation_csv must reside inside records_dir {root}: {rotation_csv}"
            )
        if not rotation_csv.is_file():
            raise OverlayValidationError(f"CSV file does not exist: {rotation_csv}")
        cutoff_name = rotation_csv.name

    ordered_files: list[tuple[str, int, str, Path, str]] = []
    for entry in sorted(root.iterdir(), key=lambda p: p.name):
        if entry.suffix.lower() != ".csv":
            continue
        match = _FILENAME_RE.fullmatch(entry.name)
        if match is None:
            continue
        file_date, kind = _validate_csv_file(entry)
        if cutoff_date is not None and file_date > cutoff_date:
            continue
        if kind == "rotation" and cutoff_name is not None and entry.name > cutoff_name:
            continue
        priority = 0 if kind == "seed" else 1
        ordered_files.append((file_date, priority, entry.name, entry, kind))

    ordered_files.sort(key=lambda item: (item[0], item[1], item[2]))
    if not any(item[4] == "seed" for item in ordered_files):
        raise OverlayValidationError(f"No YYYY-MM-DD-seed.csv file found in {root}")

    holdings: dict[str, float] = {}
    used_files: list[str] = []

    for _, _, _, csv_path, kind in ordered_files:
        cleaned = _strip_comments(csv_path.read_text(encoding="utf-8-sig"))
        reader = csv.DictReader(io.StringIO(cleaned))
        if reader.fieldnames is not None:
            reader.fieldnames = [c.strip() if c is not None else "" for c in reader.fieldnames]
        header_cols = set(reader.fieldnames) if reader.fieldnames is not None else set()
        if kind == "seed":
            if not {"symbol", "qty", "entry_price"}.issubset(header_cols):
                raise OverlayValidationError(f"Invalid seed CSV header in {csv_path.name}")
            for row in reader:
                if None in row or any(row.get(k) is None for k in ("symbol", "qty", "entry_price")):
                    raise OverlayValidationError(f"Malformed seed CSV row in {csv_path.name}")
                sym = _norm_sym((row.get("symbol") or ""), csv_path.name)
                qty = _parse_positive_qty((row.get("qty") or ""), csv_path.name)
                _parse_positive_qty((row.get("entry_price") or ""), csv_path.name)
                holdings[sym] = holdings.get(sym, 0.0) + qty
        else:
            if not {"date", "symbol", "side", "qty", "price"}.issubset(header_cols):
                raise OverlayValidationError(f"Invalid rotation CSV header in {csv_path.name}")
            for row in reader:
                if None in row or any(
                    row.get(k) is None for k in ("date", "symbol", "side", "qty", "price")
                ):
                    raise OverlayValidationError(f"Malformed rotation CSV row in {csv_path.name}")
                try:
                    date.fromisoformat((row.get("date") or "").strip())
                except ValueError as exc:
                    raise OverlayValidationError(
                        f"Invalid row date in {csv_path.name}: {row.get('date')!r}"
                    ) from exc
                sym = _norm_sym((row.get("symbol") or ""), csv_path.name)
                side = (row.get("side") or "").strip().upper()
                qty = _parse_positive_qty((row.get("qty") or ""), csv_path.name)
                _parse_positive_qty((row.get("price") or ""), csv_path.name)
                if side == "BUY":
                    holdings[sym] = holdings.get(sym, 0.0) + qty
                elif side == "SELL":
                    if sym not in holdings:
                        raise OverlayValidationError(
                            f"Rotation {csv_path.name} attempts to SELL unknown symbol {sym!r}"
                        )
                    remaining = holdings[sym] - qty
                    if remaining < -_SELL_CLEAR_EPS:
                        raise OverlayValidationError(
                            f"Rotation {csv_path.name} oversells {sym!r}: "
                            f"held {holdings[sym]}, sold {qty}"
                        )
                    if remaining <= _SELL_CLEAR_EPS:
                        holdings.pop(sym, None)
                    else:
                        holdings[sym] = remaining
                else:
                    raise OverlayValidationError(f"Invalid side {side!r} in {csv_path.name}")
        used_files.append(csv_path.name)

    return ForgeWatchlistSnapshot(
        symbols=tuple(sorted(holdings.keys())),
        source_files=tuple(used_files),
    )

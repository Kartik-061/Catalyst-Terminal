"""Path validation, atomic writes, and CSV/HTML/JSON/terminal sanitization."""

from __future__ import annotations

import html
import json
import os
import re
import tempfile
from datetime import UTC, datetime
from pathlib import Path, PurePath

_C1_OSC_RE = re.compile(r"\x9d[^\x9c\x07\x1b]*(?:\x9c|\x07|\x1b\\)?")
_C1_CSI_RE = re.compile(r"\x9b(?:[0-?]+[ -/]*[@-~]?|[ -/]+[@-~]|m)")
_DCS_RE = re.compile(r"\x1bP.*?(?:\x1b\\|\x9c|$)", re.DOTALL)
_OSC_RE = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)?")
_CSI_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
_BIDI_FMT_RE = re.compile(r"[\u200b-\u200f\u202a-\u202e\u2066-\u2069\ufeff]")
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]+")
_CSV_DANGEROUS_PREFIXES = ("=", "+", "-", "@", "\t", "\r", "\n", "|", "%")
_WIN_RESERVED_NAMES = frozenset(
    {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)),
     *(f"LPT{i}" for i in range(1, 10))}
)


class CliError(Exception):
    """Base error for Catalyst-Terminal reporter CLI."""


class CliValidationError(CliError):
    """Raised when CLI paths, flags, or timestamp inputs fail validation."""


def _check_drive_relative(
    path: PurePath,
    raw_path: Path | str,
    *,
    os_name: str = os.name,
) -> None:
    if path.drive and not path.root:
        raise CliValidationError(f"Drive-relative path refused: {raw_path!r}")
    if os_name == "nt" and path.root and not path.drive:
        raise CliValidationError(f"Drive-relative path refused: {raw_path!r}")


def _validate_raw_path(raw_path: Path | str) -> Path:
    raw_str = str(raw_path)
    if (
        not raw_str
        or "\x00" in raw_str
        or raw_str != raw_str.strip()
        or raw_str in {".", ".."}
    ):
        raise CliValidationError(f"Invalid path: {raw_path!r}")
    path = Path(raw_str) if isinstance(raw_path, str) else raw_path
    if not path.parts or path.name in {"", ".", ".."}:
        raise CliValidationError(f"Invalid path: {raw_path!r}")
    _check_drive_relative(path, raw_path)
    for idx, part in enumerate(path.parts):
        if idx == 0 and path.drive:
            continue
        if ":" in part:
            raise CliValidationError(f"NTFS alternate data stream / ':' refused: {raw_path!r}")
        if part not in {".", ".."} and part.endswith("."):
            raise CliValidationError(f"Trailing dot path segment refused: {raw_path!r}")
        stem = part.split(".", 1)[0].upper()
        if stem in _WIN_RESERVED_NAMES:
            raise CliValidationError(f"Windows reserved device name refused: {raw_path!r}")
    return path


def _check_symlink_free(path: Path) -> None:
    abs_path = Path(os.path.abspath(path))
    for candidate in (abs_path, *abs_path.parents):
        if candidate.is_symlink() or candidate.is_junction():
            raise CliValidationError(f"Refusing symlink or junction path: {candidate}")


def validate_output_file_path(
    raw_path: Path | str,
    *,
    ensure_parent: bool = True,
) -> Path:
    """Validate output file path checking all symlinks strictly before mkdir."""
    path = _validate_raw_path(raw_path)
    _check_symlink_free(path)
    if path.exists() and path.is_dir():
        raise CliValidationError(f"Output path points to a directory: {path}")
    if ensure_parent:
        path.parent.mkdir(parents=True, exist_ok=True)
    return path


def validate_input_file_path(
    raw_path: Path | str,
    *,
    suffix: str | None = ".csv",
) -> Path:
    """Validate existing input file path rejecting symlinks and unexpected suffixes."""
    path = _validate_raw_path(raw_path)
    _check_symlink_free(path)
    if suffix is not None and path.suffix.lower() != suffix.lower():
        raise CliValidationError(f"Expected {suffix} file, got {path.name!r}")
    if not path.is_file():
        raise CliValidationError(f"Input file does not exist: {path}")
    return path


def validate_directory_path(
    raw_path: Path | str,
    *,
    must_exist: bool = False,
    create: bool = False,
) -> Path:
    """Validate directory path checking all symlinks strictly before mkdir."""
    path = _validate_raw_path(raw_path)
    _check_symlink_free(path)
    if path.exists() and not path.is_dir():
        raise CliValidationError(f"Directory path points to a file: {path}")
    if must_exist and not path.is_dir():
        raise CliValidationError(f"Directory does not exist: {path}")
    if create:
        path.mkdir(parents=True, exist_ok=True)
    return path


def atomic_write_text(
    target: Path | str,
    content: str,
    *,
    prefix: str = ".catalyst_",
) -> Path:
    """Write UTF-8 text atomically via temp file + os.replace with error cleanup."""
    validated = validate_output_file_path(target, ensure_parent=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="",
            dir=validated.parent,
            prefix=prefix,
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, validated)
    except BaseException:
        if tmp_path is not None and tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise
    return validated


def csv_safe_cell(value: object) -> str:
    """Neutralize Excel/Sheets formula injection while leaving safe values intact."""
    if value is None:
        return ""
    text = str(value)
    stripped = _BIDI_FMT_RE.sub("", text).lstrip(" \t")
    if text and (
        text[0] in _CSV_DANGEROUS_PREFIXES
        or (stripped and stripped[0] in _CSV_DANGEROUS_PREFIXES)
    ):
        return f"'{text}"
    return text


def sanitize_terminal_text(value: object) -> str:
    """Strip ANSI/C1 CSI/OSC/DCS/ESC, C0/C1 controls, and bidi format chars."""
    if value is None:
        return ""
    text = str(value)
    text = _DCS_RE.sub(" ", text)
    text = _OSC_RE.sub(" ", text)
    text = _C1_OSC_RE.sub(" ", text)
    text = _CSI_RE.sub(" ", text)
    text = _C1_CSI_RE.sub(" ", text)
    text = text.replace("\x1b", " ")
    text = _BIDI_FMT_RE.sub("", text)
    return _CTRL_RE.sub(" ", text).strip()


def escape_html(value: object) -> str:
    """Escape dynamic content strictly with quote=True for XSS-safe HTML output."""
    return html.escape(str(value), quote=True)


def strict_json_dumps(payload: object) -> str:
    """Serialize JSON strictly rejecting NaN and Infinity."""
    return json.dumps(payload, indent=2, allow_nan=False)


def parse_aware_iso_utc(raw: str, *, field_name: str = "--as-of") -> datetime:
    """Parse ISO-8601 datetime requiring explicit timezone offset, normalized to UTC."""
    text = raw.strip()
    if not text:
        raise CliValidationError(f"{field_name} must be a non-empty timezone-aware ISO-8601 string")
    normalized = f"{text[:-1]}+00:00" if text.endswith(("Z", "z")) else text
    try:
        dt = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise CliValidationError(f"Invalid ISO-8601 datetime for {field_name}: {raw!r}") from exc
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise CliValidationError(
            f"{field_name} must include an explicit timezone offset (e.g. Z or +05:30): {raw!r}"
        )
    return dt.astimezone(UTC)

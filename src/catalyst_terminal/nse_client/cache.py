"""Symlink-safe atomic TTL disk cache and immutable seq_id/URL XBRL archive cache."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

from catalyst_terminal.nse_client.contracts import NseValidationError


def _is_link_or_junction(path: Path) -> bool:
    return path.is_symlink() or path.is_junction()


def _validate_cache_path(raw_path: Path | str) -> Path:
    raw_str = str(raw_path)
    if not raw_str or raw_str != raw_str.strip() or raw_str in {".", ".."}:
        raise NseValidationError(f"Invalid cache path: {raw_path!r}")
    path = Path(raw_str) if isinstance(raw_path, str) else raw_path
    if not path.parts or path.name in {"", ".", ".."}:
        raise NseValidationError(f"Invalid cache path: {raw_path!r}")
    abs_path = Path(os.path.abspath(path))
    for candidate in (abs_path, *abs_path.parents):
        if _is_link_or_junction(candidate):
            raise NseValidationError(f"Refusing symlink cache path or ancestor: {candidate}")
    if path.exists() and not path.is_dir():
        raise NseValidationError(f"Cache root points to a non-directory file: {path}")
    return path


def _validate_file_target(path: Path) -> None:
    abs_path = Path(os.path.abspath(path))
    for candidate in (abs_path, *abs_path.parents):
        if _is_link_or_junction(candidate):
            raise NseValidationError(f"Refusing symlink cache target or ancestor: {candidate}")


def _atomic_write_bytes(target: Path, data: bytes) -> None:
    _validate_file_target(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=target.parent, prefix=".tmp_", suffix=".cache")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.replace(tmp_name, target)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class DiskResponseCache:
    """TTL disk cache for JSON/CSV responses plus immutable archival XBRL caching."""

    def __init__(
        self,
        *,
        root: Path | str = Path("data/cache/nse"),
        now_fn: Callable[[], datetime] | None = None,
    ) -> None:
        self.root = _validate_cache_path(root)
        self._now_fn = now_fn or (lambda: datetime.now(UTC))
        self.root.mkdir(parents=True, exist_ok=True)
        (self.root / "responses").mkdir(parents=True, exist_ok=True)
        (self.root / "xbrl").mkdir(parents=True, exist_ok=True)

    def _response_paths(self, key: str) -> tuple[Path, Path]:
        digest = _sha256_hex(key.encode("utf-8"))
        base = self.root / "responses" / digest
        return base.with_suffix(".body"), base.with_suffix(".meta.json")

    def _xbrl_paths(self, seq_id: str, xbrl_url: str) -> tuple[Path, Path]:
        canonical = f"{seq_id.strip()}::{xbrl_url.strip()}"
        digest = _sha256_hex(canonical.encode("utf-8"))
        base = self.root / "xbrl" / digest
        return base.with_suffix(".xml"), base.with_suffix(".meta.json")

    def get_text(self, key: str, *, ttl_seconds: float) -> str | None:
        """Return cached UTF-8 text when present, uncorrupted, and within TTL."""
        body_path, meta_path = self._response_paths(key)
        _validate_file_target(body_path)
        _validate_file_target(meta_path)
        if not body_path.is_file() or not meta_path.is_file():
            return None
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            cached_at = datetime.fromisoformat(str(meta["cached_at_utc"]))
            if cached_at.tzinfo is None or cached_at.utcoffset() is None:
                return None
            expected_sha = str(meta["sha256"])
            age = (self._now_fn() - cached_at).total_seconds()
            if age < 0.0 or age > ttl_seconds:
                return None
            raw = body_path.read_bytes()
            if _sha256_hex(raw) != expected_sha:
                return None
            return raw.decode("utf-8")
        except (OSError, ValueError, KeyError, TypeError, UnicodeDecodeError):
            return None

    def put_text(self, key: str, content: str) -> Path:
        """Persist UTF-8 text response atomically with SHA-256 and UTC timestamp metadata."""
        body_path, meta_path = self._response_paths(key)
        raw = content.encode("utf-8")
        meta = {
            "key": key,
            "cached_at_utc": self._now_fn().astimezone(UTC).isoformat(),
            "sha256": _sha256_hex(raw),
            "bytes": len(raw),
        }
        _atomic_write_bytes(body_path, raw)
        _atomic_write_bytes(meta_path, json.dumps(meta, indent=2).encode("utf-8"))
        return body_path

    def get_xbrl(self, *, seq_id: str, xbrl_url: str) -> tuple[bytes, str] | None:
        """Return archived (xml_bytes, sha256) if already downloaded and integrity-verified."""
        xml_path, meta_path = self._xbrl_paths(seq_id, xbrl_url)
        _validate_file_target(xml_path)
        _validate_file_target(meta_path)
        if not xml_path.is_file() or not meta_path.is_file():
            return None
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            expected_sha = str(meta["sha256"])
            raw = xml_path.read_bytes()
        except (OSError, ValueError, KeyError, TypeError):
            return None
        actual_sha = _sha256_hex(raw)
        if actual_sha != expected_sha:
            return None
        return raw, actual_sha

    def put_xbrl(self, *, seq_id: str, xbrl_url: str, content: bytes) -> tuple[Path, str]:
        """Store immutable XBRL XML bytes atomically indexed by seq_id + xbrl_url."""
        xml_path, meta_path = self._xbrl_paths(seq_id, xbrl_url)
        digest = _sha256_hex(content)
        meta = {
            "seq_id": seq_id.strip(),
            "xbrl_url": xbrl_url.strip(),
            "cached_at_utc": self._now_fn().astimezone(UTC).isoformat(),
            "sha256": digest,
            "bytes": len(content),
        }
        _atomic_write_bytes(xml_path, content)
        _atomic_write_bytes(meta_path, json.dumps(meta, indent=2).encode("utf-8"))
        return xml_path, digest

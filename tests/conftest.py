"""Shared pytest configuration enforcing strict offline isolation."""

from __future__ import annotations

import socket
from pathlib import Path
from typing import Any

import pytest

FIXTURES_DIR = Path(__file__).parent / "fixtures" / "nse"


def _blocked_network(*_args: Any, **_kwargs: Any) -> Any:
    raise RuntimeError("Live network access is blocked in offline pytest")


@pytest.fixture(autouse=True)
def block_live_sockets(monkeypatch: pytest.MonkeyPatch) -> None:
    """Block outbound socket connections across every test in the suite."""
    monkeypatch.setattr(socket.socket, "connect", _blocked_network)
    monkeypatch.setattr(socket.socket, "connect_ex", _blocked_network)
    monkeypatch.setattr(socket, "create_connection", _blocked_network)


@pytest.fixture
def nse_fixtures_dir() -> Path:
    """Return path to captured 2026-12-31 NSE JSON/CSV/XML fixtures."""
    return FIXTURES_DIR

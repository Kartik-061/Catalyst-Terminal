"""Unit tests for scripts/floor_guard.py (C3, A-M8, and AST hardening)."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType

import pytest


def _load_floor_guard() -> ModuleType:
    guard_path = Path(__file__).resolve().parent.parent / "scripts" / "floor_guard.py"
    spec = importlib.util.spec_from_file_location("floor_guard_mod", guard_path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    import sys

    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


fg = _load_floor_guard()


def _check_ast_on_snippet(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    rel_path: str,
    code: str,
    touched_lines: set[int] | None = None,
) -> list[object]:
    target = tmp_path / rel_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(code, encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    lines = (
        touched_lines
        if touched_lines is not None
        else set(range(1, len(code.splitlines()) + 1))
    )
    findings: list[object] = []
    fg._check_python_ast_rules([rel_path], {rel_path: lines}, findings)
    return findings


def test_catches_lxml_etree_and_importlib_unsafe_xml(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lxml_code = "from lxml import " + "etree\n"
    f1 = _check_ast_on_snippet(tmp_path, monkeypatch, "src/a.py", lxml_code)
    assert any(item.rule == "unsafe-xml-import" for item in f1)

    imp_code = "import importlib\nmod = importlib.import_module('xml." + "etree.ElementTree')\n"
    f2 = _check_ast_on_snippet(tmp_path, monkeypatch, "src/b.py", imp_code)
    assert any(item.rule == "unsafe-xml-import" for item in f2)


def test_catches_multiline_and_getattr_fillna(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    attr_name = "fill" + "na"
    multi = f"res = (\n    df\n    .{attr_name}(0)\n)\n"
    # Touch ONLY line 3 (the method call line), not line 1 where Call.lineno starts.
    f1 = _check_ast_on_snippet(tmp_path, monkeypatch, "src/c.py", multi, touched_lines={3})
    assert any(item.rule == "no-fillna-fabrication" for item in f1)

    dyn = f"getattr(df, '{attr_name}')(0)\n"
    f2 = _check_ast_on_snippet(tmp_path, monkeypatch, "src/d.py", dyn)
    assert any(item.rule == "no-fillna-fabrication" for item in f2)


def test_catches_multi_pass_except_stub(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    code = "try:\n    x = 1\nexcept ValueError:\n    pass\n    pass\n"
    findings = _check_ast_on_snippet(tmp_path, monkeypatch, "src/e.py", code)
    assert any(item.rule == "unfinished-work" for item in findings)


def test_catches_test_network_aliases_socket_and_none_transport(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cases = [
        "import httpx as h\nh." + "get('https://example.com')\n",
        "from httpx import " + "get\n" + "get('https://example.com')\n",
        "from httpx import Client\nClient(transport=" + "None)\n",
        "from urllib import request\nrequest." + "urlopen('https://example.com')\n",
        "import socket\nsocket." + "socket().connect(('example.com', 443))\n",
        "import urllib3\nurllib3." + "request('GET', 'https://example.com')\n",
        "import aiohttp\n",
    ]
    for idx, code in enumerate(cases):
        findings = _check_ast_on_snippet(tmp_path, monkeypatch, f"tests/test_net_{idx}.py", code)
        assert any(item.rule == "live-network-in-tests" for item in findings), f"Missed: {code!r}"


def test_allows_mock_transport_in_tests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    code = (
        "import httpx\n"
        "t = httpx.MockTransport(lambda req: httpx.Response(200))\n"
        "c = httpx.Client(transport=t)\n"
    )
    findings = _check_ast_on_snippet(tmp_path, monkeypatch, "tests/test_ok.py", code)
    assert findings == []


def test_forbidden_db_wal_shm_and_case_insensitive_suppressions() -> None:
    for path in (
        "data/catalyst_pit.db-wal",
        "data/catalyst_pit.db-shm",
        "data/catalyst_pit.sqlite3-journal",
    ):
        assert any(pat.search(path) for pat in fg.FORBIDDEN_FILENAME_PATTERNS), path

    suppressions = [
        "x = 1  #" + " NOQA",
        "x = 1  #" + " TYPE: IGNORE",
        "#" + " mypy: disable-error-code=arg-type",
    ]
    for line in suppressions:
        assert any(pat.search(line) for pat in fg.SUPPRESSION_PATTERNS), line


def test_catches_skip_import_variants() -> None:
    skip_lines = [
        "from pytest " + "import skip\n",
        "from unittest " + "import skip\n",
        "import pytest as pt\n@pt.mark." + "skip\n",
    ]
    for line in skip_lines:
        assert any(pat.search(line) for pat in fg.SKIP_PATTERNS), line

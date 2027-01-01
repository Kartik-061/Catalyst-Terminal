#!/usr/bin/env python3
"""Diff-scoped enforcement of the CONSTRAINTS.md floor for Catalyst-Terminal.

Usage:
    python scripts/floor_guard.py [--base <git-ref>]

Exit codes:
    0: Clean
    1: One or more floor violations detected
    2: Guard could not execute (not a git repo, git failure, etc.)
"""

from __future__ import annotations

import argparse
import ast
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

# Construct forbidden marker patterns dynamically so this guard never self-matches on unborn HEAD.
SUPPRESSION_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"#\s*(?:ruff:\s*)?" + "noqa", re.IGNORECASE),
    re.compile(r"#\s*type:\s*" + "ignore", re.IGNORECASE),
    re.compile(r"#\s*mypy:\s*ignore-" + "errors", re.IGNORECASE),
    re.compile(r"#\s*mypy:\s*disable-error-" + "code", re.IGNORECASE),
    re.compile(r"#\s*pragma:\s*no\s+" + "cover", re.IGNORECASE),
    re.compile(r"@ts-" + "ignore", re.IGNORECASE),
    re.compile(r"@ts-" + "nocheck", re.IGNORECASE),
    re.compile(r"eslint-" + "disable", re.IGNORECASE),
    re.compile(r"biome-" + "ignore", re.IGNORECASE),
    re.compile(r"nosem" + "grep", re.IGNORECASE),
    re.compile(r"gitleaks:" + "allow", re.IGNORECASE),
)

STUB_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\braise\s+NotImplemented" + r"Error\b"),
    re.compile(r"\b(?:TO" + r"DO|FIX" + r"ME)\b"),
    re.compile(r"except(?:\s+[^:]+)?:\s*(?:pass|\.\.\.)\s*$"),
)

SKIP_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\b\w+\.mark\.(?:skip|skipif|xfail)\b"),
    re.compile(r"\bpytest\.(?:skip|xfail)\("),
    re.compile(r"\bfrom\s+pytest\s+import\b.*\b(?:skip|xfail)\b"),
    re.compile(r"\bfrom\s+unittest\s+import\b.*\bskip(?:If|Unless)?\b"),
    re.compile(r"@unittest\.skip(?:If|Unless)?\b"),
)

BROKER_MUTATION_PATTERN = re.compile(
    r"\b(?:"
    + "|".join(
        (
            "place" + "Order",
            "place" + "Order" + "FullResponse",
            "modify" + "Order",
            "cancel" + "Order",
            "gtt" + "Create" + "Rule",
            "gtt" + "Modify" + "Rule",
            "gtt" + "Cancel" + "Rule",
        )
    )
    + r")\b"
)

SECRET_VALUE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"),
    re.compile(
        r"""["']?(?:ANGEL_API_KEY|ANGEL_TOTP_KEY|ANGEL_CLIENT_CODE|api_key|apikey|"""
        r"""totp_key|totp_secret|jwtToken|refreshToken|feedToken|client_code|"""
        r"""clientcode|X-PrivateKey|password)["']?\s*[:=]\s*"""
        r"""["'][A-Za-z0-9+/=_.-]{6,}["']""",
        re.IGNORECASE,
    ),
    re.compile(
        r"""["']?(?:ANGEL_PIN|\bpin\b)["']?\s*[:=]\s*["'][0-9]{4,}["']""",
        re.IGNORECASE,
    ),
    re.compile(
        r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{6,}(?![A-Za-z0-9_-])"
    ),
    re.compile(r"\bBearer\s+[A-Za-z0-9+/=._-]{10,}"),
)

FORBIDDEN_FILENAME_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(^|/)\.env(\.|$)"),
    re.compile(r"broker.*\.json$", re.IGNORECASE),
    re.compile(r"angel.*\.json$", re.IGNORECASE),
    re.compile(r"fyers.*\.json$", re.IGNORECASE),
    re.compile(r"credentials", re.IGNORECASE),
    re.compile(r"token.*\.txt$", re.IGNORECASE),
    re.compile(r"\.(?:db|sqlite|sqlite3)(?:-(?:wal|shm|journal))?$", re.IGNORECASE),
)

UNSAFE_XML_PREFIXES: tuple[str, ...] = (
    "xml." + "etree",
    "xml." + "dom",
    "xml." + "sax",
    "xml." + "parsers",
    "lxml." + "etree",
)

FORBIDDEN_ATTR_CALL = "fill" + "na"

DIRECT_HTTP_FUNCS: frozenset[str] = frozenset(
    {"get", "post", "put", "delete", "patch", "head", "options", "request", "stream"}
)

MIN_BEFORE = re.compile(r"(>=|>|≥|at least|minimum|\bmin\b|no less than|not fall|not drop)\s*$")
MAX_BEFORE = re.compile(
    r"(<=|<|≤|at most|maximum|\bmax\b|no more than|under|below|not grow|not exceed)\s*$"
)
MIN_AFTER = re.compile(r"^\s*\S*\s*(?:\|\s*)?(or more|or higher|must not fall|must not drop)")
MAX_AFTER = re.compile(r"^\s*\S*\s*(?:\|\s*)?(or less|or lower|must not grow|must not exceed)")


@dataclass(frozen=True, slots=True)
class DiffLine:
    """Single added or removed diff line."""

    file: str
    line_no: int
    text: str


@dataclass(frozen=True, slots=True)
class Finding:
    """Recorded floor violation."""

    rule: str
    file: str
    location: str
    detail: str


def _run_git(args: list[str]) -> str | None:
    """Execute git and return stdout, or None on fatal failure."""
    proc = subprocess.run(
        ["git", *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if proc.returncode == 0:
        return proc.stdout
    return None


def _unquote_git_path(raw: str) -> str:
    cleaned = raw.strip()
    if len(cleaned) >= 2 and cleaned.startswith('"') and cleaned.endswith('"'):
        cleaned = bytes(cleaned[1:-1], "utf-8").decode("unicode_escape")
    return re.sub(r"^[ab]/", "", cleaned).replace("\\", "/")


def _is_python_file(rel_path: str) -> bool:
    return rel_path.endswith(".py")


def _is_src_python_file(rel_path: str) -> bool:
    return rel_path.startswith("src/") and _is_python_file(rel_path)


def _is_test_file(rel_path: str) -> bool:
    name = Path(rel_path).name
    return rel_path.startswith("tests/") and (name.startswith("test_") or name.endswith("_test.py"))


def _is_any_tests_python_file(rel_path: str) -> bool:
    return rel_path.startswith("tests/") and _is_python_file(rel_path)


def _is_constraints(rel_path: str) -> bool:
    return rel_path == "CONSTRAINTS.md"


def _rule_key(text: str) -> str | None:
    stripped = text.strip()
    if (
        stripped.startswith("|")
        and not stripped.startswith("|---")
        and not stripped.startswith("| *(")
    ):
        cells = [cell.strip() for cell in stripped.split("|") if cell.strip()]
        if cells and cells[0] not in {"Dimension", "Metric", "ID"}:
            return cells[0]
        return None
    if re.match(r"^[-*] ", stripped):
        return stripped[2:].split(":")[0].strip()
    return None


def _extract_thresholds(text: str) -> list[tuple[float, str | None]]:
    out: list[tuple[float, str | None]] = []
    for match in re.finditer(r"\d+(?:\.\d+)?", text):
        before = text[max(0, match.start() - 24) : match.start()].lower()
        after = text[match.end() : match.end() + 40].lower()
        direction: str | None
        if MIN_BEFORE.search(before) or MIN_AFTER.search(after):
            direction = "min"
        elif MAX_BEFORE.search(before) or MAX_AFTER.search(after):
            direction = "max"
        else:
            direction = None
        out.append((float(match.group(0)), direction))
    return out


def _collect_unborn_head() -> tuple[list[DiffLine], list[DiffLine], list[str], list[str]]:
    """Collect working-tree non-ignored files when HEAD does not exist yet."""
    files_raw = _run_git(["ls-files", "--cached", "--others", "--exclude-standard"])
    if files_raw is None:
        raise RuntimeError("Could not enumerate files on unborn HEAD")

    added: list[DiffLine] = []
    all_files = [_unquote_git_path(line) for line in files_raw.splitlines() if line.strip()]
    for rel in all_files:
        path = Path(rel)
        if not path.is_file():
            continue
        try:
            content = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for idx, line in enumerate(content.splitlines(), start=1):
            added.append(DiffLine(file=rel, line_no=idx, text=line))
    return added, [], [], all_files


def _parse_unified_diff(diff_text: str) -> tuple[list[DiffLine], list[DiffLine], list[str]]:
    added: list[DiffLine] = []
    removed: list[DiffLine] = []
    deleted: list[str] = []

    current_file = ""
    old_file = ""
    in_header = False
    add_line = 0
    rem_line = 0

    for line in diff_text.splitlines():
        if line.startswith("diff "):
            in_header = True
            continue
        if line.startswith("@@"):
            in_header = False
            m = re.search(r"-(\d+)(?:,\d+)?\s+\+(\d+)(?:,\d+)?", line)
            rem_line = int(m.group(1)) if m else 1
            add_line = int(m.group(2)) if m else 1
            continue
        if in_header:
            if line.startswith("--- "):
                old_file = _unquote_git_path(line[4:])
            elif line.startswith("+++ "):
                raw_new = line[4:].strip()
                if raw_new == "/dev/null":
                    current_file = old_file
                    deleted.append(old_file)
                else:
                    current_file = _unquote_git_path(raw_new)
            continue
        if line.startswith("+"):
            added.append(DiffLine(file=current_file, line_no=add_line, text=line[1:]))
            add_line += 1
        elif line.startswith("-"):
            removed.append(DiffLine(file=current_file, line_no=rem_line, text=line[1:]))
            rem_line += 1

    return added, removed, deleted


def _collect_diff_against_ref(
    base_ref: str,
) -> tuple[list[DiffLine], list[DiffLine], list[str], list[str]]:
    tracked_diff = _run_git(
        ["diff", "--no-renames", "--unified=0", "--end-of-options", base_ref, "--"]
    )
    if tracked_diff is None:
        raise RuntimeError(f"Failed to diff against {base_ref}")
    added, removed, deleted = _parse_unified_diff(tracked_diff)

    untracked_raw = _run_git(["ls-files", "--others", "--exclude-standard"])
    if untracked_raw is None:
        raise RuntimeError("Failed to list untracked files")

    untracked_files = [
        _unquote_git_path(line) for line in untracked_raw.splitlines() if line.strip()
    ]
    for rel in untracked_files:
        path = Path(rel)
        if not path.is_file():
            continue
        content = path.read_text(encoding="utf-8", errors="replace")
        for idx, text in enumerate(content.splitlines(), start=1):
            added.append(DiffLine(file=rel, line_no=idx, text=text))

    all_files_raw = _run_git(["ls-files", "--cached", "--others", "--exclude-standard"])
    all_files = (
        [_unquote_git_path(line) for line in all_files_raw.splitlines() if line.strip()]
        if all_files_raw is not None
        else untracked_files
    )
    return added, removed, deleted, all_files


def _parse_touched_ast(rel: str, added_lines_by_file: dict[str, set[int]]) -> ast.AST | None:
    if rel not in added_lines_by_file:
        return None
    path = Path(rel)
    if not path.is_file():
        return None
    try:
        return ast.parse(path.read_text(encoding="utf-8", errors="replace"), filename=rel)
    except SyntaxError:
        return None


def _is_unsafe_xml_module(module_name: str) -> bool:
    return any(
        module_name == prefix or module_name.startswith(f"{prefix}.")
        for prefix in UNSAFE_XML_PREFIXES
    )


def _node_touches(node: ast.AST, touched_lines: set[int]) -> bool:
    start = getattr(node, "lineno", None)
    if start is None:
        return False
    end = getattr(node, "end_lineno", None) or start
    return any(ln in touched_lines for ln in range(start, end + 1))


def _is_pass_or_ellipsis(stmt: ast.stmt) -> bool:
    if isinstance(stmt, ast.Pass):
        return True
    return (
        isinstance(stmt, ast.Expr)
        and isinstance(stmt.value, ast.Constant)
        and stmt.value.value is Ellipsis
    )


def _collect_import_aliases(
    tree: ast.AST,
) -> tuple[dict[str, str], dict[str, str]]:
    """Return (module_alias -> module_name, symbol_alias -> qualified_name)."""
    mod_aliases: dict[str, str] = {}
    sym_aliases: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                bound = alias.asname or alias.name.split(".")[0]
                if alias.asname:
                    mod_aliases[alias.asname] = alias.name
                else:
                    mod_aliases[bound] = alias.name if "." not in alias.name else bound
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            for alias in node.names:
                bound = alias.asname or alias.name
                qual = f"{mod}.{alias.name}" if mod else alias.name
                sym_aliases[bound] = qual
                if mod == "urllib" and alias.name == "request":
                    mod_aliases[bound] = "urllib.request"
                elif mod == "http" and alias.name == "client":
                    mod_aliases[bound] = "http.client"
    return mod_aliases, sym_aliases


def _check_python_ast_rules(
    rel_paths: list[str],
    added_lines_by_file: dict[str, set[int]],
    findings: list[Finding],
) -> None:
    """Enforce AST-level checks on modified/added Python files."""
    for rel in rel_paths:
        if not _is_python_file(rel):
            continue
        tree = _parse_touched_ast(rel, added_lines_by_file)
        if tree is None:
            continue
        touched_lines = added_lines_by_file[rel]
        is_src = _is_src_python_file(rel)
        is_test_py = _is_any_tests_python_file(rel)
        mod_aliases, sym_aliases = _collect_import_aliases(tree)

        for node in ast.walk(tree):
            if (
                not is_test_py
                and isinstance(node, ast.ExceptHandler)
                and node.body
                and (
                    node.lineno in touched_lines
                    or any(_node_touches(stmt, touched_lines) for stmt in node.body)
                )
                and all(_is_pass_or_ellipsis(stmt) for stmt in node.body)
            ):
                findings.append(
                    Finding(
                        "unfinished-work",
                        rel,
                        f"L{node.lineno}",
                        "empty except stub (pass/...)",
                    )
                )

            if is_src and isinstance(node, ast.Call) and _node_touches(node, touched_lines):
                if isinstance(node.func, ast.Attribute) and node.func.attr == FORBIDDEN_ATTR_CALL:
                    findings.append(
                        Finding(
                            "no-fillna-fabrication",
                            rel,
                            f"L{node.lineno}",
                            f"disallowed .{FORBIDDEN_ATTR_CALL}() call in src/",
                        )
                    )
                elif (
                    isinstance(node.func, ast.Name)
                    and node.func.id == "getattr"
                    and len(node.args) >= 2
                    and isinstance(node.args[1], ast.Constant)
                    and node.args[1].value == FORBIDDEN_ATTR_CALL
                ):
                    findings.append(
                        Finding(
                            "no-fillna-fabrication",
                            rel,
                            f"L{node.lineno}",
                            f"disallowed getattr(..., '{FORBIDDEN_ATTR_CALL}') in src/",
                        )
                    )
                elif (
                    isinstance(node.func, ast.Attribute)
                    and node.func.attr == "import_module"
                    and node.args
                    and isinstance(node.args[0], ast.Constant)
                    and isinstance(node.args[0].value, str)
                    and _is_unsafe_xml_module(node.args[0].value)
                ):
                    findings.append(
                        Finding(
                            "unsafe-xml-import",
                            rel,
                            f"L{node.lineno}",
                            f"use defusedxml instead of import_module({node.args[0].value!r})",
                        )
                    )

            if is_src and isinstance(node, ast.Import) and _node_touches(node, touched_lines):
                for alias in node.names:
                    if _is_unsafe_xml_module(alias.name):
                        findings.append(
                            Finding(
                                "unsafe-xml-import",
                                rel,
                                f"L{node.lineno}",
                                f"use defusedxml instead of importing {alias.name}",
                            )
                        )

            if is_src and isinstance(node, ast.ImportFrom) and _node_touches(node, touched_lines):
                mod = node.module or ""
                if (
                    _is_unsafe_xml_module(mod)
                    or (
                        mod == "xml"
                        and any(
                            alias.name in {"etree", "dom", "sax", "parsers"} for alias in node.names
                        )
                    )
                    or (mod == "lxml" and any(alias.name == "etree" for alias in node.names))
                ):
                    findings.append(
                        Finding(
                            "unsafe-xml-import",
                            rel,
                            f"L{node.lineno}",
                            f"use defusedxml instead of importing from {mod}",
                        )
                    )

            if is_test_py and isinstance(node, ast.Import) and _node_touches(node, touched_lines):
                for alias in node.names:
                    if (
                        alias.name == "http.client"
                        or alias.name.startswith("http.client.")
                        or alias.name == "urllib3"
                        or alias.name.startswith("urllib3.")
                        or alias.name == "aiohttp"
                        or alias.name.startswith("aiohttp.")
                    ):
                        findings.append(
                            Finding(
                                "live-network-in-tests",
                                rel,
                                f"L{node.lineno}",
                                f"direct import {alias.name} forbidden in tests/",
                            )
                        )

            if (
                is_test_py
                and isinstance(node, ast.ImportFrom)
                and _node_touches(node, touched_lines)
            ):
                mod = node.module or ""
                if (
                    mod == "http.client"
                    or mod == "urllib3"
                    or mod.startswith("urllib3.")
                    or mod == "aiohttp"
                    or mod.startswith("aiohttp.")
                    or (mod == "http" and any(a.name == "client" for a in node.names))
                ):
                    findings.append(
                        Finding(
                            "live-network-in-tests",
                            rel,
                            f"L{node.lineno}",
                            f"direct import from {mod} forbidden in tests/",
                        )
                    )
                if mod == "urllib.request" and any(a.name == "urlopen" for a in node.names):
                    findings.append(
                        Finding(
                            "live-network-in-tests",
                            rel,
                            f"L{node.lineno}",
                            "direct urlopen import forbidden in tests/",
                        )
                    )

            if is_test_py and isinstance(node, ast.Call) and _node_touches(node, touched_lines):
                _check_live_network_call_in_test(rel, node, mod_aliases, sym_aliases, findings)


def _has_non_none_transport(node: ast.Call) -> bool:
    for kw in node.keywords:
        if kw.arg == "transport":
            return not (isinstance(kw.value, ast.Constant) and kw.value.value is None)
    return False


def _check_live_network_call_in_test(
    rel: str,
    node: ast.Call,
    mod_aliases: dict[str, str],
    sym_aliases: dict[str, str],
    findings: list[Finding],
) -> None:
    """Reject unmocked direct HTTP or raw outbound socket calls in tests/."""
    func = node.func
    if isinstance(func, ast.Name):
        resolved = sym_aliases.get(func.id, func.id)
        if resolved in {"urlopen", "urllib.request.urlopen"}:
            findings.append(
                Finding(
                    "live-network-in-tests",
                    rel,
                    f"L{node.lineno}",
                    "direct urlopen() forbidden in tests/",
                )
            )
            return
        if resolved.startswith("httpx."):
            attr = resolved.split(".", 1)[1]
            if attr in DIRECT_HTTP_FUNCS:
                findings.append(
                    Finding(
                        "live-network-in-tests",
                        rel,
                        f"L{node.lineno}",
                        f"direct {resolved}() forbidden in tests/; use httpx.MockTransport",
                    )
                )
            elif attr in {"Client", "AsyncClient"} and not _has_non_none_transport(node):
                findings.append(
                    Finding(
                        "live-network-in-tests",
                        rel,
                        f"L{node.lineno}",
                        f"{resolved}() in tests/ must pass non-None transport=httpx.MockTransport",
                    )
                )
        elif resolved.startswith("requests.") and resolved.split(".", 1)[1] in (
            DIRECT_HTTP_FUNCS | {"Session"}
        ):
            findings.append(
                Finding(
                    "live-network-in-tests",
                    rel,
                    f"L{node.lineno}",
                    f"direct {resolved}() forbidden in tests/",
                )
            )
        elif resolved in {"socket.socket", "socket.create_connection"}:
            findings.append(
                Finding(
                    "live-network-in-tests",
                    rel,
                    f"L{node.lineno}",
                    f"direct {resolved}() forbidden in tests/",
                )
            )
        return

    if not isinstance(func, ast.Attribute) or not isinstance(func.value, ast.Name):
        if (
            isinstance(func, ast.Attribute)
            and func.attr == "urlopen"
            and isinstance(func.value, ast.Attribute)
            and func.value.attr == "request"
        ):
            findings.append(
                Finding(
                    "live-network-in-tests",
                    rel,
                    f"L{node.lineno}",
                    "direct urllib.request.urlopen() forbidden in tests/",
                )
            )
        return

    owner_raw = func.value.id
    owner = mod_aliases.get(owner_raw, owner_raw)
    attr = func.attr
    if owner == "httpx" and attr in DIRECT_HTTP_FUNCS:
        findings.append(
            Finding(
                "live-network-in-tests",
                rel,
                f"L{node.lineno}",
                f"direct httpx.{attr}() forbidden in tests/; use httpx.MockTransport",
            )
        )
    elif owner == "httpx" and attr in {"Client", "AsyncClient"}:
        if not _has_non_none_transport(node):
            findings.append(
                Finding(
                    "live-network-in-tests",
                    rel,
                    f"L{node.lineno}",
                    f"httpx.{attr}() in tests/ must pass non-None transport=httpx.MockTransport",
                )
            )
    elif owner == "requests" and attr in (DIRECT_HTTP_FUNCS | {"Session"}):
        findings.append(
            Finding(
                "live-network-in-tests",
                rel,
                f"L{node.lineno}",
                f"direct requests.{attr}() forbidden in tests/",
            )
        )
    elif owner == "urllib.request" and attr == "urlopen":
        findings.append(
            Finding(
                "live-network-in-tests",
                rel,
                f"L{node.lineno}",
                "direct urllib.request.urlopen() forbidden in tests/",
            )
        )
    elif owner == "socket" and attr in {"create_connection", "socket"}:
        findings.append(
            Finding(
                "live-network-in-tests",
                rel,
                f"L{node.lineno}",
                f"direct socket.{attr}() forbidden in tests/",
            )
        )
    elif owner in {"urllib3", "aiohttp"}:
        findings.append(
            Finding(
                "live-network-in-tests",
                rel,
                f"L{node.lineno}",
                f"direct {owner}.{attr}() forbidden in tests/",
            )
        )


def _is_exception_table_row(text: str) -> bool:
    stripped = text.strip()
    if not stripped.startswith("|") or stripped.startswith("|---") or stripped.startswith("| *("):
        return False
    cells = [c.strip() for c in stripped.split("|") if c.strip()]
    if len(cells) < 5 or cells[0] == "ID":
        return False
    return len(cells) >= 6


def _check_constraints_diff(
    added: list[DiffLine],
    removed: list[DiffLine],
    findings: list[Finding],
) -> None:
    removed_rules = [
        line for line in removed if _is_constraints(line.file) and _rule_key(line.text)
    ]
    added_rules = [
        line for line in added if _is_constraints(line.file) and _rule_key(line.text)
    ]

    for rem in removed_rules:
        key = _rule_key(rem.text)
        if _is_exception_table_row(rem.text):
            continue
        match = next((a for a in added_rules if _rule_key(a.text) == key), None)
        if match is None:
            findings.append(
                Finding("rule-removed", rem.file, f"L{rem.line_no}", rem.text.strip()[:100])
            )
            continue

        before = _extract_thresholds(rem.text)
        after = _extract_thresholds(match.text)
        if not before:
            if rem.text.strip() != match.text.strip():
                findings.append(
                    Finding(
                        "rule-weakened",
                        match.file,
                        f"L{match.line_no}",
                        f"{rem.text.strip()[:50]} -> {match.text.strip()[:50]}",
                    )
                )
            continue

        verdict: str | None = None
        for direction in ("min", "max", None):
            was = [n for n, d in before if d == direction]
            now = [n for n, d in after if d == direction]
            for idx, b_val in enumerate(was):
                if verdict is not None:
                    break
                if idx >= len(now):
                    verdict = "threshold-removed"
                    break
                n_val = now[idx]
                if n_val == b_val:
                    continue
                if direction == "min" and n_val < b_val:
                    verdict = "threshold-loosened"
                elif direction == "max" and n_val > b_val:
                    verdict = "threshold-loosened"
                elif direction is None:
                    verdict = "threshold-changed"
        if verdict is not None:
            findings.append(
                Finding(
                    verdict,
                    match.file,
                    f"L{match.line_no}",
                    f"{rem.text.strip()[:60]} -> {match.text.strip()[:60]}",
                )
            )
            continue

        rem_prose = re.sub(r"\d+(?:\.\d+)?%?", "<N>", rem.text).strip()
        add_prose = re.sub(r"\d+(?:\.\d+)?%?", "<N>", match.text).strip()
        if rem_prose != add_prose:
            findings.append(
                Finding(
                    "rule-weakened",
                    match.file,
                    f"L{match.line_no}",
                    f"{rem.text.strip()[:50]} -> {match.text.strip()[:50]}",
                )
            )


def run_floor_guard(base_ref: str | None = None) -> int:
    """Run all floor checks and return 0 (clean), 1 (violations), or 2 (error)."""
    top = _run_git(["rev-parse", "--show-toplevel"])
    if not top or not top.strip():
        print("floor-guard: not inside a git work tree", file=sys.stderr)
        return 2
    os.chdir(top.strip())

    has_head = _run_git(["rev-parse", "--verify", "HEAD"]) is not None
    try:
        if not has_head:
            added, removed, deleted, all_files = _collect_unborn_head()
        else:
            target = base_ref
            if target is None:
                target = "HEAD"
            else:
                mb = _run_git(["merge-base", target, "HEAD"])
                if not mb or not mb.strip():
                    print(f"floor-guard: no merge base against {target}", file=sys.stderr)
                    return 2
                target = mb.strip()
            added, removed, deleted, all_files = _collect_diff_against_ref(target)
    except RuntimeError as exc:
        print(f"floor-guard: {exc}", file=sys.stderr)
        return 2

    findings: list[Finding] = []
    added_lines_by_file: dict[str, set[int]] = {}

    for rel in all_files:
        for pat in FORBIDDEN_FILENAME_PATTERNS:
            if pat.search(rel):
                findings.append(
                    Finding("forbidden-secret-file", rel, "file", "sensitive file matched")
                )
                break

    for item in added:
        added_lines_by_file.setdefault(item.file, set()).add(item.line_no)

        if _is_constraints(item.file) and _is_exception_table_row(item.text):
            findings.append(
                Finding("new-exception", item.file, f"L{item.line_no}", item.text.strip()[:100])
            )
            continue

        if _is_python_file(item.file):
            for pat in SUPPRESSION_PATTERNS:
                if pat.search(item.text):
                    findings.append(
                        Finding(
                            "silenced-checker",
                            item.file,
                            f"L{item.line_no}",
                            item.text.strip()[:100],
                        )
                    )
                    break
            for pat in STUB_PATTERNS:
                if pat.search(item.text):
                    findings.append(
                        Finding(
                            "unfinished-work",
                            item.file,
                            f"L{item.line_no}",
                            item.text.strip()[:100],
                        )
                    )
                    break
            for pat in SKIP_PATTERNS:
                if pat.search(item.text):
                    findings.append(
                        Finding(
                            "test-made-easier",
                            item.file,
                            f"L{item.line_no}",
                            item.text.strip()[:100],
                        )
                    )
                    break
            if not _is_test_file(item.file) and BROKER_MUTATION_PATTERN.search(item.text):
                findings.append(
                    Finding(
                        "broker-mutation-disallowed",
                        item.file,
                        f"L{item.line_no}",
                        item.text.strip()[:100],
                    )
                )

        if not _is_test_file(item.file):
            for pat in SECRET_VALUE_PATTERNS:
                if pat.search(item.text):
                    findings.append(
                        Finding(
                            "secret-in-source",
                            item.file,
                            f"L{item.line_no}",
                            f"matched {pat.pattern[:32]}... [REDACTED]",
                        )
                    )
                    break

    _check_python_ast_rules(all_files, added_lines_by_file, findings)

    for deleted_file in deleted:
        if _is_test_file(deleted_file):
            findings.append(Finding("test-deleted", deleted_file, "file", "test file deleted"))

    for rem in removed:
        if (
            _is_test_file(rem.file)
            and rem.file not in deleted
            and re.search(r"\bassert\b", rem.text)
        ):
            findings.append(
                Finding("assertion-removed", rem.file, f"L{rem.line_no}", rem.text.strip()[:100])
            )

    if has_head:
        _check_constraints_diff(added, removed, findings)

    if not findings:
        print("floor-guard: clean")
        return 0

    print(f"floor-guard: {len(findings)} floor violation(s):", file=sys.stderr)
    for finding in findings:
        print(
            f"  [{finding.rule}] {finding.file}:{finding.location}: {finding.detail}",
            file=sys.stderr,
        )
    return 1


def main() -> int:
    parser = argparse.ArgumentParser(description="Catalyst-Terminal CONSTRAINTS.md floor guard")
    parser.add_argument("--base", default=None, help="Optional base git ref to compare against")
    args = parser.parse_args()
    return run_floor_guard(args.base)


if __name__ == "__main__":
    raise SystemExit(main())

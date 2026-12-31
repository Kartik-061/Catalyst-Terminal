# Constraints

Last reviewed: 2026-12-31 by Project CODEX

## Floor (always enforced, no setup required)

- No new suppression comments: `# noqa`, `# type: ignore`, `# mypy: ignore-errors`, `# pragma: no cover`, `@ts-ignore`, `@ts-nocheck`, `eslint-disable`, `biome-ignore`, `nosemgrep`, `gitleaks:allow`
- No unimplemented stubs: `raise NotImplementedError`, empty `except:` handlers (`pass` / `...`), or `TODO`/`FIXME` placeholders in shipped modules
- No skipped or deleted tests: no `@pytest.mark.skip`, `@pytest.mark.skipif`, `@pytest.mark.xfail`, or removed assertions without a tracked exception
- No secrets in source, tests, or logs: `.env`, `*broker*.json`, `*credentials*`, `*token*.txt`, `*.db`, and `*.sqlite*` stay gitignored; API keys, tokens, JWTs, and private keys never appear in source or logs
- Test filesystem isolation: zero unit or integration tests may read or write production SQLite DBs, CSVs, cache directories, or sibling repos (`tmp_path` or `:memory:` only)
- Offline test network isolation: zero live socket or HTTP calls in `pytest` (enforced via an autouse socket blocker in `tests/conftest.py` plus AST checks in `scripts/floor_guard.py`; literal `"nseindia"` URL strings remain permitted inside `MockTransport` fixtures)
- Zero automated broker execution: zero order-placement, order-modification, or GTT mutation calls (`placeOrder`, `modifyOrder`, `cancelOrder`, `gttCreateRule`, `gttModifyRule`, `gttCancelRule`) anywhere in shipped code
- Zero `.fillna(` fabrication in `src/`: enforced via AST `ast.Attribute` call inspection in `scripts/floor_guard.py` (never text regex across docstrings or comments); missing values remain `None` and fail closed
- XML entity safety: all XML parsing in `src/` MUST use `defusedxml`; direct imports of `xml.etree`, `xml.dom`, `xml.sax`, `xml.parsers`, or `lxml.etree` in `src/` are blocked via AST
- Output sanitization: all CSV exports neutralize Excel/Sheets formula injection (`=`, `+`, `-`, `@`, `\t`, `\r` after `lstrip()`), all HTML reports escape dynamic strings via `html.escape(..., quote=True)` with zero external CDNs or `innerHTML`, and all JSON exports set `allow_nan=False`
- Zero sibling mutation: `E:\Project CODEX\Prism-V2`, `Forge-Terminal`, and all sibling repositories stay strictly read-only
- Bar immutability: this file does not get weakened to make a change pass

## Enforced with numbers

*(All Module 1 gates active and proven on 2026-12-31.)*

| Dimension | Rule | Checked by | Runs at |
|---|---|---|---|
| Lint | Zero errors or warnings from project ruff rules | `uv run ruff check src tests scripts` | every edit / task end |
| Types | Zero strict type errors across package source, tests, and scripts | `uv run mypy --strict src scripts` | every edit / task end |
| Coverage (changed lines) | Changed lines >= 80% branch-covered | `uv run pytest --cov=src/catalyst_terminal --cov-branch --cov-report=term-missing` | task end / CI |
| Test runtime budget | Full offline test suite <= 30s (hard ceiling <= 90s) | `uv run pytest` | task end / CI |
| Secret, AST & floor guard | Zero floor violations, `.fillna(` calls, unsafe XML imports, live test HTTP calls, broker mutations, or leaked secrets | `python scripts/floor_guard.py` | every edit / task end |

### Rationale for Thresholds
- **Changed-line coverage >= 80%**: Forces thorough branch testing on IST-to-UTC timestamp parsing, `15:30 IST` session cutovers, XBRL date-span context matching, sector exemptions, ISIN alias joins, and CSV/HTML sanitization while permitting thin CLI formatting wrappers.
- **Test runtime <= 30s (ceiling <= 90s)**: Guarantees every test stays offline (`MockTransport` + `tmp_path` + autouse socket blocker) so verification is never skipped.
- **Strict mypy + AST floor guard**: Prevents silent `None`/zero confusion (like NSE `DebtEquityRatio: 0` or FMP `0.0000` placeholders), `QMOM-Terminal`-style `.fillna(` fabrication, XXE XML vulnerabilities, and accidental live hits to `nseindia.com`.

## Measured, not yet enforced

| Metric | Today | Direction |
|---|---|---|
| Project line/branch coverage | 90.30% (Module 6 `reporter-cli` V1 baseline, 2026-12-31) | must not fall (tolerance 0.5%) |

## Exceptions

| ID | Rule | Path | Reason | Owner | Expires |
|---|---|---|---|---|---|
| *(none)* | — | — | — | — | — |

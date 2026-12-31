# Spec: nse-client — V1

**Capability Map Ref:** [capability-map.md](capability-map.md) (`nse-client`)  
**Depends On:** — (root module)  
**Status:** Approved (`2026-12-31`; defaults locked: `6h` JSON TTL, `24h` index CSV TTL, `10 MB` XML cap, `max_pages=20` — 3 refinements folded in below)

## Objective

Provide a strictly read-only, zero-credential, offline-testable NSE India public disclosures client and `defusedxml` XBRL extractor so `Catalyst-Terminal` can ingest live corporate announcements, board meetings, financial results, corporate actions, shareholding, pledge, SAST Reg 29, PIT insider filings, and index constituent lists with exact **raw INR units**, **UTC ISO-8601 filing timestamps**, **deduplicated caching**, and **taxonomy detection** — without Akamai blocks, XXE exposure, stale-ISIN join bugs, or fabricated zero-fills.

Every endpoint, field name, unit, and trap below was probed live against `www.nseindia.com` and `nsearchives.nseindia.{in,com}` on `2026-12-31` (`COFORGE`, `FEDERALBNK`, `MARICO`, `PAYTM`).

### Verified Live Endpoints (`2026-12-31`)

| Purpose | URL | Warmup / Referer | Critical Live Contract |
|---|---|---|---|
| Cookie warmup | `/get-quotes/equity?symbol=<SYM>` or `/companies-listing/corporate-filings-financial-results` (**200**) | — | **Homepage `/` returns `403`.** Never warm up on `/`. |
| Primary quote & current ISIN | `/api/NextApi/apiClient/GetQuoteApi?functionName=getSymbolData&marketType=N&series=EQ&symbol=<SYM>` (**200**) | `/get-quotes/equity?symbol=<SYM>` | `equityResponse[0].metaData.isinCode`, `companyName`, `closePrice`, `lastUpdateTime` (e.g. `31-Dec-2026 16:00:00`). Legacy `/api/quote-equity` returns **`403`** (unused). |
| Financial status summary | `/api/NextApi/apiClient/GetQuoteApi?functionName=getFinancialStatus&symbol=<SYM>` (**200**) | `/get-quotes/equity?symbol=<SYM>` | 5 rows, standalone **INR Lakhs** (`totalIncome`, `reProLossBefTax`, `netProLossAftTax`, `eps`, `re_broadcast_timestamp`). Used as supplementary metadata only, never overwriting XBRL. |
| **Primary filings (Q4 FY25+)** | `/api/integrated-filing-results?index=equities&symbol=<SYM>&page=<P>&size=50` (**200**) | `/companies-listing/corporate-filings-financial-results` | Returns `{data, size, page, totalCount}`. **Default `size=20` truncates** (`COFORGE totalCount=24`); always request `size=50` and paginate until `len(collected) >= totalCount` (safety cap `max_pages=20`). Mixes `Integrated Filing- Financials` and `Integrated Filing- Governance`, `Original` and `Revision`, `Consolidated` and `Standalone`. **`broadcast_Date` is `null` on `Revision` rows.** |
| Legacy filings (opt-in `--include-legacy`) | `/api/corporates-financial-results?index=equities&symbol=<SYM>&period=Quarterly` (or `Annual`) (**200**) | `/companies-listing/corporate-filings-financial-results` | Stops at `31-Dec-2024` (`Quarterly`) / `31-Mar-2024` (`Annual`). **Filter out rows with null/blank `broadCastDate`** (historical rows like `31-Mar-2005` have `broadCastDate=None`). |
| XBRL XML download | Allowlisted `https://nsearchives.nseindia.in/...` or `https://nsearchives.nseindia.com/...` (**200**) | `/companies-listing/corporate-filings-financial-results` | Exact raw INR XML (`unitRef="INR"`, `decimals="-6"` Millions or `"-5"` Lakhs — XML numeric strings are already scaled in full rupees!). Reject any host outside allowlist, non-HTTPS, path traversal, or payload `> 10 MB`. |
| Corporate announcements | `/api/corporate-announcements?index=equities&symbol=<SYM>` (or `&from_date=DD-MM-YYYY&to_date=DD-MM-YYYY`) (**200**) | `/companies-listing/corporate-filings-announcements` | `seq_id`, `symbol`, `sm_isin` (can be stale pre-split ISIN!), `an_dt`, `exchdisstime`, `desc`, `attchmntText`, `attchmntFile`, `hasXbrl`. |
| Board meetings | `/api/corporate-board-meetings?index=equities&symbol=<SYM>` (**200**) | `/companies-listing/corporate-filings-board-meetings` | `bm_symbol`, `bm_date`, `bm_purpose`, `bm_desc`, `bm_timestamp`, `sysTime`, `sm_isin`, `attachment`, `ixbrl`. Primary source for pre-earnings event-risk date (e.g. `COFORGE` `22-Jan-2027`). |
| Market-wide event calendar | `/api/event-calendar` (**200**) | `/companies-listing/corporate-filings-event-calendar` | List of `{symbol, company, purpose, bm_desc, date}`. |
| Corporate actions | `/api/corporates-corporateActions?index=equities&symbol=<SYM>` (**200**) | `/companies-listing/corporate-filings-actions` | Replaced dead `/api/corporate-actions` (**404**). Returns `symbol`, `isin`, `exDate`, `recDate`, `faceVal`, `subject`, `caBroadcastDate`. |
| Shareholding master | `/api/corporate-share-holdings-master?index=equities&symbol=<SYM>` (**200**) | `/companies-listing/corporate-filings-shareholding-pattern` | `recordId`, `symbol`, `isin`, `date`, `submissionDate`, `broadcastDate`, `pr_and_prgrp`, `public_val`, `revisedData`, `xbrl`. |
| Pledge data (bulk / single) | `/api/corporate-pledgedata?index=equities` (or `&symbol=<SYM>`) (**200**) | `/companies-listing/corporate-filings-pledged-data` | Bulk returns all ~1,558 rows in 1 call (`973 KB`). Fields carry **leading whitespace** (e.g. `"     0.00"`). Must keep `totPromoterHolding`, `percPromoterHolding`, `percPromoterShares`, `percSharesPledged`, `numSharesPledged`, `totIssuedShares`, `broadcastDt`, `shp` strictly distinct. |
| SAST Reg 29 | `/api/corporate-sast-reg29?index=equities&symbol=<SYM>` (**200**) | `/companies-listing/corporate-filings-regulation-29` | `data[]`: `application_no`, `symbol`, `acquirerName`, `promoterType`, `acqSaleType`, `acquirerDate`, `noOfShareAcq`, `noOfShareSale`, `totAcqShare`, `totAftShare`, `timestamp`, `sysTime`, `regType`, `acquisitionMode`. |
| PIT insider filings | `/api/corporates-pit?index=equities&symbol=<SYM>` (**200**) | `/companies-listing/corporate-filings-insider-trading` | `data[]`: `did`, `pid`, `symbol`, `acqName`, `personCategory`, `tdpTransactionType`, `secAcq`, `secVal`, `buyQuantity`, `buyValue`, `sellquantity`, `sellValue`, `acqfromDt`, `acqtoDt`, `intimDt`, `date`, `xbrl`. **Critical trap:** on `Sell` rows, NSE writes share count/INR value into `secAcq`/`secVal` and emits `"0"` for `sellquantity`/`sellValue`. |
| Index constituent CSVs | `https://nsearchives.nseindia.com/content/indices/ind_niftymidcap150list.csv` and `ind_nifty500list.csv` (**200**) | `https://www.nseindia.com/` | Replaced dead `/api/equity-stockIndices` (**404**). Columns: `Company Name,Industry,Symbol,Series,ISIN Code`. |

## Tech Stack

- **Language:** Python `3.13+` (`from __future__ import annotations`, `mypy --strict`)
- **Runtime Dependencies:** `httpx>=0.28.1`, `defusedxml>=0.7.1` (plus stdlib `csv`, `datetime`, `hashlib`, `json`, `math`, `re`, `threading`, `time`, `urllib.parse`, `pathlib`, `dataclasses`, `enum`).
- **Timezone:** Fixed IST `timezone(timedelta(hours=5, minutes=30), name="IST")` (zero `tzdata` dependency on Windows, matching `Prism-V2`).

## Commands

*(Executable once Module 1 is implemented.)*

```powershell
# Install environment (includes defusedxml + dev tools)
uv sync --extra dev

# Quality & static floor checks
uv run ruff check src tests scripts
uv run mypy --strict src scripts
python scripts/floor_guard.py

# Offline tests with branch coverage (<= 30s, autouse socket blocker active)
uv run pytest tests/test_nse_client.py tests/test_xbrl_parser.py --cov=src/catalyst_terminal --cov-branch --cov-report=term-missing
```

## Project Structure

```text
src/catalyst_terminal/
  __init__.py                  # Package version
  nse_client/
    __init__.py                # Public boundary exports
    contracts.py               # Exceptions, enums, normalize_nse_symbol, IST->UTC parser, frozen dataclasses
    cache.py                   # SHA-256 keyed TTL disk cache + seq_id/URL dedup helpers (symlink-safe)
    session.py                 # Pooled cookie-warmed NseHttpSession (>= 0.35s pacing, backoff, host allowlist)
    parsers.py                 # Strict unit-validated JSON & index CSV parsers (handling whitespace, stale ISIN, PIT Sell bug)
    xbrl.py                    # defusedxml safe XBRL parser: taxonomy detector + date-span context resolver + raw INR fact extractor
    client.py                  # High-level NseDisclosuresClient composing session + cache + parsers + xbrl
tests/
  conftest.py                  # Autouse socket/network blocker (fails any live socket attempt) + fixture loaders
  fixtures/nse/                # Trimmed anonymized/captured 2026-12-31 NSE JSON/CSV/XML fixtures (COFORGE, FEDERALBNK)
  test_nse_client.py           # MockTransport + tmp_path suites for pagination, warmup, cache dedup, backoff, PIT Sell, pledge, IST parser
  test_xbrl_parser.py          # Ind-AS vs Banking XML, context resolution by date span, DebtEquityRatio ignore, size/host/XXE guards
```

## Public Boundary Contracts

### 1. Symbol, URL & Timestamp Normalization (`contracts.py`)
- `normalize_nse_symbol(raw: str) -> str`: strips whitespace, uppercases, strips **at most one** trailing `.NS` or `-EQ`, enforces `^[A-Z0-9&-]{1,20}$`; raises `NseValidationError` otherwise.
- `validate_nsearchives_url(url: str) -> str`: enforces `https` scheme, exact host in `{"nsearchives.nseindia.in", "nsearchives.nseindia.com"}`, no userinfo/fragment/dot-segments, rejects control chars and `.../null` placeholder URLs (note live `integrated-filing-results` returns `"https://nsearchives.nseindia.in/corporate/null"` for missing PDFs!), while allowing clean `.xml`/`.pdf`/archive links (`fetch_xbrl_bytes` strictly enforces the `10 MB` XML cap).
- `parse_nse_timestamp_to_utc(raw: str | None, *, date_only_eod: bool = False) -> datetime | None`:
  - Handles **mixed-case** NSE IST formats using an **explicit `JAN..DEC` (+ `SEPT`) lookup dictionary** rather than locale-sensitive `%b` parsing so Windows and Ubuntu CI behave identically:
    - `DD-MON-YYYY HH:MM:SS` (`23-Oct-2026 21:31:28`, `31-Dec-2026 16:30:52`)
    - `DD-MON-YYYY HH:MM` (`03-NOV-2026 16:05`, `27-Oct-2026 15:45`)
    - `YYYY-MM-DD HH:MM:SS` (`2026-12-30 11:42:40`)
    - `DD-MON-YYYY` / `YYYY-MM-DD` / `DD-MM-YYYY` (`30-SEP-2026`, `22-Jan-2027`, `2026-10-23`, `27-05-2019`): returned as UTC conversion of `00:00:00 IST` (or `23:59:59 IST` if `date_only_eod=True`).
  - Treats `""`, `"-"`, `"NA"`, `"null"`, `None` as `None` (never raises silently to fabricated `now()`). Raises `ExternalPayloadError` on unrecognized non-empty garbage strings when strict, or records parse warning on optional fields.
  - All returned datetimes are timezone-aware `timezone.utc`; `format_utc_iso(dt)` outputs `YYYY-MM-DDTHH:MM:SSZ`.
- `resolve_filing_availability_utc(broadcast_raw, revised_raw, creation_raw) -> tuple[datetime | None, AvailabilitySource]`:
  - Precedence: `broadcast_Date` (`BROADCAST`) → `revised_Date` (`REVISED`) → `creation_Date` (`CREATION`) → `(None, MISSING)`.

### 2. Core Typed Records (`contracts.py`)
- `FilingTaxonomy(StrEnum)`: `INDAS`, `BANKING`, `NBFC`, `INSURANCE`, `GOVERNANCE`, `OTHER`.
- `ConsolidationScope(StrEnum)`: `CONSOLIDATED`, `STANDALONE`, `UNKNOWN`.
- `FilingRevisionType(StrEnum)`: `ORIGINAL`, `REVISION`, `NEW`, `LEGACY`, `UNKNOWN`.
- `FilingMetadata` (frozen dataclass): `seq_id`, `symbol`, `company_name`, `filing_category` (`financials` | `governance` | `other`), `revision_type`, `consolidation_scope`, `period_end: date | None`, `audited: bool | None`, `broadcast_ts_utc`, `revised_ts_utc`, `creation_ts_utc`, `effective_available_at_utc`, `availability_source`, `xbrl_url: str | None`, `pdf_url: str | None`, `revision_remark: str | None`, `is_legacy: bool`.
- `XbrlFactRecord` (frozen dataclass): `tag: str`, `period_start: date | None`, `period_end: date | None`, `instant: date | None`, `duration_days: int | None` (computed `(period_end - period_start).days + 1`), `unit: str`, `decimals: str | None`, `numeric_value: float | None` (or `text_value: str | None`; exact raw INR, finite-checked, never `NaN`/`Inf`).
- `ParsedXbrlFiling` (frozen dataclass): `taxonomy: FilingTaxonomy`, `symbol: str | None`, `isin: str | None`, `scrip_code: str | None`, `consolidation_scope: ConsolidationScope`, `period_start: date | None`, `period_end: date | None`, `board_meeting_approval_date: date | None`, `reporting_quarter: str | None`, `level_of_rounding: str | None`, `audited: bool | None`, `facts: tuple[XbrlFactRecord, ...]`, `raw_sha256: str`.
- `AnnouncementRecord`, `BoardMeetingRecord`, `EventCalendarRecord`, `CorporateActionRecord`, `ShareholdingRecord`, `PledgeRecord`, `SastRecord`, `PitInsiderRecord` (`normalized_side: Literal["BUY", "SELL", "PLEDGE", "OTHER"]`, `normalized_qty: float | None`, `normalized_value_inr: float | None` — fixing NSE's `Sell`-in-`secAcq`/`secVal` bug at parse time!), `IndexConstituentRecord` (`symbol`, `company_name`, `industry`, `series`, `isin`, `index_name`).
- **Explicit non-goals in `nse-client`:** Zero financial ratios (`D/E`, `CFO/PAT`, `DSO`, accruals) are computed inside `nse-client`; `DebtEquityRatio` and `DebtServiceCoverageRatio` XBRL self-reported ratio tags are **excluded from curated metric lookups** (preserved only as untrusted raw facts if audited) so downstream modules always compute ratios from raw line items.

### 3. Caching, Deduplication & Polite Pacing (`cache.py`, `session.py`)
- `NseHttpSession`:
  - Pooled `httpx.Client` (accepts injected `http_client` for `MockTransport` tests), default `timeout_seconds=10.0`, `min_request_interval_seconds=0.35`, `max_retries=2` (exponential backoff `0.5s`, `1.5s` on `429`/`5xx`, one re-warmup retry on `403` cookie expiry).
  - Origin warmup uses `/get-quotes/equity?symbol=COFORGE` or `/companies-listing/corporate-filings-financial-results` (**never** `/`).
  - Validates `timeout_seconds > 0`, `min_request_interval_seconds >= 0`, finite.
- `DiskResponseCache`:
  - Root defaults to `data/cache/nse/` (gitignored). Validates every cache target by walking `(path, *path.parents)` to reject empty strings, directories, and ancestor symlinks (same guard as `Prism-V2`).
  - Keys: SHA-256 of canonical endpoint + params (`json` TTL configurable: default `6h` for dynamic announcements/events/calendar/pledge, `24h` for index CSVs) and **immutable archival key** for XBRL XML downloads (`seq_id` + normalized `xbrl_url` → never re-downloaded once SHA-256-verified file exists unless `force_refresh=True`).
  - Writes atomically via temp file + `os.replace`.
- `NseDisclosuresClient.fetch_integrated_filings(symbol, *, include_governance=False, include_legacy=False)`:
  - Requests `page=1&size=50` and paginates until `totalCount == 0`, empty page returned, `len(rows) >= totalCount`, or `max_pages=20` reached (records warning if truncated).
  - By default skips downloading XBRL XML for `type == "Integrated Filing- Governance"` (still returns metadata if needed, zero extra HTTP request); `--include-governance` opts in.
  - When `include_legacy=True`, fetches `corporates-financial-results` (`Quarterly` + `Annual`) and drops any row where `broadCastDate` is `None`/unparseable (counting dropped rows in diagnostics).

### 4. `defusedxml` XBRL Parser & Taxonomy Detector (`xbrl.py`)
- Uses `defusedxml.ElementTree.fromstring` exclusively (blocks XXE, entity expansion, DTD retrieval). Rejects payloads `> 10_485_760` bytes (`10 MB`) before parsing.
- **Taxonomy detection (deterministic precedence):**
  1. Filing URL / filename contains `GOVERNANCE` → `GOVERNANCE`; `BANKING` → `BANKING`; `NBFC` → `NBFC`; `INSURANCE` → `INSURANCE`; `INDAS` → `INDAS`.
  2. Tag fallback: presence of `InterestEarned` or `PercentageOfGrossNpa` → `BANKING`; `RevenueFromOperations` → `INDAS`; else `OTHER`.
- **Context resolution strictly by date span (never hardcoded context IDs like `OneD`/`FourD`):**
  - Resolves every `<context>` into `(start_date, end_date, instant, has_segment_dimensions)` and preserves **every** non-dimensional `(tag, period_start, period_end, instant)` fact distinctly (never conflating 3M `OneD`, 6M `FourD`, current instant `OneI`, and prior-year instant `PY_I`).
  - Extracts `NatureOfReportStandaloneConsolidated` cleanly (`Consolidated` → `CONSOLIDATED`, `Standalone` / `Non-Consolidated` → `STANDALONE`, else `UNKNOWN`).
  - Curated `INDAS` line items extracted with unit validation matched to each tag's expected unit measure (`iso4217:INR` for monetary facts, `iso4217:INR/xbrli:shares` / `INRPerShare` for EPS, `xbrli:pure` / `pure` for banking ratios — verified live across both `COFORGE` and `FEDERALBNK`): `RevenueFromOperations`, `OtherIncome`, `Income`, `ProfitBeforeTax`, `ProfitLossForPeriod`, `FinanceCosts`, `DepreciationDepletionAndAmortisationExpense`, `CashFlowsFromUsedInOperatingActivities`, `AdjustmentsForDecreaseIncreaseInTradeReceivablesCurrent`, `AdjustmentsForDecreaseIncreaseInTradePayablesCurrent`, `TradeReceivablesCurrent`, `TradeReceivablesNoncurrent`, `TradePayablesCurrent`, `OtherCurrentFinancialLiabilities`, `BorrowingsCurrent`, `BorrowingsNoncurrent`, `Assets`, `CurrentAssets`, `NoncurrentAssets`, `CurrentLiabilities`, `Equity`, `EquityAttributableToOwnersOfParent`, `CashAndCashEquivalents`, `BasicEarningsLossPerShareFromContinuingAndDiscontinuedOperations`, `DilutedEarningsLossPerShareFromContinuingAndDiscontinuedOperations`.
  - Curated `BANKING` raw items extracted cleanly: `InterestEarned`, `InterestExpended`, `OperatingProfitBeforeProvisionAndContingencies`, `ProfitLossFromOrdinaryActivitiesBeforeTax`, `ProfitLossForThePeriod`, `ProfitLossAfterTaxesMinorityInterestAndShareOfProfitLossOfAssociates`, `Borrowings`, `CashFlowsFromUsedInOperatingActivities`, `BasicEarningsPerShareAfterExtraordinaryItems`, `DilutedEarningsPerShareAfterExtraordinaryItems`, `PercentageOfGrossNpa`, `PercentageOfNpa`, `ReturnOnAssets`.
- **Note on units:** `<unit>` elements are inspected directly for their `<measure>` composition (`iso4217:INR`, `iso4217:INR/xbrli:shares`, `xbrli:pure`) so EPS (`INRPerShare`) and banking ratios (`pure`) are never dropped by a monetary-only `unitRef == "INR"` filter. Monetary values are already full INR rupees in NSE XBRL; `LevelOfRounding` is recorded purely as presentation metadata — never multiplied twice!

## Code Style

```python
from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone

from defusedxml import ElementTree as DefusedET

IST = timezone(timedelta(hours=5, minutes=30), name="IST")


def parse_nse_timestamp_to_utc(raw: str | None) -> datetime | None:
    """Parse mixed-case NSE IST timestamp strings into timezone-aware UTC (locale-independent)."""
    if raw is None:
        return None
    cleaned = raw.strip()
    if not cleaned or cleaned in {"-", "NA", "null"}:
        return None
    # Explicit JAN..DEC (+ SEPT) lookup avoids OS/locale-sensitive %b parsing.
    ...
```

*(Full `mypy --strict`, frozen `slots=True` dataclasses, docstrings on all public symbols, zero suppressions, zero `.fillna(`, zero `xml.etree` imports in `src/`.)*

## Testing Strategy

- **Framework:** `pytest` + `pytest-cov` (`--cov-branch`), 100% offline, `<= 30s` total.
- **Autouse Socket Blocker (`tests/conftest.py`):** Monkeypatches `socket.socket.connect` and `socket.create_connection` to raise `RuntimeError("Live network blocked in offline pytest")` so accidental unmocked calls fail loudly. Literal `"nseindia"` URLs inside `httpx.MockTransport` fixtures are explicitly allowed.
- **Fixtures (`tests/fixtures/nse/`):** Trimmed, realistic JSON/CSV/XML captures from our `2026-12-31` live probe covering `COFORGE` (`INDAS`, Q2 FY27 `Original` + `Revision` with `broadcast_Date: null`, stale pre-split ISIN `INE591G01017` vs `INE591G01025`, `DebtEquityRatio: 0`, `0%` promoter pledge with `percSharesPledged: "3.54"`, PIT `Sell` in `secAcq`/`secVal`), `FEDERALBNK` (`BANKING` XBRL), pagination (`totalCount=24`, `size=20` vs `size=50`), `.../null` PDF link, mixed-case IST timestamps, malformed/oversized/XXE XML payload, non-allowlisted redirect/host, `403` re-warmup recovery, `429` backoff, and `tmp_path` cache dedup & symlink rejection.
- **Coverage Target:** `>= 80%` branch+line coverage on changed lines (aim `>= 88%` matching `Prism-V2`).

## Boundaries

- **Always:** Validate symbols and `nsearchives` URLs before fetching; warm up on `/get-quotes/equity` or `/companies-listing/...` (never `/`); parse XML solely via `defusedxml`; preserve `Original` and `Revision` rows separately; normalize mixed-case IST to UTC; skip Governance XBRL unless `--include-governance`; keep cache `tmp_path`-injected in tests.
- **Ask first:** Adding runtime dependencies beyond `httpx` and `defusedxml`, changing `nsearchives` host allowlist, or adding background schedulers/daemons.
- **Never:** Use legacy `/api/quote-equity`, `/api/corporate-actions`, or `/api/equity-stockIndices`; trust self-reported XBRL `DebtEquityRatio: 0`; import `xml.etree` / `lxml` or call `.fillna(` in `src/`; hit live `nseindia.com` in `pytest`; fabricate missing timestamps or values; add any broker order API.

## Success Criteria

1. `NseDisclosuresClient` fetches and parses all verified endpoints via `MockTransport`, handles pagination (`size=50` + multi-page), skips Governance XBRL by default (`--include-governance` opt-in), filters null `broadCastDate` on `--include-legacy`, and caches `seq_id`/XML downloads without re-fetching.
2. Mixed-case IST strings (`23-Oct-2026 21:31:28`, `03-NOV-2026 16:05:30`, `30-SEP-2026`) convert deterministically to UTC ISO-8601; `Revision` rows resolve `effective_available_at` via `broadcast_Date` → `revised_Date` → `creation_Date`.
3. `defusedxml` XBRL parser extracts exact raw INR facts for both `COFORGE` (`INDAS`) and `FEDERALBNK` (`BANKING`), resolves contexts strictly by `startDate`/`endDate`/`instant`, rejects `> 10 MB` / XXE / non-allowlisted URLs, and never relies on `DebtEquityRatio`.
4. `pledge_data` preserves `totPromoterHolding` / `percPromoterShares` / `percSharesPledged` distinctly with whitespace trimmed; `pit_insider` normalizes `Sell` rows from `secAcq`/`secVal`; stale pre-split ISINs never crash symbol-keyed joins.
5. `uv run ruff check src tests scripts`, `uv run mypy --strict src scripts`, `python scripts/floor_guard.py`, and `uv run pytest --cov=src/catalyst_terminal --cov-branch` (`>= 80%`, `<= 30s`, autouse socket blocker active) all pass cleanly.

## Out of Scope (Deferred)

- SQLite persistence and `query_as_of` API (`pit-store` — Module 2).
- Financial ratio calculations, sector exemptions, event-risk scoring, and `15:30 IST` bar alignment (`forensics-engine` — Module 3).
- `Bigdata.com` MCP integration (interactive workflow only; `docs/bigdata-workflow.md`).
- NSE PDF/iXBRL text extraction (`attchmntFile` PDFs / `ixbrl` HTML — V2 delta if disclosures lack XBRL).
- Historical delisted ticker/price archive ingestion (V2 delta or user-supplied input to `ablation-audit`).

## Open Questions

*(None blocking unless you want to adjust `nsearchives` cache TTLs (`6h` JSON / immutable XBRL), the `10 MB` XML cap, or `max_pages=20` pagination cap.)*

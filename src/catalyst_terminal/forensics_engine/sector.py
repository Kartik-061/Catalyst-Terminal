"""Dual XBRL-taxonomy + securities.industry sector exemption classifier."""

from __future__ import annotations

from catalyst_terminal.forensics_engine.contracts import (
    DEFAULT_THRESHOLDS,
    ForensicsThresholds,
    SectorRegime,
)
from catalyst_terminal.nse_client.contracts import (
    FilingTaxonomy,
    NseValidationError,
    normalize_nse_symbol,
)
from catalyst_terminal.pit_store.queries import SecurityRecord, StoredFiling

_FINANCIAL_INDUSTRY_TOKENS: tuple[str, ...] = (
    "financial services",
    "nbfc",
    "non-banking",
    "non banking",
    "capital market",
    "stockbrok",
    "asset management",
    "exchange",
    "depository",
    "housing finance",
    "fintech",
    "payment",
)


def _norm_exempt_set(raw: frozenset[str]) -> set[str]:
    out: set[str] = set()
    for item in raw:
        try:
            out.add(normalize_nse_symbol(item))
        except NseValidationError:
            out.add(item.strip().upper())
    return out


def classify_sector_regime(
    security: SecurityRecord | None,
    primary_filing: StoredFiling | None,
    thresholds: ForensicsThresholds = DEFAULT_THRESHOLDS,
) -> SectorRegime:
    """Classify entity using explicit override, XBRL taxonomy, and NSE industry metadata."""
    symbol = (
        security.symbol
        if security is not None
        else (primary_filing.symbol if primary_filing is not None else "")
    )
    if symbol and symbol.upper() in _norm_exempt_set(thresholds.extra_financial_exempt_symbols):
        return SectorRegime.SECTOR_EXEMPT_FINANCIALS

    if primary_filing is not None:
        if primary_filing.taxonomy == FilingTaxonomy.BANKING:
            return SectorRegime.SECTOR_EXEMPT_BANKING
        if primary_filing.taxonomy == FilingTaxonomy.INSURANCE:
            return SectorRegime.SECTOR_EXEMPT_INSURANCE
        if primary_filing.taxonomy == FilingTaxonomy.NBFC:
            return SectorRegime.SECTOR_EXEMPT_FINANCIALS

    industry = (security.industry or "").strip().lower() if security is not None else ""
    if industry:
        if any(tok in industry for tok in ("nbfc", "non-banking", "non banking")):
            return SectorRegime.SECTOR_EXEMPT_FINANCIALS
        if "bank" in industry:
            return SectorRegime.SECTOR_EXEMPT_BANKING
        if "insurance" in industry:
            return SectorRegime.SECTOR_EXEMPT_INSURANCE
        if any(tok in industry for tok in _FINANCIAL_INDUSTRY_TOKENS):
            return SectorRegime.SECTOR_EXEMPT_FINANCIALS

    return SectorRegime.INDAS_CORPORATE

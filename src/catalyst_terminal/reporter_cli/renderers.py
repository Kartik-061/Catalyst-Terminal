"""Terminal, formula-safe CSV, strict JSON, and self-contained XSS-safe HTML renderers."""

from __future__ import annotations

import csv
import io
import math
from collections.abc import Sequence

from catalyst_terminal.ablation_audit.contracts import (
    AblationAuditReport,
    BenchmarkSeriesType,
    VerdictTag,
)
from catalyst_terminal.forensics_engine.contracts import ForensicFlagSeverity, SectorRegime
from catalyst_terminal.reporter_cli.io_safety import (
    csv_safe_cell,
    escape_html,
    sanitize_terminal_text,
    strict_json_dumps,
)
from catalyst_terminal.watchlist_overlay.contracts import (
    CohortSyncSummary,
    OverlayReport,
    SyncStatus,
)

_OVERLAY_CSV_COLUMNS: tuple[str, ...] = (
    "as_of_utc",
    "cohort_name",
    "symbol",
    "company_name",
    "isin",
    "sector_regime",
    "scope_used",
    "primary_period_end",
    "cfo_to_pat",
    "cash_flow_accrual_ratio",
    "dso_days",
    "debt_to_equity",
    "interest_coverage",
    "gross_npa_ratio",
    "risk_count",
    "watch_count",
    "info_count",
    "nearest_board_meeting",
    "sync_status",
    "risk_codes",
    "watch_codes",
)

_ABLATION_CSV_COLUMNS: tuple[str, ...] = (
    "verdict_tag",
    "benchmark_series_type",
    "hypothesis_id",
    "verdict",
    "slippage_multiplier",
    "slippage_bps_one_way",
    "pre_tax_total_return",
    "pre_tax_twr_cagr",
    "pre_tax_max_drawdown",
    "pre_tax_sharpe",
    "after_tax_total_return",
    "after_tax_twr_cagr",
    "after_tax_max_drawdown",
    "after_tax_sharpe",
    "after_tax_sortino",
    "after_tax_calmar",
    "after_tax_total_charges_inr",
    "after_tax_total_tax_inr",
    "raw_p_value",
    "p_adj_bonferroni",
    "n_days",
    "excluded_symbol_months",
    "blocked_missing_open_trades",
    "deferred_entries",
)

_OVERLAY_FILTER_JS = """
(function() {
  var qIn = document.getElementById("filter-search");
  var sevSel = document.getElementById("filter-severity");
  var secSel = document.getElementById("filter-sector");
  var countEl = document.getElementById("visible-count");
  var rows = Array.prototype.slice.call(document.querySelectorAll("tr.cohort-row"));
  function applyFilters() {
    var q = qIn ? qIn.value.trim().toUpperCase() : "";
    var sev = sevSel ? sevSel.value : "ALL";
    var sec = secSel ? secSel.value : "ALL";
    var shown = 0;
    rows.forEach(function(row) {
      var okQ = (!q) || ((row.dataset.symbol || "").indexOf(q) !== -1);
      var okSev = (sev === "ALL") || (row.dataset.bucket === sev);
      var okSec = (sec === "ALL") || (row.dataset.sector === sec);
      var show = okQ && okSev && okSec;
      row.classList.toggle("hidden-row", !show);
      if (show) { shown += 1; }
    });
    if (countEl) { countEl.textContent = String(shown); }
  }
  if (qIn) { qIn.addEventListener("input", applyFilters); }
  if (sevSel) { sevSel.addEventListener("change", applyFilters); }
  if (secSel) { secSel.addEventListener("change", applyFilters); }
})();
"""


def _fmt_num(val: float | None, fmt: str = ".4f") -> str:
    return format(val, fmt) if val is not None else ""


def _fmt_pct(val: float | None) -> str:
    return f"{val * 100.0:.2f}%" if val is not None else "N/A"


def _row_bucket(risk_count: int, watch_count: int) -> str:
    if risk_count > 0:
        return "RISK"
    if watch_count > 0:
        return "WATCH"
    return "CLEAN_INFO"


def _write_csv_string(headers: Sequence[str], rows: Sequence[Sequence[object]]) -> str:
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([csv_safe_cell(h) for h in headers])
    for row in rows:
        writer.writerow([csv_safe_cell(cell) for cell in row])
    return buf.getvalue()


def format_sync_terminal(summary: CohortSyncSummary) -> str:
    """Render sanitized terminal summary highlighting SYNC_ERROR and PARTIAL_ERROR."""
    ok_cnt = sum(1 for r in summary.results if r.status == SyncStatus.OK)
    partial_cnt = sum(1 for r in summary.results if r.status == SyncStatus.PARTIAL_ERROR)
    err_cnt = sum(1 for r in summary.results if r.status == SyncStatus.SYNC_ERROR)
    ts_iso = sanitize_terminal_text(summary.synced_at_utc.isoformat())
    lines = [
        "=" * 96,
        f"  CATALYST-TERMINAL SYNC SUMMARY | {ts_iso}",
        f"  Securities: {summary.securities_upserted} | Pledges: {summary.pledges_upserted} "
        f"(unmatched={summary.pledges_unmatched}) | OK={ok_cnt} | "
        f"PARTIAL_ERROR={partial_cnt} | SYNC_ERROR={err_cnt}",
    ]
    if err_cnt > 0:
        lines.append(f"  [BANNER] SYNC_ERROR: {err_cnt} symbol(s) failed core filing ingestion")
    if partial_cnt > 0:
        lines.append(
            f"  [BANNER] PARTIAL_ERROR: {partial_cnt} symbol(s) had optional-feed warnings"
        )
    for warn in summary.batch_warnings:
        lines.append(f"  [BATCH WARN] {sanitize_terminal_text(warn)}")
    lines.append("-" * 96)
    lines.append(f"  {'Symbol':<12} | {'Status':<14} | {'Filings':>7} | {'XBRL':>4} | Detail")
    lines.append("-" * 96)
    for r in summary.results:
        detail = r.error if r.error else "; ".join(r.warnings)
        lines.append(
            f"  {sanitize_terminal_text(r.symbol):<12} | {r.status.value:<14} | "
            f"{r.filings_count:>7} | {r.xbrl_parsed_count:>4} | {sanitize_terminal_text(detail)}"
        )
    lines.append("=" * 96)
    return "\n".join(lines)


def format_sync_json(summary: CohortSyncSummary) -> str:
    """Serialize CohortSyncSummary strictly with allow_nan=False."""
    payload = {
        "synced_at_utc": summary.synced_at_utc.isoformat(),
        "index_key": summary.index_key,
        "securities_upserted": summary.securities_upserted,
        "pledges_upserted": summary.pledges_upserted,
        "pledges_unmatched": summary.pledges_unmatched,
        "batch_warnings": list(summary.batch_warnings),
        "results": [
            {
                "symbol": r.symbol,
                "status": r.status.value,
                "filings_count": r.filings_count,
                "xbrl_parsed_count": r.xbrl_parsed_count,
                "warnings": list(r.warnings),
                "error": r.error,
            }
            for r in summary.results
        ],
    }
    return strict_json_dumps(payload)


def format_overlay_terminal(report: OverlayReport) -> str:
    """Render sanitized ranked overlay table with sync failure banners when attached."""
    lines = [
        "=" * 124,
        f"  CATALYST-TERMINAL OVERLAY | Cohort: {sanitize_terminal_text(report.cohort_name)} | "
        f"As Of: {report.as_of_utc.isoformat()}",
    ]
    if report.sync_summary is not None:
        p_cnt = sum(1 for r in report.sync_summary.results if r.status == SyncStatus.PARTIAL_ERROR)
        e_cnt = sum(1 for r in report.sync_summary.results if r.status == SyncStatus.SYNC_ERROR)
        if e_cnt > 0:
            lines.append(f"  [BANNER] SYNC_ERROR={e_cnt} present in attached sync summary")
        if p_cnt > 0:
            lines.append(f"  [BANNER] PARTIAL_ERROR={p_cnt} present in attached sync summary")
    lines.append("-" * 124)
    lines.append(
        f"  {'Symbol':<11} | {'ISIN':<12} | {'Sector':<24} | {'Scope':<19} | "
        f"{'R':>2} {'W':>2} {'I':>2} | {'Next BM':<10} | {'Sync':<13} | Flags"
    )
    lines.append("-" * 124)
    for row in report.rows:
        bm_s = row.nearest_board_meeting.isoformat() if row.nearest_board_meeting else "—"
        sync_s = row.sync_status.value if row.sync_status is not None else "—"
        flag_s = ", ".join(
            f"{f.severity.value}:{f.code}" for f in row.report.flags if f.severity != "INFO"
        )
        lines.append(
            f"  {sanitize_terminal_text(row.report.symbol):<11} | "
            f"{sanitize_terminal_text(row.current_isin or '—'):<12} | "
            f"{sanitize_terminal_text(row.report.sector_regime.value):<24} | "
            f"{sanitize_terminal_text(row.report.consolidation_scope_used):<19} | "
            f"{row.risk_count:>2} {row.watch_count:>2} {row.info_count:>2} | "
            f"{bm_s:<10} | {sync_s:<13} | {sanitize_terminal_text(flag_s)}"
        )
    lines.append("=" * 124)
    return "\n".join(lines)


def format_overlay_csv(report: OverlayReport) -> str:
    """Export ranked overlay rows to formula-injection-safe CSV."""
    csv_rows: list[list[object]] = []
    for row in report.rows:
        rep = row.report
        risk_codes = "; ".join(
            f.code for f in rep.flags if f.severity == ForensicFlagSeverity.RISK
        )
        watch_codes = "; ".join(
            f.code for f in rep.flags if f.severity == ForensicFlagSeverity.WATCH
        )
        csv_rows.append(
            [
                report.as_of_utc.isoformat(),
                report.cohort_name,
                rep.symbol,
                row.company_name,
                row.current_isin or "",
                rep.sector_regime.value,
                rep.consolidation_scope_used,
                rep.primary_period_end.isoformat() if rep.primary_period_end else "",
                _fmt_num(rep.cfo_to_pat.value),
                _fmt_num(rep.cash_flow_accrual_ratio.value),
                _fmt_num(rep.dso_days.value, ".2f"),
                _fmt_num(rep.debt_to_equity.value),
                _fmt_num(rep.interest_coverage.value, ".2f"),
                _fmt_num(rep.gross_npa_ratio.value),
                row.risk_count,
                row.watch_count,
                row.info_count,
                row.nearest_board_meeting.isoformat() if row.nearest_board_meeting else "",
                row.sync_status.value if row.sync_status is not None else "",
                risk_codes,
                watch_codes,
            ]
        )
    return _write_csv_string(_OVERLAY_CSV_COLUMNS, csv_rows)


def format_overlay_json(report: OverlayReport) -> str:
    """Serialize OverlayReport strictly with allow_nan=False preserving MetricAvailability."""
    payload = {
        "cohort_name": report.cohort_name,
        "as_of_utc": report.as_of_utc.isoformat(),
        "total_scanned": len(report.rows),
        "rows": [
            {
                "symbol": row.report.symbol,
                "company_name": row.company_name,
                "current_isin": row.current_isin,
                "sector_regime": row.report.sector_regime.value,
                "consolidation_scope_used": row.report.consolidation_scope_used,
                "primary_period_end": (
                    row.report.primary_period_end.isoformat()
                    if row.report.primary_period_end
                    else None
                ),
                "risk_count": row.risk_count,
                "watch_count": row.watch_count,
                "info_count": row.info_count,
                "nearest_board_meeting": (
                    row.nearest_board_meeting.isoformat() if row.nearest_board_meeting else None
                ),
                "sync_status": row.sync_status.value if row.sync_status else None,
                "metrics": {
                    m.name: {
                        "value": m.value,
                        "availability": m.availability.value,
                        "duration_days": m.duration_days,
                    }
                    for m in (
                        row.report.cfo_to_pat,
                        row.report.cash_flow_accrual_ratio,
                        row.report.dso_days,
                        row.report.debt_to_equity,
                        row.report.interest_coverage,
                        row.report.gross_npa_ratio,
                        row.report.return_on_assets,
                        row.report.consol_standalone_cfo_gap_inr,
                    )
                },
                "flags": [
                    {
                        "code": f.code,
                        "severity": f.severity.value,
                        "detail": f.detail,
                        "period_end": f.period_end.isoformat() if f.period_end else None,
                    }
                    for f in row.report.flags
                ],
            }
            for row in report.rows
        ],
    }
    return strict_json_dumps(payload)


def render_overlay_html(report: OverlayReport) -> str:
    """Render self-contained XSS-safe HTML dashboard (zero external CDN, zero innerHTML)."""
    total = len(report.rows)
    risk_names = sum(1 for r in report.rows if r.risk_count > 0)
    watch_only = sum(1 for r in report.rows if r.risk_count == 0 and r.watch_count > 0)
    exempt = sum(1 for r in report.rows if r.report.sector_regime != SectorRegime.INDAS_CORPORATE)

    banner_parts: list[str] = []
    sync_err_cnt = 0
    part_err_cnt = 0
    if report.sync_summary is not None:
        sync_errs = [
            r for r in report.sync_summary.results if r.status == SyncStatus.SYNC_ERROR
        ]
        part_errs = [
            r for r in report.sync_summary.results if r.status == SyncStatus.PARTIAL_ERROR
        ]
        sync_err_cnt = len(sync_errs)
        part_err_cnt = len(part_errs)
        if sync_errs:
            syms = ", ".join(escape_html(r.symbol) for r in sync_errs)
            banner_parts.append(
                f'<div class="banner banner-err"><strong>SYNC_ERROR ({len(sync_errs)}):</strong> '
                f"{syms}</div>"
            )
        if part_errs:
            syms = ", ".join(escape_html(r.symbol) for r in part_errs)
            banner_parts.append(
                f'<div class="banner banner-warn">'
                f"<strong>PARTIAL_ERROR ({len(part_errs)}):</strong> {syms}</div>"
            )

    rows_html: list[str] = []
    for row in report.rows:
        bucket = _row_bucket(row.risk_count, row.watch_count)
        bm_txt = row.nearest_board_meeting.isoformat() if row.nearest_board_meeting else "—"
        sync_txt = row.sync_status.value if row.sync_status is not None else "—"
        flags_txt = "; ".join(
            f"[{f.severity.value}] {f.code}: {f.detail}" for f in row.report.flags
        )
        rows_html.append(
            f'<tr class="cohort-row" data-symbol="{escape_html(row.report.symbol)}" '
            f'data-bucket="{escape_html(bucket)}" '
            f'data-sector="{escape_html(row.report.sector_regime.value)}">'
            f"<td><strong>{escape_html(row.report.symbol)}</strong>"
            f'<div class="sub">{escape_html(row.company_name)}</div></td>'
            f"<td>{escape_html(row.current_isin or '—')}</td>"
            f"<td>{escape_html(row.report.sector_regime.value)}</td>"
            f"<td>{escape_html(row.report.consolidation_scope_used)}</td>"
            f'<td class="num">{row.risk_count}</td>'
            f'<td class="num">{row.watch_count}</td>'
            f'<td class="num">{row.info_count}</td>'
            f"<td>{escape_html(bm_txt)}</td>"
            f"<td>{escape_html(sync_txt)}</td>"
            f'<td class="reasons">{escape_html(flags_txt or "—")}</td>'
            "</tr>"
        )

    sec_opts = "".join(
        f'<option value="{escape_html(s.value)}">{escape_html(s.value)}</option>'
        for s in SectorRegime
    )
    return "\n".join(
        [
            "<!DOCTYPE html>",
            '<html lang="en">',
            "<head>",
            '<meta charset="utf-8">',
            '<meta name="viewport" content="width=device-width, initial-scale=1">',
            f"<title>Catalyst-Terminal Overlay — {escape_html(report.cohort_name)}</title>",
            "<style>",
            "body{font-family:system-ui,-apple-system,sans-serif;background:#0f172a;color:#e2e8f0;"
            "margin:0;padding:24px;line-height:1.4;}",
            ".wrap{max-width:1380px;margin:0 auto;}",
            ".meta{color:#94a3b8;font-size:0.9rem;margin-bottom:16px;}",
            ".banner{padding:10px 14px;border-radius:8px;margin-bottom:12px;font-size:0.9rem;}",
            ".banner-err{background:#7f1d1d;color:#fecaca;border:1px solid #ef4444;}",
            ".banner-warn{background:#451a03;color:#fde68a;border:1px solid #d97706;}",
            ".cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(160px,1fr));"
            "gap:12px;margin-bottom:16px;}",
            ".card{background:#1e293b;border:1px solid #334155;border-radius:10px;padding:12px;}",
            ".card .lbl{font-size:0.75rem;color:#94a3b8;text-transform:uppercase;}",
            ".card .val{font-size:1.4rem;font-weight:700;margin-top:4px;}",
            ".controls{display:flex;flex-wrap:wrap;gap:10px;align-items:center;margin-bottom:12px;}",
            "select,input{background:#1e293b;color:#f8fafc;border:1px solid #475569;"
            "border-radius:6px;padding:6px 10px;}",
            "table{width:100%;border-collapse:collapse;background:#1e293b;font-size:0.86rem;}",
            "th{background:#0b1220;color:#cbd5e1;text-align:left;padding:10px;}",
            "td{padding:10px;border-top:1px solid #334155;vertical-align:top;}",
            ".num{text-align:right;font-variant-numeric:tabular-nums;}",
            ".sub{color:#94a3b8;font-size:0.76rem;}",
            ".reasons{font-size:0.78rem;color:#cbd5e1;max-width:340px;}",
            ".hidden-row{display:none;}",
            "</style>",
            "</head>",
            "<body>",
            '<div class="wrap">',
            f"<h1>Catalyst-Terminal Overlay — {escape_html(report.cohort_name)}</h1>",
            f'<div class="meta">As Of (UTC): {escape_html(report.as_of_utc.isoformat())} | '
            "Read-only PIT forensics | Zero automated broker execution</div>",
            *banner_parts,
            '<div class="cards">',
            f'<div class="card"><div class="lbl">Scanned</div><div class="val">{total}</div></div>',
            f'<div class="card"><div class="lbl">RISK Flagged</div>'
            f'<div class="val">{risk_names}</div></div>',
            f'<div class="card"><div class="lbl">WATCH Only</div>'
            f'<div class="val">{watch_only}</div></div>',
            f'<div class="card"><div class="lbl">Sector Exempt</div>'
            f'<div class="val">{exempt}</div></div>',
            *(
                (
                    f'<div class="card"><div class="lbl">SYNC_ERROR</div>'
                    f'<div class="val">{sync_err_cnt}</div></div>',
                    f'<div class="card"><div class="lbl">PARTIAL_ERROR</div>'
                    f'<div class="val">{part_err_cnt}</div></div>',
                )
                if report.sync_summary is not None
                else ()
            ),
            "</div>",
            '<div class="controls">',
            '<label>Search <input id="filter-search" type="search" placeholder="Symbol"></label>',
            '<label>Bucket <select id="filter-severity"><option value="ALL">ALL</option>'
            '<option value="RISK">RISK</option><option value="WATCH">WATCH</option>'
            '<option value="CLEAN_INFO">CLEAN_INFO</option></select></label>',
            f'<label>Sector <select id="filter-sector"><option value="ALL">ALL</option>'
            f"{sec_opts}</select></label>",
            f'<span>Showing <strong id="visible-count">{total}</strong> of {total}</span>',
            "</div>",
            "<table><thead><tr>"
            "<th>Symbol</th><th>ISIN</th><th>Sector</th><th>Scope</th>"
            '<th class="num">R</th><th class="num">W</th><th class="num">I</th>'
            "<th>Next BM</th><th>Sync</th><th>Flags</th>"
            "</tr></thead><tbody>",
            *rows_html,
            "</tbody></table>",
            "</div>",
            f"<script>{_OVERLAY_FILTER_JS}</script>",
            "</body>",
            "</html>",
        ]
    )


def format_ablation_terminal(report: AblationAuditReport) -> str:
    """Render sanitized pre-registered ablation summary with prominent honesty banners."""
    markers = " ".join(report.exploratory_markers) if report.exploratory_markers else "(none)"
    lines = [
        "=" * 124,
        f"  CATALYST-TERMINAL PRE-REGISTERED ABLATION | {report.verdict_tag.value}",
    ]
    if report.verdict_tag == VerdictTag.UNVERIFIED_EXPLORATORY:
        lines.append(f"  [BANNER] UNVERIFIED_EXPLORATORY: {sanitize_terminal_text(markers)}")
    if report.benchmark_series_type == BenchmarkSeriesType.PRICE_RETURN_ONLY:
        lines.append(
            f"  [BANNER] Benchmark {sanitize_terminal_text(report.benchmark_name)} is "
            "PRICE_RETURN_ONLY (not TRI)"
        )
    lines.extend(
        [
            f"  Window: {report.start_date.isoformat()} .. {report.end_date.isoformat()} "
            f"({report.span_calendar_days}d) | Cash Yield: 0.0% | "
            f"Benchmark: {sanitize_terminal_text(report.benchmark_name)} "
            f"({report.benchmark_series_type.value})",
            f"  Thresholds SHA-256: {report.thresholds_sha256[:16]}... | "
            f"Quarantined Symbols: {len(report.data_integrity.quarantined)}",
            "-" * 124,
            f"  {'Hypothesis':<23} | {'Mult':>4} | {'Verdict':<29} | {'Pre':>7} | {'Aft':>7} | "
            f"{'MaxDD':>7} | {'Sharpe':>6} | {'p_adj(1x)':>9} | {'n_days':>6}",
            "-" * 124,
        ]
    )
    for h in report.hypotheses:
        p_adj = (
            f"{h.bootstrap_vs_baseline_1x.p_adj_bonferroni:.4f}"
            if h.bootstrap_vs_baseline_1x is not None
            else "—"
        )
        n_days = str(h.bootstrap_vs_baseline_1x.n_days) if h.bootstrap_vs_baseline_1x else "—"
        for sr in h.stress_results:
            sharpe_s = f"{sr.after_tax.sharpe:.2f}" if sr.after_tax.sharpe is not None else "N/A"
            p_cell = p_adj if math.isclose(sr.slippage_multiplier, 1.0) else f"{p_adj}(1x)"
            lines.append(
                f"  {h.hypothesis_id.value:<23} | {sr.slippage_multiplier:.0f}x  | "
                f"{h.verdict.value:<29} | {_fmt_pct(sr.pre_tax.total_return):>7} | "
                f"{_fmt_pct(sr.after_tax.total_return):>7} | "
                f"{_fmt_pct(sr.after_tax.max_drawdown):>7} | {sharpe_s:>6} | "
                f"{p_cell:>9} | {n_days:>6}"
            )
    lines.append("-" * 124)
    lines.append(f"  EVENT STUDY SUMMARY ({len(report.event_study.observations)} releases)")
    lines.append(
        f"  {'Severity':<12} | {'Horizon':<12} | {'N':>5} | {'Mean AR':>8} | "
        f"{'Med AR':>8} | {'Hit<0':>7}"
    )
    for ev in report.event_study.summaries:
        lines.append(
            f"  {ev.severity_bucket:<12} | {ev.horizon:<12} | {ev.n_events:>5} | "
            f"{_fmt_pct(ev.mean):>8} | {_fmt_pct(ev.median):>8} | "
            f"{_fmt_pct(ev.hit_rate_negative):>7}"
        )
    lines.append("=" * 124)
    return "\n".join(lines)


def format_ablation_csv(report: AblationAuditReport) -> str:
    """Export H0..H5 stress results cleanly to formula-injection-safe CSV."""
    rows: list[list[object]] = []
    for h in report.hypotheses:
        boot = h.bootstrap_vs_baseline_1x
        for sr in h.stress_results:
            rows.append(
                [
                    report.verdict_tag.value,
                    report.benchmark_series_type.value,
                    h.hypothesis_id.value,
                    h.verdict.value,
                    f"{sr.slippage_multiplier:.1f}",
                    f"{sr.slippage_bps_one_way:.2f}",
                    _fmt_num(sr.pre_tax.total_return, ".6f"),
                    _fmt_num(sr.pre_tax.twr_cagr, ".6f"),
                    _fmt_num(sr.pre_tax.max_drawdown, ".6f"),
                    _fmt_num(sr.pre_tax.sharpe, ".4f"),
                    _fmt_num(sr.after_tax.total_return, ".6f"),
                    _fmt_num(sr.after_tax.twr_cagr, ".6f"),
                    _fmt_num(sr.after_tax.max_drawdown, ".6f"),
                    _fmt_num(sr.after_tax.sharpe, ".4f"),
                    _fmt_num(sr.after_tax.sortino, ".4f"),
                    _fmt_num(sr.after_tax.calmar, ".4f"),
                    _fmt_num(sr.after_tax.total_charges_inr, ".2f"),
                    _fmt_num(sr.after_tax.total_tax_inr, ".2f"),
                    _fmt_num(boot.raw_p_value, ".6f") if boot is not None else "",
                    _fmt_num(boot.p_adj_bonferroni, ".6f") if boot is not None else "",
                    boot.n_days if boot is not None else "",
                    h.excluded_symbol_months,
                    sr.blocked_missing_open_trades,
                    sr.deferred_entries,
                ]
            )
    return _write_csv_string(_ABLATION_CSV_COLUMNS, rows)


def render_ablation_html(report: AblationAuditReport) -> str:
    """Render self-contained XSS-safe ablation report HTML with prominent honesty banners."""
    banners: list[str] = []
    if report.verdict_tag == VerdictTag.UNVERIFIED_EXPLORATORY:
        markers = " ".join(escape_html(m) for m in report.exploratory_markers)
        banners.append(
            '<div class="banner banner-err">'
            f"<strong>UNVERIFIED_EXPLORATORY</strong> {markers} — "
            "Do NOT interpret short-window or survivorship-biased runs as proven alpha.</div>"
        )
    if report.benchmark_series_type == BenchmarkSeriesType.PRICE_RETURN_ONLY:
        banners.append(
            '<div class="banner banner-warn"><strong>Benchmark Basis:</strong> '
            f"{escape_html(report.benchmark_name)} is <strong>PRICE_RETURN_ONLY</strong> "
            "(dividends excluded).</div>"
        )

    hyp_rows: list[str] = []
    for h in report.hypotheses:
        boot = h.bootstrap_vs_baseline_1x
        p_adj_s = f"{boot.p_adj_bonferroni:.4f}" if boot is not None else "—"
        for sr in h.stress_results:
            p_cell = (
                p_adj_s
                if (boot is None or math.isclose(sr.slippage_multiplier, 1.0))
                else f"{p_adj_s} (1x)"
            )
            hyp_rows.append(
                "<tr>"
                f"<td><strong>{escape_html(h.hypothesis_id.value)}</strong></td>"
                f"<td>{escape_html(h.verdict.value)}</td>"
                f'<td class="num">{sr.slippage_multiplier:.0f}x '
                f"({sr.slippage_bps_one_way:.0f}bps)</td>"
                f'<td class="num">{escape_html(_fmt_pct(sr.pre_tax.total_return))}</td>'
                f'<td class="num">{escape_html(_fmt_pct(sr.after_tax.total_return))}</td>'
                f'<td class="num">{escape_html(_fmt_pct(sr.after_tax.max_drawdown))}</td>'
                f'<td class="num">{escape_html(_fmt_num(sr.after_tax.sharpe, ".2f") or "N/A")}</td>'
                f'<td class="num">{escape_html(p_cell)}</td>'
                f'<td class="num">{sr.blocked_missing_open_trades}</td>'
                f'<td class="num">{sr.deferred_entries}</td>'
                "</tr>"
            )

    ev_rows = [
        "<tr>"
        f"<td>{escape_html(s.severity_bucket)}</td>"
        f"<td>{escape_html(s.horizon)}</td>"
        f'<td class="num">{s.n_events}</td>'
        f'<td class="num">{escape_html(_fmt_pct(s.mean))}</td>'
        f'<td class="num">{escape_html(_fmt_pct(s.median))}</td>'
        f'<td class="num">{escape_html(_fmt_pct(s.hit_rate_negative))}</td>'
        "</tr>"
        for s in report.event_study.summaries
    ]
    q_rows = [
        "<tr>"
        f"<td>{escape_html(q.symbol)}</td>"
        f"<td>{escape_html(q.reason)}</td>"
        f"<td>{escape_html(q.detail)}</td>"
        "</tr>"
        for q in report.data_integrity.quarantined
    ]
    return "\n".join(
        [
            "<!DOCTYPE html>",
            '<html lang="en">',
            "<head>",
            '<meta charset="utf-8">',
            '<meta name="viewport" content="width=device-width, initial-scale=1">',
            "<title>Catalyst-Terminal Pre-Registered Ablation Audit</title>",
            "<style>",
            "body{font-family:system-ui,-apple-system,sans-serif;background:#0f172a;color:#e2e8f0;"
            "margin:0;padding:24px;line-height:1.4;}",
            ".wrap{max-width:1380px;margin:0 auto;}",
            ".meta{color:#94a3b8;font-size:0.9rem;margin-bottom:16px;}",
            ".banner{padding:12px 14px;border-radius:8px;margin-bottom:12px;font-size:0.92rem;}",
            ".banner-err{background:#7f1d1d;color:#fecaca;border:1px solid #ef4444;}",
            ".banner-warn{background:#451a03;color:#fde68a;border:1px solid #d97706;}",
            "h2{margin:20px 0 8px;font-size:1.1rem;color:#f8fafc;}",
            "table{width:100%;border-collapse:collapse;background:#1e293b;font-size:0.86rem;}",
            "th{background:#0b1220;color:#cbd5e1;text-align:left;padding:10px;}",
            "td{padding:10px;border-top:1px solid #334155;}",
            ".num{text-align:right;font-variant-numeric:tabular-nums;}",
            "</style>",
            "</head>",
            "<body>",
            '<div class="wrap">',
            "<h1>Catalyst-Terminal Pre-Registered Ablation Audit</h1>",
            f'<div class="meta">{escape_html(report.start_date.isoformat())} .. '
            f"{escape_html(report.end_date.isoformat())} ({report.span_calendar_days}d) | "
            f"Benchmark: {escape_html(report.benchmark_name)} "
            f"({escape_html(report.benchmark_series_type.value)}) | "
            "Cash yield: 0.0% | "
            f"Thresholds SHA-256: {escape_html(report.thresholds_sha256[:16])}...</div>",
            *banners,
            "<h2>Hypothesis Matrix (H0..H5 across 1x/2x/3x Slippage Stress)</h2>",
            "<table><thead><tr>"
            "<th>Hypothesis</th><th>Verdict</th><th class=\"num\">Slippage</th>"
            '<th class="num">Pre-Tax Ret</th><th class="num">After-Tax Ret</th>'
            '<th class="num">Max DD</th><th class="num">Sharpe</th>'
            '<th class="num">p_adj</th><th class="num">Blocked</th><th class="num">Deferred</th>'
            "</tr></thead><tbody>",
            *hyp_rows,
            "</tbody></table>",
            "<h2>Event Study Summary</h2>",
            "<table><thead><tr>"
            "<th>Severity</th><th>Horizon</th><th class=\"num\">Events</th>"
            '<th class="num">Mean AR</th><th class="num">Median AR</th>'
            '<th class="num">Hit Rate &lt; 0</th>'
            "</tr></thead><tbody>",
            *(ev_rows or ['<tr><td colspan="6">(no events)</td></tr>']),
            "</tbody></table>",
            "<h2>Quarantined Symbols</h2>",
            "<table><thead><tr><th>Symbol</th><th>Reason</th><th>Detail</th></tr></thead><tbody>",
            *(q_rows or ['<tr><td colspan="3">(none)</td></tr>']),
            "</tbody></table>",
            "</div>",
            "</body>",
            "</html>",
        ]
    )

"""Governance and positioning flags: promoter pledge, PIT cluster selling, SAST, revisions."""

from __future__ import annotations

from datetime import timedelta

from catalyst_terminal.forensics_engine.contracts import (
    ForensicFlag,
    ForensicFlagSeverity,
    ForensicsThresholds,
)
from catalyst_terminal.nse_client.contracts import FilingRevisionType, PledgeRecord
from catalyst_terminal.pit_store.queries import AsOfSnapshot


def evaluate_governance(
    snapshot: AsOfSnapshot,
    *,
    prior_pledge: PledgeRecord | None,
    revision_count_180d: int,
    thresholds: ForensicsThresholds,
) -> tuple[ForensicFlag, ...]:
    """Evaluate pledge, PIT insider selling, SAST sales, and revision churn flags."""
    flags: list[ForensicFlag] = []
    pledge = snapshot.latest_pledge
    if pledge is not None:
        has_promoter = (
            pledge.tot_promoter_holding is not None
            and pledge.tot_promoter_holding > 0
            and pledge.perc_promoter_shares_pledged is not None
        )
        if has_promoter and pledge.perc_promoter_shares_pledged is not None:
            pct = pledge.perc_promoter_shares_pledged
            if pct >= thresholds.promoter_pledge_risk_pct:
                flags.append(
                    ForensicFlag(
                        "PROMOTER_PLEDGE_HIGH",
                        ForensicFlagSeverity.RISK,
                        f"Promoter pledge {pct:.2f}% >= {thresholds.promoter_pledge_risk_pct:.0f}%",
                        period_end=pledge.shp_date,
                    )
                )
            elif pct >= thresholds.promoter_pledge_watch_pct:
                flags.append(
                    ForensicFlag(
                        "PROMOTER_PLEDGE_WATCH",
                        ForensicFlagSeverity.WATCH,
                        (
                            f"Promoter pledge {pct:.2f}% >= "
                            f"{thresholds.promoter_pledge_watch_pct:.0f}%"
                        ),
                        period_end=pledge.shp_date,
                    )
                )
            if (
                prior_pledge is not None
                and prior_pledge.perc_promoter_shares_pledged is not None
                and pct - prior_pledge.perc_promoter_shares_pledged
                >= thresholds.promoter_pledge_spike_pp
            ):
                delta = pct - prior_pledge.perc_promoter_shares_pledged
                flags.append(
                    ForensicFlag(
                        "PROMOTER_PLEDGE_SPIKE",
                        ForensicFlagSeverity.WATCH,
                        f"Promoter pledge rose {delta:+.2f} pp vs prior snapshot",
                        period_end=pledge.shp_date,
                    )
                )
        elif (
            pledge.perc_total_shares_pledged is not None and pledge.perc_total_shares_pledged > 0.0
        ):
            flags.append(
                ForensicFlag(
                    "NON_PROMOTER_ENCUMBRANCE_PRESENT",
                    ForensicFlagSeverity.INFO,
                    (
                        f"Zero promoter holding; total issued encumbrance "
                        f"{pledge.perc_total_shares_pledged:.2f}%"
                    ),
                    period_end=pledge.shp_date,
                )
            )

    pit_cutoff = snapshot.as_of_utc - timedelta(days=thresholds.insider_sell_lookback_days)
    recent_sells = [
        r
        for r in snapshot.pit_insiders
        if r.normalized_side == "SELL"
        and r.reported_ts_utc is not None
        and pit_cutoff <= r.reported_ts_utc <= snapshot.as_of_utc
        and r.normalized_value_inr is not None
        and r.normalized_value_inr > 0.0
    ]
    total_sell_inr = sum(r.normalized_value_inr or 0.0 for r in recent_sells)
    if (
        len(recent_sells) >= thresholds.insider_sell_min_txns
        and total_sell_inr >= thresholds.insider_sell_min_inr
    ):
        flags.append(
            ForensicFlag(
                "INSIDER_CLUSTER_SELLING",
                ForensicFlagSeverity.WATCH,
                (
                    f"{len(recent_sells)} insider sells totaling "
                    f"INR {total_sell_inr / 1e7:.2f} Cr in {thresholds.insider_sell_lookback_days}d"
                ),
            )
        )

    sast_cutoff = snapshot.as_of_utc - timedelta(days=thresholds.announcement_lookback_days)
    for sast in snapshot.sast_filings:
        if (
            sast.reported_ts_utc is None
            or sast.reported_ts_utc < sast_cutoff
            or sast.reported_ts_utc > snapshot.as_of_utc
        ):
            continue
        sale_text = sast.acq_sale_type.lower()
        if "sale" in sale_text or "disposal" in sale_text:
            flags.append(
                ForensicFlag(
                    "SAST_SUBSTANTIAL_SALE",
                    ForensicFlagSeverity.WATCH,
                    f"SAST {sast.reg_type} sale by {sast.acquirer_name}",
                    source_seq_id=sast.application_no,
                )
            )
            break

    if revision_count_180d >= 2:
        flags.append(
            ForensicFlag(
                "REVISION_CHURN_HIGH",
                ForensicFlagSeverity.RISK,
                f"{revision_count_180d} filing revisions in trailing 180d",
            )
        )
    elif snapshot.filings and snapshot.filings[0].revision_type == FilingRevisionType.REVISION:
        flags.append(
            ForensicFlag(
                "FILING_REVISION_PRESENT",
                ForensicFlagSeverity.WATCH,
                "Latest financial filing is a Revision",
                period_end=snapshot.filings[0].period_end,
                source_seq_id=snapshot.filings[0].seq_id,
            )
        )

    return tuple(flags)

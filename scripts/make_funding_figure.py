"""Generate 300 DPI Okabe-Ito funding-rate rebuild & residual-forensics figure.

Run from repo root:
    uv run --python 3.13 --no-build --with matplotlib python scripts/make_funding_figure.py

Outputs:
    results/funding_audit_summary.json
    results/figures/funding_rebuild_audit.png
"""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path

import matplotlib.dates as mdates
import matplotlib.pyplot as plt
import numpy as np

from dvolcheck.funding import audit_instrument

UTC = dt.UTC
DATA_DIR = Path("data")
SUMMARY_OUT = Path("results/funding_audit_summary.json")
FIG_OUT = Path("results/figures/funding_rebuild_audit.png")

# Okabe-Ito colorblind-safe palette
OI_BLUE = "#0072B2"
OI_VERMILION = "#D55E00"
OI_GREEN = "#009E73"
OI_ORANGE = "#E69F00"
OI_SKY = "#56B4E9"
OI_PURPLE = "#CC79A7"
CHARCOAL = "#222222"

plt.rcParams.update(
    {
        "font.family": "DejaVu Sans",
        "font.size": 9.5,
        "axes.titlesize": 10.8,
        "axes.titleweight": "bold",
        "axes.labelsize": 9.3,
        "axes.spines.top": False,
        "axes.spines.right": False,
        "axes.grid": True,
        "grid.alpha": 0.25,
        "grid.linestyle": "--",
        "legend.frameon": True,
        "legend.framealpha": 0.94,
        "legend.edgecolor": "#CCCCCC",
        "savefig.dpi": 300,
    }
)


def _to_dt(ts_ms: list[int]) -> list[dt.datetime]:
    return [dt.datetime.fromtimestamp(t / 1000.0, UTC) for t in ts_ms]


def build_figure(btc: dict, eth: dict) -> None:
    fig, axes = plt.subplots(
        2,
        2,
        figsize=(14.4, 9.2),
        gridspec_kw={"hspace": 0.34, "wspace": 0.24},
    )

    # ------------------------------------------------------------------
    # Panel (a): 60-day BTC-PERPETUAL published vs rebuilt 8h funding
    # ------------------------------------------------------------------
    ax_a = axes[0, 0]
    bs = btc["series"]
    dts_a = _to_dt(bs["rebuild_8h_ts"])
    pub_bps = np.array(bs["rebuild_8h_pub"], dtype=float) * 1e4
    pred_bps = np.array(bs["rebuild_8h_pred"], dtype=float) * 1e4

    ax_a.axhline(0.0, color="#666666", linewidth=0.9, zorder=1)
    ax_a.plot(
        dts_a, pred_bps, color=OI_SKY, linewidth=1.15, alpha=0.88, label="Rebuilt 8h TWAP (hourly close)", zorder=2
    )
    ax_a.plot(dts_a, pub_bps, color=OI_BLUE, linewidth=1.35, label="Published 8h funding (Deribit)", zorder=3)

    t_outage = dt.datetime(2026, 11, 20, 21, 0, tzinfo=UTC)
    ax_a.axvline(t_outage, color=OI_PURPLE, linestyle=":", linewidth=1.2, zorder=2)
    ax_a.annotate(
        "Nov 20 outage\n(100 min freeze)",
        xy=(t_outage, 0.4),
        xytext=(10, 28),
        textcoords="offset points",
        ha="left",
        va="bottom",
        fontsize=7.8,
        color=OI_PURPLE,
        arrowprops={"arrowstyle": "->", "color": OI_PURPLE, "lw": 0.9},
        bbox={"boxstyle": "round,pad=0.22", "facecolor": "white", "edgecolor": OI_PURPLE, "alpha": 0.95},
    )

    # Annotate Dec 5 negative excursion cleanly in the open white space between Nov 22 and Dec 4
    idx_min = int(np.argmin(pub_bps))
    ax_a.annotate(
        f"Dec 5 basis stress\n(pub {pub_bps[idx_min]:.1f} bps)",
        xy=(dts_a[idx_min], pub_bps[idx_min]),
        xytext=(-84, 38),
        textcoords="offset points",
        ha="left",
        va="center",
        fontsize=7.8,
        color=CHARCOAL,
        arrowprops={"arrowstyle": "->", "color": "#555555", "lw": 0.9},
        bbox={"boxstyle": "round,pad=0.22", "facecolor": "white", "edgecolor": "#CCCCCC", "alpha": 0.96},
    )

    r8_b = btc["hourly_rebuild_8h"]["overall"]
    r8_e = eth["hourly_rebuild_8h"]["overall"]
    max_par = max(btc["exact_float_parity"]["twap_8h_max_abs"], eth["exact_float_parity"]["twap_8h_max_abs"])
    box_a = (
        f"60-day hourly rebuild (n={r8_b['n']:,} h/asset)\n"
        f"BTC: MAE {r8_b['mae_bps']:.3f} bp | med {r8_b['median_abs'] * 1e4:.3f} bp | r={r8_b['corr']:.3f}\n"
        f"ETH: MAE {r8_e['mae_bps']:.3f} bp | med {r8_e['median_abs'] * 1e4:.3f} bp | r={r8_e['corr']:.3f}\n"
        f"Exact Fraction vs float: <= {max_par:.1e}"
    )
    ax_a.text(
        0.02,
        0.04,
        box_a,
        transform=ax_a.transAxes,
        ha="left",
        va="bottom",
        fontsize=7.5,
        family="monospace",
        bbox={"boxstyle": "round,pad=0.30", "facecolor": "white", "edgecolor": OI_BLUE, "alpha": 0.96},
    )

    ax_a.set_title("(a) 60-Day BTC-PERPETUAL Published vs. Rebuilt 8h Funding", pad=8)
    ax_a.set_ylabel("8-Hour Funding Rate (bps)")
    ax_a.set_xlabel("UTC Date (2026)")
    ymin_a = min(-14.8, float(np.min(pred_bps)) - 0.8)
    ax_a.set_ylim(ymin_a, 4.2)
    ax_a.xaxis.set_major_formatter(mdates.DateFormatter("%b %d", tz=UTC))
    ax_a.xaxis.set_major_locator(mdates.DayLocator(interval=10))
    ax_a.legend(loc="upper left", fontsize=8.0)

    # ------------------------------------------------------------------
    # Panel (b): 8h Inverse-Perpetual Conservation Law vs Naive Sum
    # ------------------------------------------------------------------
    ax_b = axes[0, 1]
    es = eth["series"]
    dts_b = _to_dt(bs["conservation_ts"])
    dts_e = _to_dt(es["conservation_ts"])
    floor = 1e-16
    btc_ex = np.maximum(np.array(bs["conservation_exact_err"], dtype=float), floor)
    eth_ex = np.maximum(np.array(es["conservation_exact_err"], dtype=float), floor)
    btc_nv = np.maximum(np.array(bs["conservation_naive_err"], dtype=float), floor)
    eth_nv = np.maximum(np.array(es["conservation_naive_err"], dtype=float), floor)

    ax_b.plot(dts_b, btc_nv, color=OI_VERMILION, linewidth=1.05, alpha=0.75, label="BTC naive sum Σ r_1h", zorder=2)
    ax_b.plot(dts_e, eth_nv, color=OI_ORANGE, linewidth=0.95, alpha=0.72, label="ETH naive sum Σ r_1h", zorder=2)
    ax_b.scatter(dts_b, btc_ex, color=OI_BLUE, s=9, alpha=0.82, linewidths=0, label="BTC exact inverse law", zorder=4)
    ax_b.scatter(dts_e, eth_ex, color=OI_GREEN, s=7, alpha=0.75, linewidths=0, label="ETH exact inverse law", zorder=3)

    ax_b.axhline(1e-15, color="#555555", linestyle="--", linewidth=0.9, zorder=1)
    ax_b.text(
        0.02,
        0.16,
        "IEEE-754 floor (< 1e-15): 80.8% BTC / 81.5% ETH exact",
        transform=ax_b.transAxes,
        fontsize=7.5,
        color="#333333",
        zorder=6,
        bbox={"boxstyle": "round,pad=0.22", "facecolor": "white", "edgecolor": "#CCCCCC", "alpha": 0.96},
    )

    t_spike = dt.datetime(2026, 11, 21, 5, 0, tzinfo=UTC)
    max_spike = max(
        btc["conservation_8h"]["exact_inverse_weighted"]["max_abs"],
        eth["conservation_8h"]["exact_inverse_weighted"]["max_abs"],
    )
    ax_b.annotate(
        "Nov 21 05:00 UTC (8h outage echo)\nBTC 3.4e-6 | ETH 4.9e-6",
        xy=(t_spike, max_spike),
        xytext=(-145, 22),
        textcoords="offset points",
        ha="left",
        va="bottom",
        fontsize=7.4,
        color=CHARCOAL,
        zorder=7,
        arrowprops={"arrowstyle": "->", "color": OI_PURPLE, "lw": 1.0},
        bbox={"boxstyle": "round,pad=0.22", "facecolor": "white", "edgecolor": OI_PURPLE, "alpha": 0.96},
    )

    c_b = btc["conservation_8h"]
    c_e = eth["conservation_8h"]
    cb_ex, cb_nv = c_b["exact_inverse_weighted"]["mae"], c_b["naive_unweighted_sum"]["mae"]
    ce_ex, ce_nv = c_e["exact_inverse_weighted"]["mae"], c_e["naive_unweighted_sum"]["mae"]
    ratio_b = cb_nv / cb_ex
    ratio_e = ce_nv / ce_ex
    ax_b.text(
        0.98,
        0.16,
        f"MAE reduction vs naive sum:\nBTC {ratio_b:.0f}x ({cb_ex:.1e} vs {cb_nv:.1e})\n"
        f"ETH {ratio_e:.0f}x ({ce_ex:.1e} vs {ce_nv:.1e})",
        transform=ax_b.transAxes,
        ha="right",
        va="bottom",
        fontsize=7.3,
        family="monospace",
        zorder=6,
        bbox={"boxstyle": "round,pad=0.26", "facecolor": "white", "edgecolor": "#CCCCCC", "alpha": 0.96},
    )

    ax_b.set_yscale("log")
    ax_b.set_ylim(2e-17, 1.5e-1)
    ax_b.set_title("(b) 8h Accumulator Conservation: Exact Inverse Law vs. Naive Sum", pad=8)
    ax_b.set_ylabel("|Predicted − Published 8h| (decimal, log)")
    ax_b.set_xlabel("UTC Date (2026)")
    ax_b.xaxis.set_major_formatter(mdates.DateFormatter("%b %d", tz=UTC))
    ax_b.xaxis.set_major_locator(mdates.DayLocator(interval=10))
    ax_b.legend(loc="upper right", fontsize=7.5, ncol=2, markerscale=1.4)

    # ------------------------------------------------------------------
    # Panel (c): Clamp-Regime Breakdown & Rebuild MAE (60-Day Hourly)
    # ------------------------------------------------------------------
    ax_c = axes[1, 0]
    cats = [
        ("Deadband\n(pub = 0%)", "deadband_zero"),
        ("Positive\n(pub > 0)", "positive"),
        ("Negative\n(pub < 0)", "negative"),
        ("Overall\n(all 60d)", "overall"),
    ]
    btc_maes = []
    eth_maes = []
    btc_shares = []
    eth_shares = []
    for _, key in cats:
        if key == "overall":
            btc_maes.append(btc["hourly_rebuild_8h"]["overall"]["mae_bps"])
            eth_maes.append(eth["hourly_rebuild_8h"]["overall"]["mae_bps"])
            btc_shares.append(100.0)
            eth_shares.append(100.0)
        else:
            rb = btc["hourly_rebuild_8h"]["regimes"][key]
            re = eth["hourly_rebuild_8h"]["regimes"][key]
            btc_maes.append(rb["mae_bps"])
            eth_maes.append(re["mae_bps"])
            btc_shares.append(rb["share_pct"])
            eth_shares.append(re["share_pct"])

    x = np.arange(len(cats))
    w = 0.36
    ax_c.bar(x - w / 2, btc_maes, width=w, color=OI_BLUE, label="BTC-PERPETUAL (cap ±50 bps)")
    ax_c.bar(x + w / 2, eth_maes, width=w, color=OI_GREEN, label="ETH-PERPETUAL (cap ±100 bps)")

    for i, (bv, ev, bs_pct, es_pct) in enumerate(zip(btc_maes, eth_maes, btc_shares, eth_shares, strict=True)):
        b_lbl = f"{bv:.3f}\n({bs_pct:.0f}%)" if i < 3 else f"{bv:.3f}"
        e_lbl = f"{ev:.3f}\n({es_pct:.0f}%)" if i < 3 else f"{ev:.3f}"
        ax_c.text(
            i - w / 2, bv + 0.015, b_lbl, ha="center", va="bottom", fontsize=7.4, color=OI_BLUE, fontweight="bold"
        )
        ax_c.text(
            i + w / 2, ev + 0.015, e_lbl, ha="center", va="bottom", fontsize=7.4, color=OI_GREEN, fontweight="bold"
        )

    z1_b = btc["hourly_rebuild_1h"]["regimes"]["deadband_zero"]
    z1_e = eth["hourly_rebuild_1h"]["regimes"]["deadband_zero"]
    zb_line = (
        f"  BTC: {z1_b['pred_exact_zero_pct']:.1f}% "
        f"({z1_b['pred_exact_zero']}/{z1_b['n']} h, {z1_b['share_pct']:.1f}% of hours)\n"
    )
    ze_line = (
        f"  ETH: {z1_e['pred_exact_zero_pct']:.1f}% "
        f"({z1_e['pred_exact_zero']}/{z1_e['n']} h, {z1_e['share_pct']:.1f}% of hours)\n"
    )
    note_c = (
        f"1h deadband exact-zero recall:\n{zb_line}{ze_line}"
        f"8h cap hits (60d): 0 BTC, 0 ETH | Sign mismatch: 1.6% BTC, 7.0% ETH"
    )
    ax_c.text(
        0.02,
        0.96,
        note_c,
        transform=ax_c.transAxes,
        ha="left",
        va="top",
        fontsize=7.5,
        bbox={"boxstyle": "round,pad=0.28", "facecolor": "white", "edgecolor": "#CCCCCC", "alpha": 0.94},
    )

    ax_c.set_xticks(x)
    ax_c.set_xticklabels([c[0] for c in cats], fontsize=8.8)
    ax_c.set_ylim(0.0, 1.04)
    ax_c.set_ylabel("8-Hour Rebuild MAE (bps)")
    ax_c.set_title("(c) 60-Day Rebuild MAE & Regime Share (±0.025% Damper)", pad=8)
    ax_c.legend(loc="upper right", fontsize=7.8)

    # ------------------------------------------------------------------
    # Panel (d): 24h 1-Minute Instantaneous Rebuild ECDF (Raw vs Basis-EMA)
    # ------------------------------------------------------------------
    ax_d = axes[1, 1]
    s1_b = bs["snapshot_1m"]
    s1_e = es["snapshot_1m"]

    curves = [
        (
            np.sort(np.abs(np.array(s1_b["pred_raw"]) - np.array(s1_b["pub"])) * 1e4),
            f"BTC 1m raw close (MAE {btc['snapshot_1m_24h']['raw_1m_close']['mae_bps']:.3f} bp)",
            OI_BLUE,
            "--",
        ),
        (
            np.sort(np.abs(np.array(s1_b["pred_ema"]) - np.array(s1_b["pub"])) * 1e4),
            f"BTC 1m basis-EMA α=0.5 (MAE {btc['snapshot_1m_24h']['ema_alpha_050']['mae_bps']:.3f} bp)",
            OI_BLUE,
            "-",
        ),
        (
            np.sort(np.abs(np.array(s1_e["pred_raw"]) - np.array(s1_e["pub"])) * 1e4),
            f"ETH 1m raw close (MAE {eth['snapshot_1m_24h']['raw_1m_close']['mae_bps']:.3f} bp)",
            OI_GREEN,
            "--",
        ),
        (
            np.sort(np.abs(np.array(s1_e["pred_ema"]) - np.array(s1_e["pub"])) * 1e4),
            f"ETH 1m basis-EMA α=0.5 (MAE {eth['snapshot_1m_24h']['ema_alpha_050']['mae_bps']:.3f} bp)",
            OI_GREEN,
            "-",
        ),
    ]
    for vals, lbl, col, ls in curves:
        cdf = np.arange(1, len(vals) + 1) / len(vals) * 100.0
        ax_d.plot(vals, cdf, color=col, linestyle=ls, linewidth=1.8, label=lbl)

    ax_d.axvline(0.25, color="#888888", linestyle=":", linewidth=1.0)
    ax_d.text(0.27, 24.0, "0.25 bp\n(1/10 damper)", fontsize=7.6, color="#444444")

    tk_b = btc["live_ticker"]["max_abs_diff"]
    tk_e = eth["live_ticker"]["max_abs_diff"]
    note_d = (
        f"Live ticker exact-formula check (n=10 each):\n"
        f"  BTC: max |err| = {tk_b:.2e}  (1e-8 rounding grid)\n"
        f"  ETH: max |err| = {tk_e:.2e}  (1e-6 grid, 100x coarser)\n"
        f"1m basis-EMA cuts MAE ~45%, 0 sign mismatches"
    )
    ax_d.text(
        0.97,
        0.06,
        note_d,
        transform=ax_d.transAxes,
        ha="right",
        va="bottom",
        fontsize=7.4,
        family="monospace",
        bbox={"boxstyle": "round,pad=0.28", "facecolor": "white", "edgecolor": OI_VERMILION, "alpha": 0.94},
    )

    ax_d.set_xlim(-0.04, 2.2)
    ax_d.set_ylim(0.0, 103.0)
    ax_d.set_xlabel("|Rebuilt − Published Instantaneous Funding| (bps)")
    ax_d.set_ylabel("Share of 1-Minute Observations (%)")
    ax_d.set_title("(d) 24h 1-Min Rebuild ECDF: Basis-EMA Smoothing & Ticker Grid", pad=8)
    ax_d.legend(loc="lower right", bbox_to_anchor=(0.99, 0.30), fontsize=7.5)

    fig.suptitle(
        "Deribit Perpetual Funding Rate Exact Rebuild & Residual Forensics (2026-10-15 to 2026-12-14)",
        fontsize=13.0,
        fontweight="bold",
        y=0.985,
    )
    fig.subplots_adjust(top=0.915, bottom=0.07, left=0.065, right=0.985)
    FIG_OUT.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(FIG_OUT, dpi=300, bbox_inches="tight", pad_inches=0.14)
    plt.close(fig)


def main() -> None:
    btc = audit_instrument(DATA_DIR, "BTC-PERPETUAL", exact_check=True, return_series=True)
    eth = audit_instrument(DATA_DIR, "ETH-PERPETUAL", exact_check=True, return_series=True)

    summary = {
        "BTC-PERPETUAL": {k: v for k, v in btc.items() if k != "series"},
        "ETH-PERPETUAL": {k: v for k, v in eth.items() if k != "series"},
    }
    SUMMARY_OUT.parent.mkdir(parents=True, exist_ok=True)
    SUMMARY_OUT.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")

    build_figure(btc, eth)
    print(f"Wrote {SUMMARY_OUT} and {FIG_OUT}")


if __name__ == "__main__":
    main()

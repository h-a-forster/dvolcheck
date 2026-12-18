"""Generate 300 DPI Okabe-Ito WebSocket L2 Depth, A2 Tick-Mode & Wing Basis Audit figure.

Run from repo root:
    uv run --python 3.13 --no-build --with matplotlib python scripts/make_l2_figure.py

Inputs:
    data/live/2026-12-18-l2/{l2-book,l2-trades,l2-dvol,options,dvol}-{BTC,ETH}.ndjson

Outputs:
    results/l2_audit_summary.json
    results/figures/fig6_l2_depth_and_wing_audit.png
"""

from __future__ import annotations

import datetime as dt
import json
from fractions import Fraction
from pathlib import Path

import matplotlib.dates as mdates
import matplotlib.pyplot as plt
import numpy as np

from dvolcheck import l2

UTC = dt.UTC
CONFIG_PATH = Path("configs/recipe_v2023.toml")
CAPTURE_DIR = Path("data/live/2026-12-18-l2")
SUMMARY_OUT = Path("results/l2_audit_summary.json")
FIG_OUT = Path("results/figures/fig6_l2_depth_and_wing_audit.png")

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
        "font.size": 9.3,
        "axes.titlesize": 10.5,
        "axes.titleweight": "bold",
        "axes.labelsize": 9.1,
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


def build_figure(rep: dict) -> None:
    fig, axes = plt.subplots(
        2,
        2,
        figsize=(14.4, 9.4),
        gridspec_kw={"hspace": 0.36, "wspace": 0.25},
    )

    btc = rep["currencies"]["BTC"]
    eth = rep["currencies"]["ETH"]

    # ------------------------------------------------------------------
    # Panel (a): Live Clock-Matched L2 - WS L1 Raw DVOL Basis & A2 Separation
    # ------------------------------------------------------------------
    ax_a = axes[0, 0]
    bs = btc["series"]
    es = eth["series"]
    dts_b = [dt.datetime.fromtimestamp(t, UTC) for t in bs["times"]]
    dts_e = [dt.datetime.fromtimestamp(t, UTC) for t in es["times"]]

    b_stp_l1 = np.array(bs["raw_l2_steps"]) - np.array(bs["raw_l1_ws"])
    b_fix_l1 = np.array(bs["raw_l2_fixed"]) - np.array(bs["raw_l1_ws"])
    e_stp_l1 = np.array(es["raw_l2_steps"]) - np.array(es["raw_l1_ws"])
    e_fix_l1 = np.array(es["raw_l2_fixed"]) - np.array(es["raw_l1_ws"])

    ax_a.axhline(0.0, color="#555555", lw=0.9, zorder=1)
    ax_a.plot(dts_b, b_stp_l1, color=OI_BLUE, lw=1.35, label="BTC: L2(tick_steps) − WS L1")
    ax_a.plot(dts_b, b_fix_l1, color=OI_SKY, lw=1.1, ls="--", label="BTC: L2(fixed 0.0005) − WS L1")
    ax_a.plot(dts_e, e_stp_l1, color=OI_GREEN, lw=1.35, label="ETH: L2(tick_steps) − WS L1")
    ax_a.plot(dts_e, e_fix_l1, color=OI_ORANGE, lw=1.1, ls="--", label="ETH: L2(fixed 0.0005) − WS L1")

    bb_s = btc["basis_raw_volpt"]["l2_steps_minus_l1_ws"]
    bb_a2 = btc["basis_raw_volpt"]["l2_steps_minus_l2_fixed_A2"]
    eb_s = eth["basis_raw_volpt"]["l2_steps_minus_l1_ws"]
    eb_a2 = eth["basis_raw_volpt"]["l2_steps_minus_l2_fixed_A2"]
    ax_a.text(
        0.02,
        0.04,
        f"Clock-matched L2(steps) − WS L1 raw basis (vol pts):\n"
        f"  BTC: mean {bb_s['mean']:+.4f} | MAE {bb_s['mae']:.4f} | max {bb_s['max_abs']:.4f}\n"
        f"  ETH: mean {eb_s['mean']:+.4f} | MAE {eb_s['mae']:.4f} | max {eb_s['max_abs']:.4f}\n"
        f"A2 (steps − fixed) MAE: BTC {bb_a2['mae']:.4f} | ETH {eb_a2['mae']:.4f}",
        transform=ax_a.transAxes,
        ha="left",
        va="bottom",
        fontsize=7.2,
        family="monospace",
        bbox={"boxstyle": "round,pad=0.28", "facecolor": "white", "edgecolor": OI_BLUE, "alpha": 0.95},
    )

    all_y = np.concatenate([b_stp_l1, b_fix_l1, e_stp_l1, e_fix_l1])
    ypad = max(0.008, 0.35 * float(np.ptp(all_y)))
    ax_a.set_ylim(float(np.min(all_y)) - ypad * 1.65, float(np.max(all_y)) + ypad * 1.1)
    ax_a.set_ylabel("L2 − WS L1 DVOL.Raw Basis (vol pts)")
    ax_a.set_xlabel("2026-12-18 UTC (Live WebSocket Capture)")
    ax_a.set_title("(a) Clock-Matched L2 Depth vs. WS L1 DVOL.Raw Basis (A2 Fixed vs. Steps)", pad=8)
    ax_a.xaxis.set_major_formatter(mdates.DateFormatter("%H:%M", tz=UTC))
    ax_a.xaxis.set_major_locator(mdates.MinuteLocator(interval=1))
    ax_a.legend(loc="upper left", fontsize=7.3, ncol=2)

    # ------------------------------------------------------------------
    # Panel (b): Published DVOL Tracking RMSE (REST L1 vs WS L1 vs L2 vs Mark)
    # ------------------------------------------------------------------
    ax_b = axes[0, 1]
    modes_b = [
        ("L1\n(REST)", "l1_tob"),
        ("L1\n(WS)", "l1_ws"),
        ("L2 Fixed\n(A2a)", "l2_fixed"),
        ("L2 Steps\n(A2b)", "l2_steps"),
        ("Mark\nOnly", "mark_only"),
    ]
    metric_key = "ema_vs_pub" if "ema_vs_pub" in btc["variants"]["l1_tob"] else "raw_vs_pub"
    btc_rmse = [btc["variants"][k][metric_key]["rmse"] for _, k in modes_b]
    eth_rmse = [eth["variants"][k][metric_key]["rmse"] for _, k in modes_b]
    btc_bias = [btc["variants"][k][metric_key]["bias"] for _, k in modes_b]
    eth_bias = [eth["variants"][k][metric_key]["bias"] for _, k in modes_b]

    x = np.arange(len(modes_b))
    w = 0.40
    ax_b.bar(x - w / 2, btc_rmse, width=w * 0.92, color=OI_BLUE, label=f"BTC (DepthVol={btc['depth_volume']} BTC)")
    ax_b.bar(x + w / 2, eth_rmse, width=w * 0.92, color=OI_GREEN, label=f"ETH (DepthVol={eth['depth_volume']} ETH)")
    ymax_b = max(max(btc_rmse), max(eth_rmse))
    for i, (br, er, bb, eb) in enumerate(zip(btc_rmse, eth_rmse, btc_bias, eth_bias, strict=True)):
        ax_b.text(
            i - w * 0.56,
            br + ymax_b * 0.018,
            f"{br:.4f}\n({bb:+.4f})",
            ha="center",
            va="bottom",
            fontsize=5.8,
            color=OI_BLUE,
            fontweight="bold",
        )
        ax_b.text(
            i + w * 0.56,
            er + ymax_b * 0.018,
            f"{er:.4f}\n({eb:+.4f})",
            ha="center",
            va="bottom",
            fontsize=5.8,
            color=OI_GREEN,
            fontweight="bold",
        )

    # Summarize BTC & ETH DepthVolume sweeps & Exact Fraction parity in clean callout box
    btc_sw = btc["depth_volume_sweep_l2_steps"]
    eth_sw = eth["depth_volume_sweep_l2_steps"]
    sw_btc = ", ".join(f"{k}:{btc_sw[k][metric_key]['rmse']:.4f}" for k in ("1", "2", "5") if k in btc_sw)
    sw_eth = ", ".join(f"{k}:{eth_sw[k][metric_key]['rmse']:.4f}" for k in ("2", "10", "25", "50") if k in eth_sw)
    max_par = max(
        max(c["l2_fixed_abs_diff"], c["l2_steps_abs_diff"]) for blk in (btc, eth) for c in blk["exact_vs_float_checks"]
    )
    ax_b.text(
        0.02,
        0.96,
        f"DepthVol RMSE sweep ({metric_key.split('_')[0]}):\n"
        f"  BTC: {sw_btc}\n"
        f"  ETH: {sw_eth}\n"
        f"L2 cov: 100% | Fraction vs float <= {max_par:.1e}",
        transform=ax_b.transAxes,
        ha="left",
        va="top",
        fontsize=7.2,
        family="monospace",
        bbox={"boxstyle": "round,pad=0.28", "facecolor": "white", "edgecolor": "#CCCCCC", "alpha": 0.95},
    )

    floor_y = 0.01 / np.sqrt(12.0)
    ax_b.axhline(floor_y, color="#666666", ls=":", lw=1.0, zorder=1)
    ax_b.annotate(
        "0.01 rounding floor (RMSE = 0.00289)",
        xy=(2.50, floor_y),
        xytext=(2.35, 0.022),
        ha="center",
        va="bottom",
        fontsize=7.2,
        color="#444444",
        arrowprops={"arrowstyle": "->", "color": "#666666", "lw": 0.9},
        bbox={"boxstyle": "round,pad=0.22", "facecolor": "white", "edgecolor": "#CCCCCC", "alpha": 0.95},
    )
    ax_b.set_xticks(x)
    ax_b.set_xticklabels([m[0] for m in modes_b], fontsize=8.4)
    ax_b.set_ylim(0, ymax_b * 1.38)
    ax_b.set_ylabel("RMSE vs. Published 1 s DVOL (vol pts; bias in parens)")
    ax_b.set_title("(b) Live Tracking Error: L1 vs. L2 Fixed (A2a) vs. L2 Steps (A2b)", pad=8)
    ax_b.legend(loc="upper right", fontsize=7.6)

    # ------------------------------------------------------------------
    # Panel (c): Thin-Book Frequency (< DepthVolume at L1) Across Delta Buckets
    # ------------------------------------------------------------------
    ax_c = axes[1, 0]
    bkt_order = [
        ("Put Wing\n0.05–0.15", "P_wing_05_15"),
        ("Put Shoulder\n0.15–0.35", "P_shoulder_15_35"),
        ("ATM\n0.35–0.65", "ATM_35_65"),
        ("Call Shoulder\n0.15–0.35", "C_shoulder_15_35"),
        ("Call Wing\n0.05–0.15", "C_wing_05_15"),
    ]
    xb = np.arange(len(bkt_order))
    wb = 0.36
    b_thin = [btc["delta_buckets"].get(k, {}).get("thin_either_pct", 0.0) for _, k in bkt_order]
    e_thin = [eth["delta_buckets"].get(k, {}).get("thin_either_pct", 0.0) for _, k in bkt_order]
    b_vp = [btc["delta_buckets"].get(k, {}).get("dvol_shift_mae_volpt", 0.0) for _, k in bkt_order]
    e_vp = [eth["delta_buckets"].get(k, {}).get("dvol_shift_mae_volpt", 0.0) for _, k in bkt_order]

    ax_c.bar(xb - wb / 2, b_thin, width=wb, color=OI_BLUE, label="BTC: L1 size < 2 BTC (%)")
    ax_c.bar(xb + wb / 2, e_thin, width=wb, color=OI_GREEN, label="ETH: L1 size < 25 ETH (%)")
    ymax_c = max(max(b_thin), max(e_thin), 10.0)
    for i, (bt, et, bv, ev) in enumerate(zip(b_thin, e_thin, b_vp, e_vp, strict=True)):
        ax_c.text(
            i - wb * 0.56,
            bt + ymax_c * 0.015,
            f"{bt:.1f}%\n({bv * 1e3:.2f}m)",
            ha="center",
            va="bottom",
            fontsize=6.5,
            color=OI_BLUE,
            fontweight="bold",
        )
        ax_c.text(
            i + wb * 0.56,
            et + ymax_c * 0.015,
            f"{et:.1f}%\n({ev * 1e3:.2f}m)",
            ha="center",
            va="bottom",
            fontsize=6.5,
            color=OI_GREEN,
            fontweight="bold",
        )

    ax_c.set_xticks(xb)
    ax_c.set_xticklabels([b[0] for b in bkt_order], fontsize=8.0)
    ax_c.set_ylim(0, min(118.0, ymax_c * 1.32))
    ax_c.set_ylabel("Quotes with Top-of-Book Size < DepthVolume (%)")
    ax_c.set_title("(c) Thin Top-of-Book Frequency & Per-Quote DVOL Shift (m = 10⁻³ vol pts)", pad=8)
    ax_c.legend(loc="upper right", fontsize=7.6)

    # ------------------------------------------------------------------
    # Panel (d): Top Individual Strikes Driving L1-vs-L2 DVOL Basis
    # ------------------------------------------------------------------
    ax_d = axes[1, 1]
    top_b = btc["top_wing_strikes"][:4]
    top_e = eth["top_wing_strikes"][:4]
    combined = [(f"{r['instrument']}\n(ΔK={int(r['width'])}, |Δ|={r['abs_delta']:.2f})", r, OI_BLUE) for r in top_b] + [
        (f"{r['instrument']}\n(ΔK={int(r['width'])}, |Δ|={r['abs_delta']:.2f})", r, OI_GREEN) for r in top_e
    ]
    y = np.arange(len(combined))
    maes = [r["mae_volpt"] * 1e3 for _, r, _ in combined]
    maxs = [r["max_abs_volpt"] * 1e3 for _, r, _ in combined]
    cols = [c for _, _, c in combined]

    ax_d.barh(y, maxs, height=0.58, color=cols, alpha=0.28, label="Max |L2 − L1| shift")
    ax_d.barh(y, maes, height=0.58, color=cols, alpha=0.92, label="Mean |L2 − L1| shift")
    xmax_d = max(maxs) if maxs else 1.0
    for i, (m_v, x_v, (_, r, col)) in enumerate(zip(maes, maxs, combined, strict=True)):
        ax_d.text(
            x_v + xmax_d * 0.02,
            i,
            f"MAE {m_v:.2f}m | max {x_v:.2f}m ({r['mean_volpt'] * 1e3:+.2f}m)",
            va="center",
            ha="left",
            fontsize=7.1,
            color=col,
            fontweight="bold",
        )

    ax_d.set_yticks(y)
    ax_d.set_yticklabels([lbl for lbl, _, _ in combined], fontsize=7.3)
    ax_d.set_xlim(0, xmax_d * 1.82)
    ax_d.set_xlabel("Single-Strike DVOL.Raw Contribution |L2(steps) − L1| (10⁻³ vol pts)")
    ax_d.set_title("(d) Top BTC (Blue) & ETH (Green) Wing Strikes Driving L1-vs-L2 Basis", pad=8)
    ax_d.invert_yaxis()
    ax_d.legend(loc="lower right", fontsize=7.4)

    fig.suptitle(
        f"Deribit Live WebSocket L2 Depth, A2 Tick-Mode & Thin-Book Wing Audit "
        f"({btc['start_utc']}–{btc['end_utc'][-9:]})",
        fontsize=12.4,
        fontweight="bold",
        y=0.985,
    )
    fig.subplots_adjust(top=0.915, bottom=0.075, left=0.07, right=0.985)
    FIG_OUT.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(FIG_OUT, dpi=300, bbox_inches="tight", pad_inches=0.14)
    plt.close(fig)


def main() -> None:
    rep = l2.audit_l2_capture(
        CAPTURE_DIR,
        CONFIG_PATH,
        currencies=("BTC", "ETH"),
        depth_volumes={"BTC": Fraction(2), "ETH": Fraction(25)},
        warmup_s=10,
        exact_sample=5,
        return_series=True,
    )
    summary = {
        "capture_dir": rep["capture_dir"],
        "currencies": {c: {k: v for k, v in b.items() if k != "series"} for c, b in rep["currencies"].items()},
    }
    SUMMARY_OUT.parent.mkdir(parents=True, exist_ok=True)
    SUMMARY_OUT.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    build_figure(rep)
    print(f"Wrote {SUMMARY_OUT} and {FIG_OUT}")


if __name__ == "__main__":
    main()

"""Generate publication-grade figures from results/nov25_summary.json and tmp/nov25_series.json.

Run from repo root:
    uv run --python 3.13 --no-build --with matplotlib python scripts/make_figures.py

Outputs (results/figures/):
    fig1_settlement_window_rebuild.png
    fig2_ema_and_ablation.png
    fig3_residual_and_delivery.png
    fig4_53day_1s_diagnostics.png
"""

from __future__ import annotations

import datetime as dt
import json
import math
from pathlib import Path

import matplotlib.dates as mdates
import matplotlib.pyplot as plt
import numpy as np

UTC = dt.UTC
OUT_DIR = Path("results/figures")
T_SETTLE_0 = int(dt.datetime(2026, 11, 25, 7, 0, tzinfo=UTC).timestamp())
T_SETTLE_1 = int(dt.datetime(2026, 11, 25, 8, 0, tzinfo=UTC).timestamp())

# Colorblind-safe publication palette
NAVY = "#1B365D"
CORAL = "#D55E00"
SKY = "#56B4E9"
TEAL = "#009E73"
SLATE = "#6C7A89"
AMBER = "#E69F00"
PURPLE = "#7E57C2"

plt.rcParams.update(
    {
        "font.family": "DejaVu Sans",
        "font.size": 9.5,
        "axes.titlesize": 11,
        "axes.titleweight": "bold",
        "axes.labelsize": 9.5,
        "axes.spines.top": False,
        "axes.spines.right": False,
        "axes.grid": True,
        "grid.alpha": 0.25,
        "grid.linestyle": "--",
        "legend.frameon": True,
        "legend.framealpha": 0.92,
        "legend.edgecolor": "#CCCCCC",
        "savefig.dpi": 200,
    }
)


def _to_dt(epochs: list[int]) -> list[dt.datetime]:
    return [dt.datetime.fromtimestamp(t, UTC) for t in epochs]


def make_fig1(summary: dict, series: dict) -> None:
    """2x2 panel: BTC and ETH reconstructed vs published 1 s DVOL and residuals."""
    fig, axes = plt.subplots(
        2,
        2,
        figsize=(13.5, 7.6),
        gridspec_kw={"height_ratios": [1.55, 1.0], "hspace": 0.14, "wspace": 0.18},
    )

    dt_s0 = dt.datetime.fromtimestamp(T_SETTLE_0, UTC)
    dt_s1 = dt.datetime.fromtimestamp(T_SETTLE_1, UTC)

    for col, (cur, accent) in enumerate((("BTC", NAVY), ("ETH", TEAL))):
        ser = series[cur]
        cur_sum = summary["live_2026_11_25"][cur]
        t_req = _to_dt(ser["times_req"])
        t_srv = _to_dt(ser["times_srv"])
        pub_req = np.array([np.nan if v is None else v for v in ser["pub_req"]], dtype=float)
        pub_srv = np.array([np.nan if v is None else v for v in ser["pub_srv"]], dtype=float)
        raw_req = np.array(ser["raw_req"], dtype=float)
        ema_srv = np.array(ser["ema_srv"], dtype=float)
        ema_mark = np.array(ser["ema_mark"], dtype=float)

        ax_top = axes[0, col]
        ax_bot = axes[1, col]

        # Shaded settlement window
        for ax in (ax_top, ax_bot):
            ax.axvspan(dt_s0, dt_s1, color="#EEF3F8", alpha=0.75, zorder=0)
            ax.axvline(dt_s1, color="#444444", linestyle=":", linewidth=1.1, zorder=2)

        # Top panel: DVOL levels
        ax_top.plot(t_req, raw_req, color=SKY, alpha=0.45, linewidth=0.75, label="DVOL.Raw (1 s)", zorder=2)
        ax_top.plot(t_req, ema_mark, color=SLATE, linestyle=":", linewidth=1.25, label="Mark-only EMA(240)", zorder=3)
        ax_top.plot(t_srv, ema_srv, color=accent, linewidth=2.0, label="Reconstructed EMA(a, 240)", zorder=4)
        ax_top.plot(t_req, pub_req, color=CORAL, linestyle="--", linewidth=1.45, label="Published 1 s DVOL", zorder=5)

        title_extra = "Delivery = 53.7496" if cur == "BTC" else "Settlement-Hour Mean = 66.6866"
        ax_top.set_title(f"{cur} DVOL — 2026-11-25 Settlement Window ({title_extra})", pad=8)
        ax_top.set_ylabel("Annualized Volatility (vol pts)")
        ax_top.tick_params(labelbottom=False)
        ax_top.legend(loc="upper left", fontsize=8.2, ncol=1)

        # Annotate 30-day expiry roll at 08:00 UTC
        y_lo, y_hi = ax_top.get_ylim()
        ax_top.set_ylim(y_lo - 0.05 * (y_hi - y_lo), y_hi + 0.12 * (y_hi - y_lo))
        y_lo, y_hi = ax_top.get_ylim()
        ax_top.annotate(
            "08:00 UTC\n30d expiry roll\n(25DEC26 -> near)",
            xy=(dt_s1, y_hi - 0.04 * (y_hi - y_lo)),
            xytext=(-14, 0),
            textcoords="offset points",
            ha="right",
            va="top",
            fontsize=7.8,
            color="#333333",
            bbox={"boxstyle": "round,pad=0.25", "facecolor": "white", "edgecolor": "#CCCCCC", "alpha": 0.92},
        )

        # Stats box in lower-right
        s_srv = cur_sum["ema_srv_seeded"]
        box_txt = (
            f"07:00-08:00 UTC (n={s_srv['n']:,})\n"
            f"Bias: {s_srv['bias']:+.4f}  |  MAE: {s_srv['mae']:.4f}\n"
            f"RMSE: {s_srv['rmse']:.4f}  |  Max: {s_srv['max_abs']:.4f}\n"
            f"Within ±0.01: {100 * s_srv['within_01']:.1f}%"
        )
        ax_top.text(
            0.98,
            0.05,
            box_txt,
            transform=ax_top.transAxes,
            ha="right",
            va="bottom",
            fontsize=8.0,
            family="monospace",
            bbox={"boxstyle": "round,pad=0.35", "facecolor": "white", "edgecolor": accent, "alpha": 0.94},
        )

        # Bottom panel: residuals (server-time aligned)
        resid = ema_srv - pub_srv
        ax_bot.axhspan(-0.005, 0.005, color=TEAL, alpha=0.14, label="±0.005 quantization floor", zorder=1)
        ax_bot.axhline(0.0, color="#333333", linewidth=0.8, zorder=2)
        ax_bot.plot(t_srv, resid, color=accent, linewidth=1.0, zorder=3, label="Reconstructed − Published")
        ax_bot.set_ylabel("Residual (vol pts)")
        ax_bot.set_xlabel("Time (UTC, 2026-11-25)")
        ax_bot.xaxis.set_major_formatter(mdates.DateFormatter("%H:%M", tz=UTC))
        ax_bot.xaxis.set_major_locator(mdates.MinuteLocator(byminute=range(0, 60, 10)))

        if cur == "BTC":
            ax_bot.set_ylim(-0.042, 0.042)
            t_ex = dt.datetime(2026, 11, 25, 7, 35, tzinfo=UTC)
            ax_bot.annotate(
                "07:20-07:50: thin top-of-book\norders on wide put wings\n(45k/50k P, ΔK=3500-5000)",
                xy=(dt.datetime(2026, 11, 25, 7, 45, 30, tzinfo=UTC), 0.031),
                xytext=(dt.datetime(2026, 11, 25, 7, 8, tzinfo=UTC), 0.021),
                fontsize=7.7,
                color="#333333",
                arrowprops={"arrowstyle": "->", "color": "#555555", "lw": 0.9},
                bbox={"boxstyle": "round,pad=0.25", "facecolor": "white", "edgecolor": "#CCCCCC", "alpha": 0.92},
            )
            _ = t_ex
        else:
            ax_bot.set_ylim(-0.020, 0.020)
            ax_bot.text(
                0.02,
                0.86,
                "Near-quantization-floor tracking across entire window",
                transform=ax_bot.transAxes,
                fontsize=8.0,
                color="#222222",
                bbox={"boxstyle": "round,pad=0.22", "facecolor": "white", "edgecolor": "#CCCCCC", "alpha": 0.9},
            )
        ax_bot.legend(loc="lower left", fontsize=7.8, ncol=2)

    fig.suptitle(
        "Independent DVOL Rebuild vs. Deribit Published 1 s Index (2026-11-25 Settlement Window)",
        fontsize=13,
        fontweight="bold",
        y=0.985,
    )
    fig.subplots_adjust(top=0.91, bottom=0.08, left=0.065, right=0.985)
    fig.savefig(OUT_DIR / "fig1_settlement_window_rebuild.png", bbox_inches="tight", pad_inches=0.15)
    plt.close(fig)


def make_fig2(summary: dict) -> None:
    """1x2 panel: A1 EMA parameter identification + recipe-switch ablation comparison."""
    fig, (ax_l, ax_r) = plt.subplots(
        1, 2, figsize=(13.5, 5.5), gridspec_kw={"width_ratios": [1.0, 1.25], "wspace": 0.34}
    )

    # Left panel: A1 EMA sweep (using server-time alignment)
    for cur, color, marker in (("BTC", NAVY, "o"), ("ETH", TEAL, "s")):
        sw = summary["live_2026_11_25"][cur]["ema_sweep"]
        pts_a = [(x["period"], x["t_server"]["rmse"]) for x in sw if x["form"] == "a"]
        xs, ys = zip(*pts_a, strict=True)
        ax_l.plot(xs, ys, color=color, marker=marker, markersize=5.5, linewidth=2.0, label=f"{cur}: form (a) α=2/(N+1)")

        # Mark form (b) and form (c) at N=240
        pt_b = next(x["t_server"]["rmse"] for x in sw if x["form"] == "b" and x["period"] == 240)
        pt_c = next(x["t_server"]["rmse"] for x in sw if x["form"] == "c" and x["period"] == 240)
        ax_l.scatter([240], [pt_b], color=color, marker="^", s=70, zorder=5, edgecolors="white", linewidths=0.7)
        ax_l.scatter([240], [pt_c], color=color, marker="D", s=65, zorder=5, edgecolors="white", linewidths=0.7)

    # Dummy legend entries for (b) and (c) markers
    ax_l.scatter([], [], color="#444444", marker="^", s=60, label="form (b) 240-pt window (N=240)")
    ax_l.scatter([], [], color="#444444", marker="D", s=55, label="form (c) α=1/N (N=240)")

    # Quantization RMSE floor
    q_rmse = 0.01 / math.sqrt(12)
    ax_l.axhline(q_rmse, color=CORAL, linestyle="--", linewidth=1.2, label=f"0.01 rounding floor ({q_rmse:.4f})")
    ax_l.axvline(240, color="#888888", linestyle=":", linewidth=1.0)

    # Annotate form (b) and (c) points cleanly
    btc_b = next(
        x["t_server"]["rmse"]
        for x in summary["live_2026_11_25"]["BTC"]["ema_sweep"]
        if x["form"] == "b" and x["period"] == 240
    )
    eth_b = next(
        x["t_server"]["rmse"]
        for x in summary["live_2026_11_25"]["ETH"]["ema_sweep"]
        if x["form"] == "b" and x["period"] == 240
    )
    btc_c = next(
        x["t_server"]["rmse"]
        for x in summary["live_2026_11_25"]["BTC"]["ema_sweep"]
        if x["form"] == "c" and x["period"] == 240
    )
    eth_c = next(
        x["t_server"]["rmse"]
        for x in summary["live_2026_11_25"]["ETH"]["ema_sweep"]
        if x["form"] == "c" and x["period"] == 240
    )
    ax_l.annotate(
        f"form (b) N=240\n(BTC {btc_b:.4f}, ETH {eth_b:.4f})",
        xy=(240, max(btc_b, eth_b)),
        xytext=(249, max(btc_b, eth_b) + 0.0045),
        fontsize=7.7,
        color="#333333",
        arrowprops={"arrowstyle": "->", "color": "#666666", "lw": 0.8},
    )
    ax_l.annotate(
        f"form (c) N=240\n(BTC {btc_c:.4f}, ETH {eth_c:.4f})",
        xy=(240, max(btc_c, eth_c)),
        xytext=(249, max(btc_c, eth_c) - 0.004),
        fontsize=7.7,
        color="#333333",
        arrowprops={"arrowstyle": "->", "color": "#666666", "lw": 0.8},
    )

    ax_l.set_title("A1: EMA Form & Period Identification (07:00-08:00 UTC)", pad=8)
    ax_l.set_xlabel("EMA Period N (1 s cadence)")
    ax_l.set_ylabel("Settlement-Window RMSE (vol pts)")
    ax_l.set_xlim(173, 308)
    ax_l.set_ylim(0.0, 0.062)
    ax_l.legend(loc="upper left", fontsize=7.9)

    # Right panel: Ablation horizontal grouped bar chart (log x-axis)
    wanted = [
        ("v2023 + server time (creation_timestamp)", "v2023 + server time"),
        ("v2023 baseline (t_req)", "v2023 baseline (t_req)"),
        ("A4: day_count = minutes", "A4: day_count = minutes"),
        ("forward: underlying_price (skip Step 5 parity)", "Fwd: underlying_price"),
        ("EMA_B_240", "A1: EMA form (b), N=240"),
        ("EMA_C_240", "A1: EMA form (c), N=240"),
        ("delta: premium-adjusted (inverse)", "Delta: premium-adjusted"),
        ("price: mark_price only", "Price: mark_price only"),
        ("A3: delta_cutoff = 0.06", "A3: delta cutoff = 0.06"),
        ("A3: delta_cutoff = 0.04", "A3: delta cutoff = 0.04"),
    ]

    def get_rmse(cur: str, key: str) -> float:
        cs = summary["live_2026_11_25"][cur]
        if key == "EMA_B_240":
            return next(x["t_req"]["rmse"] for x in cs["ema_sweep"] if x["form"] == "b" and x["period"] == 240)
        if key == "EMA_C_240":
            return next(x["t_req"]["rmse"] for x in cs["ema_sweep"] if x["form"] == "c" and x["period"] == 240)
        return next(x["rmse"] for x in cs["ablations"] if x["label"] == key)

    labels = [disp for _, disp in wanted]
    btc_vals = [get_rmse("BTC", k) for k, _ in wanted]
    eth_vals = [get_rmse("ETH", k) for k, _ in wanted]

    y = np.arange(len(labels))
    h = 0.36
    ax_r.barh(y - h / 2, btc_vals, height=h, color=NAVY, label="BTC")
    ax_r.barh(y + h / 2, eth_vals, height=h, color=TEAL, label="ETH")
    ax_r.axvline(q_rmse, color=CORAL, linestyle="--", linewidth=1.1, label="0.01 rounding floor")

    ax_r.set_xscale("log")
    ax_r.set_xlim(0.002, 2.6)
    ax_r.set_yticks(y)
    ax_r.set_yticklabels(labels, fontsize=8.6)
    ax_r.invert_yaxis()
    ax_r.set_xlabel("Settlement-Window RMSE (vol pts, log scale)")
    ax_r.set_title("Recipe-Switch & Input Ablation Sensitivity", pad=8)

    for i, (bv, ev) in enumerate(zip(btc_vals, eth_vals, strict=True)):
        ax_r.text(bv * 1.12, i - h / 2, f"{bv:.4f}", va="center", ha="left", fontsize=7.5, color=NAVY)
        ax_r.text(ev * 1.12, i + h / 2, f"{ev:.4f}", va="center", ha="left", fontsize=7.5, color=TEAL)

    ax_r.legend(loc="upper right", fontsize=8.2)
    fig.suptitle(
        "Empirical Identification of Deribit's DVOL Recipe Parameters (2026-11-25)",
        fontsize=12.5,
        fontweight="bold",
        y=0.99,
    )
    fig.subplots_adjust(top=0.88, bottom=0.12, left=0.06, right=0.98)
    fig.savefig(OUT_DIR / "fig2_ema_and_ablation.png", bbox_inches="tight", pad_inches=0.15)
    plt.close(fig)


def make_fig3(summary: dict, series: dict) -> None:
    """1x2 panel: |Residual| empirical CDF vs quantization floor + settlement delivery-price decomposition."""
    fig, (ax_l, ax_r) = plt.subplots(
        1, 2, figsize=(14.4, 5.5), gridspec_kw={"width_ratios": [1.0, 1.15], "wspace": 0.56}
    )

    # Left panel: ECDF of |Reconstructed - Published| on 07:00-08:00 UTC (t_server)
    def abs_resids(cur: str, quiet_only: bool = False) -> np.ndarray:
        ser = series[cur]
        out = []
        for t, em, pv in zip(ser["times_srv"], ser["ema_srv"], ser["pub_srv"], strict=True):
            if pv is None or not (T_SETTLE_0 <= t < T_SETTLE_1):
                continue
            if quiet_only:
                t_20 = T_SETTLE_0 + 1200
                t_50 = T_SETTLE_0 + 3000
                if t_20 <= t < t_50:
                    continue
            out.append(abs(em - pv))
        return np.sort(np.array(out, dtype=float))

    eth_r = abs_resids("ETH")
    btc_q = abs_resids("BTC", quiet_only=True)
    btc_r = abs_resids("BTC")
    for vals, label, color, ls in (
        (eth_r, f"ETH full hour (n={len(eth_r):,})", TEAL, "-"),
        (btc_q, f"BTC quiet windows (07:00-07:20 & 07:50-08:00, n={len(btc_q):,})", SKY, "--"),
        (btc_r, f"BTC full hour (n={len(btc_r):,})", NAVY, "-"),
    ):
        cdf = np.arange(1, len(vals) + 1) / len(vals)
        ax_l.plot(vals, cdf * 100.0, color=color, linestyle=ls, linewidth=2.0, label=label)

    # Theoretical Uniform[0, 0.005] quantization CDF
    qx = np.linspace(0.0, 0.005, 100)
    ax_l.plot(
        qx,
        (qx / 0.005) * 100.0,
        color=CORAL,
        linestyle=":",
        linewidth=2.0,
        label="0.01 quantization limit (U[0, 0.005])",
    )
    ax_l.axvline(0.01, color="#888888", linestyle="--", linewidth=0.9)
    ax_l.annotate(
        "±0.01 vol pt\n(1 published tick)",
        xy=(0.01, 45),
        xytext=(0.0145, 42),
        fontsize=8.1,
        color="#333333",
        arrowprops={"arrowstyle": "->", "color": "#666666", "lw": 0.9},
        bbox={"boxstyle": "round,pad=0.22", "facecolor": "white", "edgecolor": "#CCCCCC", "alpha": 0.9},
    )

    ax_l.set_title("Empirical CDF of |Reconstructed − Published| (Server Time)", pad=8)
    ax_l.set_xlabel("Absolute Tracking Error (vol pts)")
    ax_l.set_ylabel("Share of Settlement-Window Seconds (%)")
    ax_l.set_xlim(0.0, 0.036)
    ax_l.set_ylim(0.0, 103.0)
    ax_l.legend(loc="lower right", fontsize=7.9)

    # Right panel: Settlement delivery-price comparison (2026-11-25 delivery=53.7496 vs 2026-10-28 delivery=37.2970)
    s1125 = summary["settlements_btc"]["2026-11-25"]
    s1028 = summary["settlements_btc"]["2026-10-28"]
    btc_live = summary["live_2026_11_25"]["BTC"]
    d1125 = s1125["delivery_price"]

    items = [
        ("Nov 25: Reconstructed DVOL.Raw (no EMA)", btc_live["raw"]["pred_mean"] - d1125, SKY),
        ("Nov 25: Reconstructed Mark-only EMA(240)", btc_live["ema_mark_seeded"]["pred_mean"] - d1125, SLATE),
        ("Nov 25: Reconstructed EMA(a,240) [t_req]", btc_live["ema_req_seeded"]["pred_mean"] - d1125, NAVY),
        ("Nov 25: Reconstructed EMA(a,240) [t_srv]", btc_live["ema_srv_seeded"]["pred_mean"] - d1125, TEAL),
        ("Nov 25: Pub 1 s [07:00,08:00) skip", s1125["rules"][0]["diff"], CORAL),
        ("Nov 25: Pub 1 s [07:00,08:00) ffill", s1125["rules"][1]["diff"], CORAL),
        ("Nov 25: Pub 4 s [07:00,08:00) skip", s1125["rules"][4]["diff"], AMBER),
        ("Oct 28: Pub 1 s [07:00,08:00) skip", s1028["rules"][0]["diff"], PURPLE),
        ("Oct 28: Pub 4 s [07:00,08:00) skip", s1028["rules"][4]["diff"], PURPLE),
    ]

    y = np.arange(len(items))
    vals = [x[1] for x in items]
    cols = [x[2] for x in items]
    lbls = [x[0] for x in items]

    ax_r.axvspan(-0.005, 0.005, color=TEAL, alpha=0.10, label="±0.005 single-tick rounding")
    ax_r.axvline(0.0, color="#222222", linewidth=1.0)
    ax_r.barh(y, vals, height=0.58, color=cols, alpha=0.88)
    ax_r.set_yticks(y)
    ax_r.set_yticklabels(lbls, fontsize=8.3)
    ax_r.invert_yaxis()
    ax_r.set_xlim(-0.048, 0.052)
    ax_r.set_xlabel("TWAP − Official Deribit Delivery Price (vol pts)")
    ax_r.set_title("Settlement TWAP vs. Published Delivery Price (BTC)", pad=8)

    for i, v in enumerate(vals):
        offset = 0.0012 if v >= 0 else -0.0012
        ha = "left" if v >= 0 else "right"
        ax_r.text(v + offset, i, f"{v:+.4f}", va="center", ha=ha, fontsize=7.9, color="#222222", fontweight="bold")

    ax_r.legend(loc="lower right", fontsize=8.0)

    fig.suptitle(
        "Tracking-Error Distribution & BTC Futures Settlement Delivery-Price Decomposition",
        fontsize=12.5,
        fontweight="bold",
        y=0.99,
    )
    fig.subplots_adjust(top=0.88, bottom=0.12, left=0.06, right=0.98)
    fig.savefig(OUT_DIR / "fig3_residual_and_delivery.png", bbox_inches="tight", pad_inches=0.15)
    plt.close(fig)


def make_fig4(summary: dict) -> None:
    """1x2 panel: full continuous 1 s published DVOL missing-second cadence/outages and 1 s step distribution."""
    fig, (ax_l, ax_r) = plt.subplots(
        1, 2, figsize=(13.5, 4.9), gridspec_kw={"width_ratios": [1.3, 1.0], "wspace": 0.25}
    )

    hb = summary["historical_1s"]["BTC"]
    he = summary["historical_1s"]["ETH"]
    n_days = hb["days"]
    first_day = hb["first_day"]
    last_day = hb["last_day"]
    tot_rows_m = (hb["total_rows"] + he["total_rows"]) / 1e6

    dates = [dt.datetime.strptime(x["date"], "%Y-%m-%d").replace(tzinfo=UTC) for x in hb["daily_missing"]]
    miss_b = [x["missing"] for x in hb["daily_missing"]]
    miss_e = [x["missing"] for x in he["daily_missing"]]
    miss_by_day = {x["date"]: x["missing"] for x in hb["daily_missing"]}

    ax_l.plot(dates, miss_b, color=NAVY, marker="o", markersize=3.2, linewidth=1.25, label="BTC missing s/day")
    ax_l.plot(
        dates, miss_e, color=TEAL, marker="x", markersize=3.6, linewidth=0.95, alpha=0.85, label="ETH missing s/day"
    )
    ax_l.set_yscale("log")
    ax_l.set_ylim(50, 26000)
    norm_lo = min(hb["normal_day_missing"]["min"], he["normal_day_missing"]["min"])
    norm_hi = max(hb["normal_day_missing"]["max"], he["normal_day_missing"]["max"])
    ax_l.axhspan(norm_lo, norm_hi, color=SKY, alpha=0.18, label=f"Normal cadence ({norm_lo}-{norm_hi} s/day)")

    # Annotate retention cut and every >= 60 s outage dynamically
    outage_notes = [("2026-10-21", miss_by_day.get("2026-10-21", 7800), "Oct 21\nretention cut", (14, 4), "left")]
    offsets = [(-8, 18), (0, 14), (10, 16), (-12, 16), (8, 16)]
    for idx, o in enumerate(hb["outages_ge_60s"]):
        dstr = o["date"]
        d_dt = dt.datetime.strptime(dstr, "%Y-%m-%d").replace(tzinfo=UTC)
        lbl = f"{d_dt.strftime('%b %d')}\n{o['missing_s'] / 60:.1f}m outage"
        offs = offsets[idx % len(offsets)]
        outage_notes.append((dstr, miss_by_day.get(dstr, o["missing_s"]), lbl, offs, "center"))
    for dstr, yv, txt, offs, ha in outage_notes:
        dx = dt.datetime.strptime(dstr, "%Y-%m-%d").replace(tzinfo=UTC)
        ax_l.annotate(
            txt,
            xy=(dx, yv),
            xytext=offs,
            textcoords="offset points",
            ha=ha,
            fontsize=7.4,
            color="#333333",
            arrowprops={"arrowstyle": "->", "color": "#555555", "lw": 0.8},
        )

    ax_l.xaxis.set_major_formatter(mdates.DateFormatter("%b %d", tz=UTC))
    ax_l.xaxis.set_major_locator(mdates.DayLocator(interval=9))
    ax_l.set_ylabel("Missing Seconds per UTC Day (log scale)")
    ax_l.set_xlabel("UTC Date (2026)")
    ax_l.set_title(f"Daily Missing Seconds Across {n_days}-Day 1 s Record ({tot_rows_m:.2f}M Rows)", pad=8)
    ax_l.legend(loc="upper right", fontsize=8.0)

    # Right panel: 1-second |delta DVOL| distribution (log y-axis)
    cats = ["0.00", "0.01", "0.02", "0.03", "0.04", ">=0.05"]
    btc_pct = [hb["step_distribution"][c]["pct"] for c in cats]
    eth_pct = [he["step_distribution"][c]["pct"] for c in cats]

    x = np.arange(len(cats))
    w = 0.38
    ax_r.bar(x - w / 2, btc_pct, width=w, color=NAVY, label=f"BTC ({hb['total_rows'] / 1e6:.2f}M rows)")
    ax_r.bar(x + w / 2, eth_pct, width=w, color=TEAL, label=f"ETH ({he['total_rows'] / 1e6:.2f}M rows)")
    ax_r.set_yscale("log")
    ax_r.set_ylim(0.001, 320)
    ax_r.set_xticks(x)
    ax_r.set_xticklabels(cats)
    ax_r.set_xlabel("1-Second |ΔDVOL| Step Size (vol pts)")
    ax_r.set_ylabel("Share of Consecutive Seconds (%, log scale)")
    ax_r.set_title("1-Second Quantization Step Distribution", pad=8)

    for i, (bp, ep) in enumerate(zip(btc_pct, eth_pct, strict=True)):
        fmt = "{:.1f}%" if bp >= 1.0 else "{:.3f}%"
        ax_r.text(i - w / 2, bp * 1.20, fmt.format(bp), ha="center", va="bottom", fontsize=6.8, color=NAVY, rotation=38)
        ax_r.text(i + w / 2, ep * 1.20, fmt.format(ep), ha="center", va="bottom", fontsize=6.8, color=TEAL, rotation=38)

    max_roll = max(hb["roll_0800_jumps"]["max_abs"], he["roll_0800_jumps"]["max_abs"])
    note = (
        f"100% on 0.01 grid ({hb['off_001_grid'] + he['off_001_grid']} off-grid rows)\n"
        f"Single-second drop median interval:\n"
        f"  BTC {hb['inter_gap_s']['median']:.0f} s  |  ETH {he['inter_gap_s']['median']:.0f} s (~15.5 min)\n"
        f"07:59:59 -> 08:00:00 roll jump ({n_days} d):\n"
        f"  Max |Δ| = {max_roll:.2f} vol pts (BTC & ETH)"
    )
    ax_r.text(
        0.97,
        0.95,
        note,
        transform=ax_r.transAxes,
        ha="right",
        va="top",
        fontsize=7.8,
        bbox={"boxstyle": "round,pad=0.32", "facecolor": "white", "edgecolor": "#CCCCCC", "alpha": 0.94},
    )
    ax_r.legend(loc="lower left", fontsize=8.0)

    fig.suptitle(
        f"Published 1 s DVOL Completeness, Cadence, and Microstructure Continuity ({first_day} to {last_day})",
        fontsize=12.5,
        fontweight="bold",
        y=0.99,
    )
    fig.subplots_adjust(top=0.88, bottom=0.13, left=0.06, right=0.98)
    fig.savefig(OUT_DIR / "fig4_53day_1s_diagnostics.png", bbox_inches="tight", pad_inches=0.15)
    plt.close(fig)


def main() -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    summary = json.loads(Path("results/nov25_summary.json").read_text(encoding="utf-8"))
    series = json.loads(Path("tmp/nov25_series.json").read_text(encoding="utf-8"))
    make_fig1(summary, series)
    make_fig2(summary)
    make_fig3(summary, series)
    make_fig4(summary)
    print(f"Generated 4 figures in {OUT_DIR}/")


if __name__ == "__main__":
    main()

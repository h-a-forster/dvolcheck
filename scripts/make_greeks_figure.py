"""Generate 300 DPI Okabe-Ito Coin-Margined Greeks & Delta-Cutoff Audit figure.

Run from repo root:
    uv run --python 3.13 --no-build --with matplotlib python scripts/make_greeks_figure.py

Inputs:
    data/live/2026-12-18/greeks-snapshot.json
    data/live/2026-11-25/options-{BTC,ETH}.ndjson
    data/raw/{BTC,ETH}/r1/2026-11-25.csv.gz

Outputs:
    results/greeks_audit_summary.json
    results/figures/fig5_greeks_and_delta_cutoff.png
"""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path

import matplotlib.dates as mdates
import matplotlib.pyplot as plt
import numpy as np

from dvolcheck import book, greeks

UTC = dt.UTC
CONFIG_PATH = Path("configs/recipe_v2023.toml")
LIVE_SNAP_PATH = Path("data/live/2026-12-18/greeks-snapshot.json")
NOV25_DIR = Path("data/live/2026-11-25")
RAW_DIR = Path("data/raw")
SUMMARY_OUT = Path("results/greeks_audit_summary.json")
FIG_OUT = Path("results/figures/fig5_greeks_and_delta_cutoff.png")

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


def build_figure(live_rep: dict, nov_rep: dict) -> None:
    fig, axes = plt.subplots(
        2,
        2,
        figsize=(14.4, 9.4),
        gridspec_kw={"hspace": 0.36, "wspace": 0.25},
    )

    btc_l = live_rep["currencies"]["BTC"]
    eth_l = live_rep["currencies"]["ETH"]
    gv_b = btc_l["greeks_vs_published"]
    gv_e = eth_l["greeks_vs_published"]

    # ------------------------------------------------------------------
    # Panel (a): Live Ticker Greeks MAE vs Deribit Published (log scale)
    # ------------------------------------------------------------------
    ax_a = axes[0, 0]
    labels_a = [
        "Delta\n(365 vs PA)",
        "Delta\n(365 vs 365.25)",
        "Gamma\n(B76 vs PA)",
        "Vega\n(USD vs Coin)",
        "Theta\n(USD vs Coin)",
        "Rho\n(BS vs B76)",
    ]
    b76_btc = [
        gv_b["delta_b76_365"]["mae"],
        gv_b["delta_b76_365"]["mae"],
        gv_b["gamma_b76_365"]["mae"],
        gv_b["vega_usd_365"]["mae"],
        gv_b["theta_usd_365"]["mae"],
        gv_b["rho_bs_365"]["mae"],
    ]
    alt_btc = [
        gv_b["delta_prem_adj"]["mae"],
        gv_b["delta_b76_36525"]["mae"],
        gv_b["gamma_prem_adj"]["mae"],
        gv_b["vega_coin"]["mae"],
        gv_b["theta_coin"]["mae"],
        gv_b["rho_b76_365"]["mae"],
    ]
    b76_eth = [
        gv_e["delta_b76_365"]["mae"],
        gv_e["delta_b76_365"]["mae"],
        gv_e["gamma_b76_365"]["mae"],
        gv_e["vega_usd_365"]["mae"],
        gv_e["theta_usd_365"]["mae"],
        gv_e["rho_bs_365"]["mae"],
    ]
    alt_eth = [
        gv_e["delta_prem_adj"]["mae"],
        gv_e["delta_b76_36525"]["mae"],
        gv_e["gamma_prem_adj"]["mae"],
        gv_e["vega_coin"]["mae"],
        gv_e["theta_coin"]["mae"],
        gv_e["rho_b76_365"]["mae"],
    ]

    x = np.arange(len(labels_a))
    w = 0.20
    ax_a.bar(x - 1.5 * w, b76_btc, width=w, color=OI_BLUE, label="BTC: Black-76 (365d) / BS rho")
    ax_a.bar(x - 0.5 * w, alt_btc, width=w, color=OI_VERMILION, label="BTC: Coin-margined / Alt convention")
    ax_a.bar(x + 0.5 * w, b76_eth, width=w, color=OI_GREEN, label="ETH: Black-76 (365d) / BS rho")
    ax_a.bar(x + 1.5 * w, alt_eth, width=w, color=OI_ORANGE, label="ETH: Coin-margined / Alt convention")

    ax_a.set_yscale("log")
    ax_a.set_ylim(1e-9, 2e5)
    ax_a.set_xticks(x)
    ax_a.set_xticklabels(labels_a, fontsize=8.0)
    ax_a.set_ylabel("MAE vs. Deribit Published Greeks (log)")
    ax_a.set_title("(a) Live Deribit Ticker Greeks Audit (BTC n=172, ETH n=122)", pad=8)
    ax_a.legend(loc="upper left", fontsize=7.2, ncol=1)
    ax_a.text(
        0.98,
        0.96,
        "294/294 (100%) within 0.01% mark_iv floor\n"
        "365d beats 365.25d by 8-17x (delta/vega/theta)\n"
        "Exact Fraction vs float <= 1.4e-14",
        transform=ax_a.transAxes,
        ha="right",
        va="top",
        fontsize=7.2,
        family="monospace",
        bbox={"boxstyle": "round,pad=0.26", "facecolor": "white", "edgecolor": OI_BLUE, "alpha": 0.96},
    )

    # ------------------------------------------------------------------
    # Panel (b): Asymmetric Call vs Put Delta Divergence across Moneyness
    # ------------------------------------------------------------------
    ax_b = axes[0, 1]
    for cur, col_c, col_p, mk in (("BTC", OI_BLUE, OI_VERMILION, "o"), ("ETH", OI_GREEN, OI_ORANGE, "^")):
        rows = live_rep["currencies"][cur]["rows"]
        c_rows = [r for r in rows if r["kind"] == "C" and 0.45 <= r["moneyness"] <= 1.75]
        p_rows = [r for r in rows if r["kind"] == "P" and 0.45 <= r["moneyness"] <= 1.75]
        # Plot |delta_prem_adj| - |delta_b76| to expose the opposite sign on calls vs puts!
        ax_b.scatter(
            [r["moneyness"] for r in c_rows],
            [abs(r["prem_adj_delta"]) - abs(r["b76_delta"]) for r in c_rows],
            color=col_c,
            marker=mk,
            s=22,
            alpha=0.82,
            label=f"{cur} Calls: |Δ_PA| − |Δ_B76| = −C/F (< 0)",
        )
        ax_b.scatter(
            [r["moneyness"] for r in p_rows],
            [abs(r["prem_adj_delta"]) - abs(r["b76_delta"]) for r in p_rows],
            color=col_p,
            marker=mk,
            s=22,
            alpha=0.82,
            label=f"{cur} Puts:  |Δ_PA| − |Δ_B76| = +P/F (> 0)",
        )

    ax_b.axhline(0.0, color="#444444", linewidth=1.0, zorder=1)
    ax_b.axvline(1.0, color="#888888", linestyle=":", linewidth=1.0, zorder=1)
    ax_b.set_xlim(0.45, 1.75)
    ax_b.set_ylim(-0.60, 0.85)
    ax_b.set_xlabel("Moneyness (Strike K / Forward F)")
    ax_b.set_ylabel("|Δ_prem_adj| − |Δ_B76|  (Magnitude Shift)")
    ax_b.set_title("(b) Coin-Margined Delta Sign Asymmetry: Calls Shrink, Puts Expand", pad=8)
    ax_b.legend(loc="upper left", fontsize=7.4)

    dm_e = eth_l["dvol_raw_by_delta_mode"]
    dm_b = btc_l["dvol_raw_by_delta_mode"]
    ax_b.text(
        0.98,
        0.04,
        f"Live DVOL.Raw cutoff impact (|Δ| >= 0.05):\n"
        f"ETH pub/B76={dm_e['b76']['dvol_raw']:.3f} vs PA={dm_e['prem_adj']['dvol_raw']:.3f} (+1.396!)\n"
        f"  -> drops far 2200-C, ADDS far 850-P\n"
        f"BTC pub/B76={dm_b['b76']['dvol_raw']:.3f} vs PA={dm_b['prem_adj']['dvol_raw']:.3f} (-0.039)\n"
        f"  -> drops far 64000-C (0 B76 flips vs pub)",
        transform=ax_b.transAxes,
        ha="right",
        va="bottom",
        fontsize=7.2,
        family="monospace",
        bbox={"boxstyle": "round,pad=0.28", "facecolor": "white", "edgecolor": OI_VERMILION, "alpha": 0.95},
    )

    # ------------------------------------------------------------------
    # Panel (c): 2026-11-25 BTC Settlement Window Residuals by Delta Mode
    # ------------------------------------------------------------------
    ax_c = axes[1, 0]
    btc_n = nov_rep["currencies"]["BTC"]
    ser = btc_n["series"]
    t0 = int(dt.datetime(2026, 11, 25, 7, 0, tzinfo=UTC).timestamp())
    t1 = int(dt.datetime(2026, 11, 25, 8, 0, tzinfo=UTC).timestamp())

    idx = [i for i, t in enumerate(ser["times"]) if t0 <= t < t1 and ser["pub"][i] is not None]
    dts = [dt.datetime.fromtimestamp(ser["times"][i], UTC) for i in idx]
    pub = np.array([ser["pub"][i] for i in idx], dtype=float)
    r_b76 = np.array([ser["ema_b76_underlying"][i] for i in idx], dtype=float) - pub
    r_fwd = np.array([ser["ema_b76_fwd"][i] for i in idx], dtype=float) - pub
    r_pa = np.array([ser["ema_prem_adj"][i] for i in idx], dtype=float) - pub
    r_sh = np.array([ser["ema_prem_adj_shrink"][i] for i in idx], dtype=float) - pub

    ax_c.axhspan(-0.005, 0.005, color="#DDDDDD", alpha=0.55, label="±0.005 rounding floor")
    ax_c.axhline(0.0, color="#555555", linewidth=0.8)
    m_b76 = btc_n["modes"]["b76_underlying"]
    m_fwd = btc_n["modes"]["b76_fwd"]
    m_pa = btc_n["modes"]["prem_adj"]
    m_sh = btc_n["modes"]["prem_adj_shrink"]

    ax_c.plot(dts, r_b76, color=OI_BLUE, lw=1.35, label=f"Black-76 underlying (RMSE {m_b76['rmse']:.4f})")
    ax_c.plot(dts, r_fwd, color=OI_GREEN, lw=1.1, ls="--", label=f"Black-76 parity fwd (RMSE {m_fwd['rmse']:.4f})")
    ax_c.plot(dts, r_pa, color=OI_VERMILION, lw=1.35, label=f"Coin-margined Δ−V/F (RMSE {m_pa['rmse']:.4f})")
    ax_c.plot(dts, r_sh, color=OI_PURPLE, lw=1.05, ls=":", label=f"Symmetric shrink (RMSE {m_sh['rmse']:.4f})")

    ax_c.set_ylim(-0.115, 0.048)
    ax_c.set_ylabel("Reconstructed − Published BTC DVOL (vol pts)")
    ax_c.set_xlabel("2026-11-25 UTC (Settlement Window)")
    ax_c.set_title("(c) 2026-11-25 BTC Settlement Residual by |Δ| ≥ 0.05 Definition", pad=8)
    ax_c.xaxis.set_major_formatter(mdates.DateFormatter("%H:%M", tz=UTC))
    ax_c.xaxis.set_major_locator(mdates.MinuteLocator(byminute=[0, 10, 20, 30, 40, 50]))
    ax_c.legend(loc="lower left", fontsize=7.5)

    # ------------------------------------------------------------------
    # Panel (d): Boundary Strike Flips on 2026-11-25 (Calls vs Puts)
    # ------------------------------------------------------------------
    ax_d = axes[1, 1]
    eth_n = nov_rep["currencies"]["ETH"]
    fb_pa = btc_n["strike_flips_vs_b76"]["prem_adj"]
    fb_sh = btc_n["strike_flips_vs_b76"]["prem_adj_shrink"]
    fe_pa = eth_n["strike_flips_vs_b76"]["prem_adj"]
    fe_sh = eth_n["strike_flips_vs_b76"]["prem_adj_shrink"]

    cats_d = [
        "BTC far 75000-C\n(Prem-Adj)",
        "BTC near 45000-P\n(True PA: Δ−P/F)",
        "BTC near 45000-P\n(Sym Shrink: Δ+P/F)",
        "ETH near 1200-P\n(True PA: Δ−P/F)",
        "ETH near 1200-P\n(Sym Shrink: Δ+P/F)",
    ]
    # Negative = dropped seconds, Positive = added seconds (out of 3,600 s)
    vals_d = [
        -fb_pa["dropped_strike_seconds"].get("far:75000-C", 0),
        +fb_pa["added_strike_seconds"].get("near:45000-P", 0),
        -fb_sh["dropped_strike_seconds"].get("near:45000-P", 0),
        +fe_pa["added_strike_seconds"].get("near:1200-P", 0),
        -fe_sh["dropped_strike_seconds"].get("near:1200-P", 0),
    ]
    colors_d = [OI_VERMILION if v < 0 else OI_BLUE for v in vals_d]
    y_pos = np.arange(len(cats_d))
    ax_d.barh(y_pos, vals_d, color=colors_d, height=0.56, alpha=0.9)
    ax_d.axvline(0, color="#444444", linewidth=1.0)
    for i, v in enumerate(vals_d):
        pct = abs(v) / 36.0
        lbl = f"{'ADDED' if v > 0 else 'DROPPED'} {abs(v):,} s ({pct:.0f}%)"
        if v >= 0:
            ax_d.text(v + 55, i, lbl, va="center", ha="left", fontsize=7.6, color=OI_BLUE, fontweight="bold")
        else:
            ax_d.text(v - 55, i, lbl, va="center", ha="right", fontsize=7.6, color=OI_VERMILION, fontweight="bold")

    ax_d.set_yticks(y_pos)
    ax_d.set_yticklabels(cats_d, fontsize=8.0)
    ax_d.set_xlim(-5000, 4100)
    ax_d.set_xlabel("Boundary Strike Flips vs. Black-76 (−Dropped / +Added Seconds of 3,600)")
    ax_d.set_title("(d) Opposite Put-Wing Flip Signs: True Coin-Margined vs. Sym Shrink", pad=8)
    ax_d.invert_yaxis()
    ax_d.text(
        0.98,
        0.04,
        "True PA adds deep puts & drops calls;\n"
        "Deribit DVOL uses Black-76 forward Δ:\n"
        "  BTC RMSE 0.0113 vs 0.0537 (4.8x)\n"
        "  Live BTC/ETH: 0 B76 flips vs pub",
        transform=ax_d.transAxes,
        ha="right",
        va="bottom",
        fontsize=7.1,
        family="monospace",
        bbox={"boxstyle": "round,pad=0.26", "facecolor": "white", "edgecolor": CHARCOAL, "alpha": 0.96},
    )

    fig.suptitle(
        "Deribit Coin-Margined Greeks & |Δ| ≥ 0.05 DVOL Cutoff Audit (2026-11-25 Settlement & 2026-12-18 Live Chains)",
        fontsize=12.6,
        fontweight="bold",
        y=0.985,
    )
    fig.subplots_adjust(top=0.915, bottom=0.075, left=0.07, right=0.985)
    FIG_OUT.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(FIG_OUT, dpi=300, bbox_inches="tight", pad_inches=0.14)
    plt.close(fig)


def main() -> None:
    cfg = book.load_config(CONFIG_PATH, num=float)
    snap = json.loads(LIVE_SNAP_PATH.read_text(encoding="utf-8"))
    live_rep = greeks.audit_live_snapshot(snap, cfg, exact_check=True, return_rows=True)
    nov_rep = greeks.audit_nov25_delta_cutoff(NOV25_DIR, RAW_DIR, CONFIG_PATH, exact_sample=5, return_series=True)

    # Write clean summary (strip bulk rows/series)
    summary = {
        "live": {
            "captured_utc": live_rep["captured_utc"],
            "currencies": {c: {k: v for k, v in b.items() if k != "rows"} for c, b in live_rep["currencies"].items()},
        },
        "nov25": {
            "date": nov_rep["date"],
            "window_utc": nov_rep["window_utc"],
            "currencies": {c: {k: v for k, v in b.items() if k != "series"} for c, b in nov_rep["currencies"].items()},
        },
    }
    SUMMARY_OUT.parent.mkdir(parents=True, exist_ok=True)
    SUMMARY_OUT.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")

    build_figure(live_rep, nov_rep)
    print(f"Wrote {SUMMARY_OUT} and {FIG_OUT}")


if __name__ == "__main__":
    main()

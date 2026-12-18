"""Full reproducible empirical analysis for dvolcheck:
1. 2026-11-25 06:55-08:05 UTC live settlement-window DVOL rebuild (BTC and ETH).
2. Exact Fraction vs float cross-check on live snapshots.
3. A1-A5 recipe-switch, EMA, lag, forward, delta, and depth-proxy ablations.
4. Settlement TWAP vs official delivery price for 2026-10-28 (37.297) and 2026-11-25 (53.7496).
5. 53-day continuous 1 s published DVOL quality and continuity diagnostics (2026-10-21..2026-12-12).

Run from repo root:
    uv run --python 3.13 python scripts/analyze_settlement_2026_11_25.py

Outputs:
    results/nov25_summary.json   (compact derived summary tables, committed)
    tmp/nov25_series.json        (full 1 s series for figure generation, gitignored)
"""

from __future__ import annotations

import csv
import datetime as dt
import gzip
import json
import math
import statistics as st
import time
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from dataclasses import asdict
from fractions import Fraction
from pathlib import Path

from dvolcheck import book, recipe, replay

UTC = dt.UTC
CONFIG_PATH = Path("configs/recipe_v2023.toml")
TARGET_EXPIRIES = {"11DEC26", "25DEC26", "29JAN27"}
T_SETTLE_0 = int(dt.datetime(2026, 11, 25, 7, 0, tzinfo=UTC).timestamp())
T_SETTLE_1 = int(dt.datetime(2026, 11, 25, 8, 0, tzinfo=UTC).timestamp())

DELIVERY_PRICES = {
    "2026-10-28": 37.297,
    "2026-11-25": 53.7496,
}


def _cfg_with(base: book.Config, overrides: dict[tuple[str, str], object]) -> book.Config:
    sections = {sec: dict(vals) for sec, vals in base.s.items()}
    for (sec, key), val in overrides.items():
        sections[sec][key] = val
    return book.Config(base.name, base.num, sections)


def _run_variant(
    snaps: list[replay.Snapshot],
    cfg: book.Config,
    pub: dict[int, float],
    *,
    price_mode: str = "tob_pastmark",
    fwd_mode: str = "parity",
    delta_mode: str = "b76_underlying",
    use_server_time: bool = False,
    spread_widen_ticks: int = 0,
    ema_period: int = 240,
    ema_form: str = "a",
    seed_from_pub: bool = True,
):
    times: list[int] = []
    raws: list[float] = []
    kept_total: Counter = Counter()
    for snap in snaps:
        val, _, _, kept = replay.snapshot_dvol_raw(
            snap,
            cfg,
            price_mode=price_mode,
            fwd_mode=fwd_mode,
            delta_mode=delta_mode,
            use_server_time=use_server_time,
            spread_widen_ticks=spread_widen_ticks,
        )
        times.append(snap.t_server_s if use_server_time else snap.t_req_s)
        raws.append(float(val))
        kept_total.update(kept)
    seed = pub.get(times[0]) if (seed_from_pub and ema_form != "b" and times) else None
    em = recipe.ema(raws, period=ema_period, form=ema_form, seed=seed)
    st_eval = replay.tracking_stats(times, em, pub, T_SETTLE_0, T_SETTLE_1)
    return times, raws, em, st_eval, dict(kept_total)


def analyze_live_currency(cur: str) -> tuple[dict, dict]:
    t0 = time.perf_counter()
    cfg_f = book.load_config(CONFIG_PATH, num=float)
    cfg_e = book.load_config(CONFIG_PATH, num=Fraction)

    pub_csv = replay.load_published_csv(Path(f"data/raw/{cur}/r1/2026-11-25.csv.gz"))
    pub_live = replay.load_published_ndjson(Path(f"data/live/2026-11-25/dvol-{cur}.ndjson"))

    # Verify live vs settled CSV agreement on 07:00-08:00 UTC
    live_win = {k: v for k, v in pub_live.items() if T_SETTLE_0 <= k < T_SETTLE_1}
    csv_win = {k: v for k, v in pub_csv.items() if T_SETTLE_0 <= k < T_SETTLE_1}
    live_csv_diffs = sum(1 for k in set(live_win) | set(csv_win) if live_win.get(k) != csv_win.get(k))

    snaps = list(replay.iter_snapshots(Path(f"data/live/2026-11-25/options-{cur}.ndjson"), expiries=TARGET_EXPIRIES))
    cts_lags = [s.t_req_s - s.t_server_s for s in snaps]

    # Exact Fraction vs float cross-check on 5 live snapshots (07:00, 07:15, 07:30, 07:45, 08:00 UTC)
    check_targets = {T_SETTLE_0 + m * 900 for m in range(5)}
    exact_checks = []
    for snap in snaps:
        if snap.t_req_s in check_targets:
            v_ex, n1_ex, n2_ex, _ = replay.snapshot_dvol_raw(snap, cfg_e)
            v_fl, n1_fl, n2_fl, _ = replay.snapshot_dvol_raw(snap, cfg_f)
            exact_checks.append(
                {
                    "utc": dt.datetime.fromtimestamp(snap.t_req_s, UTC).strftime("%H:%M:%S"),
                    "exact": f"{v_ex:.12f}",
                    "float": float(v_fl),
                    "abs_diff": abs(float(v_ex) - float(v_fl)),
                    "cutoffs_match": (int(n1_ex.cutoff), int(n2_ex.cutoff)) == (int(n1_fl.cutoff), int(n2_fl.cutoff)),
                    "strikes_near": len(n1_fl.prices),
                    "strikes_far": len(n2_fl.prices),
                }
            )
            check_targets.remove(snap.t_req_s)

    # Baseline (t_req) and server-time (t_server) full diagnostics
    times_req: list[int] = []
    times_srv: list[int] = []
    raw_req: list[float] = []
    raw_srv: list[float] = []
    raw_mark: list[float] = []
    fwd_near: list[float] = []
    fwd_far: list[float] = []
    up_far: list[float] = []
    n_strikes_near: list[int] = []
    n_strikes_far: list[int] = []
    kept_baseline: Counter = Counter()
    all_sources_baseline: Counter = Counter()

    # For BTC microstructure check: track mid - mark on 45000 P and 50000 P (25DEC26)
    wing_diag = []
    exp_25dec = int(dt.datetime(2026, 12, 25, 8, tzinfo=UTC).timestamp())

    for snap in snaps:
        v_r, r1, r2, kept = replay.snapshot_dvol_raw(snap, cfg_f)
        v_s, _, _, _ = replay.snapshot_dvol_raw(snap, cfg_f, use_server_time=True)
        v_m, _, _, _ = replay.snapshot_dvol_raw(snap, cfg_f, price_mode="mark_only")
        times_req.append(snap.t_req_s)
        times_srv.append(snap.t_server_s)
        raw_req.append(float(v_r))
        raw_srv.append(float(v_s))
        raw_mark.append(float(v_m))
        fwd_near.append(float(r1.forward))
        fwd_far.append(float(r2.forward))
        up_far.append(float(snap.underlyings[r2.expiry]))
        n_strikes_near.append(len(r1.prices))
        n_strikes_far.append(len(r2.prices))
        kept_baseline.update(kept)
        all_sources_baseline.update(r1.sources)
        all_sources_baseline.update(r2.sources)

        if cur == "BTC" and exp_25dec in snap.chains:
            w = {}
            for r in snap.chains[exp_25dec]:
                if r.kind == "P" and r.strike in (45000, 50000) and r.bid is not None and r.ask is not None:
                    w[str(r.strike)] = round((r.bid + r.ask) / 2.0 - r.mark, 6)
            wing_diag.append(w)

    seed_req = pub_csv.get(times_req[0])
    seed_srv = pub_csv.get(times_srv[0])
    ema_req_seeded = recipe.ema(raw_req, period=240, form="a", seed=seed_req)
    ema_req_unseeded = recipe.ema(raw_req, period=240, form="a", seed=None)
    ema_srv_seeded = recipe.ema(raw_srv, period=240, form="a", seed=seed_srv)
    ema_mark_seeded = recipe.ema(raw_mark, period=240, form="a", seed=seed_req)

    # Raw & baseline stats
    raw_stats = asdict(replay.tracking_stats(times_req, raw_req, pub_csv, T_SETTLE_0, T_SETTLE_1))
    ema_req_stats = asdict(replay.tracking_stats(times_req, ema_req_seeded, pub_csv, T_SETTLE_0, T_SETTLE_1))
    ema_req_unseeded_stats = asdict(replay.tracking_stats(times_req, ema_req_unseeded, pub_csv, T_SETTLE_0, T_SETTLE_1))
    ema_srv_stats = asdict(replay.tracking_stats(times_srv, ema_srv_seeded, pub_csv, T_SETTLE_0, T_SETTLE_1))
    ema_mark_stats = asdict(replay.tracking_stats(times_req, ema_mark_seeded, pub_csv, T_SETTLE_0, T_SETTLE_1))

    # Lag sweep (-4 .. +5 s) on t_req baseline
    lag_sweep = []
    for lag in range(-4, 6):
        s = replay.tracking_stats(times_req, ema_req_seeded, pub_csv, T_SETTLE_0, T_SETTLE_1, lag_s=lag)
        lag_sweep.append({"lag_s": lag, **asdict(s)})

    # A1 EMA form & period sweep on BOTH t_req and t_server
    ema_sweep = []
    for form, periods in (("a", (180, 210, 225, 235, 240, 245, 255, 270, 300)), ("b", (120, 240)), ("c", (120, 240))):
        for p in periods:
            em_r = recipe.ema(raw_req, period=p, form=form, seed=None if form == "b" else seed_req)
            em_s = recipe.ema(raw_srv, period=p, form=form, seed=None if form == "b" else seed_srv)
            st_r = replay.tracking_stats(times_req, em_r, pub_csv, T_SETTLE_0, T_SETTLE_1)
            st_s = replay.tracking_stats(times_srv, em_s, pub_csv, T_SETTLE_0, T_SETTLE_1)
            ema_sweep.append(
                {
                    "form": form,
                    "period": p,
                    "t_req": asdict(st_r),
                    "t_server": asdict(st_s),
                }
            )

    # EMA on variance (vs EMA on DVOL.Raw)
    v30_req = [(x / 100.0) ** 2 for x in raw_req]
    em_var = [100.0 * math.sqrt(v) for v in recipe.ema(v30_req, period=240, form="a", seed=(seed_req / 100.0) ** 2)]
    ema_var_stats = asdict(replay.tracking_stats(times_req, em_var, pub_csv, T_SETTLE_0, T_SETTLE_1))

    # Recipe switch & input ablation table (reuse the 3 already-computed baseline/server/mark runs)
    ablations = [
        {"label": "v2023 baseline (t_req)", **ema_req_stats, "kept_sources": dict(kept_baseline)},
        {"label": "v2023 + server time (creation_timestamp)", **ema_srv_stats, "kept_sources": dict(kept_baseline)},
    ]
    ablation_specs = [
        ("price: top-of-book -> current mark (no past_mark)", cfg_f, {"price_mode": "tob_mark"}),
        ("price: top-of-book unfiltered (no is_wide)", cfg_f, {"price_mode": "tob_nowide"}),
        ("price: mark_price only", None, None),
        ("depth proxy: +1 tick spread widening", cfg_f, {"spread_widen_ticks": 1}),
        ("depth proxy: +2 ticks spread widening", cfg_f, {"spread_widen_ticks": 2}),
        ("forward: underlying_price (skip Step 5 parity)", cfg_f, {"fwd_mode": "underlying"}),
        ("delta: Black-76 using parity forward", cfg_f, {"delta_mode": "b76_fwd"}),
        ("delta: premium-adjusted (inverse)", cfg_f, {"delta_mode": "prem_adj"}),
        ("delta: symmetric magnitude shrink", cfg_f, {"delta_mode": "prem_adj_shrink"}),
        ("A3: delta_cutoff <= 0.05 (inclusive)", _cfg_with(cfg_f, {("strikes", "delta_inclusive"): True}), {}),
        ("A3: delta_cutoff = 0.04", _cfg_with(cfg_f, {("strikes", "delta_cutoff"): 0.04}), {}),
        ("A3: delta_cutoff = 0.06", _cfg_with(cfg_f, {("strikes", "delta_cutoff"): 0.06}), {}),
        ("A3: delta_cutoff = 0.00 (no cut)", _cfg_with(cfg_f, {("strikes", "delta_cutoff"): 0.0}), {}),
        ("A4: day_count = minutes", _cfg_with(cfg_f, {("time", "day_count"): "minutes"}), {}),
        ("A5: near_inclusive = false", _cfg_with(cfg_f, {("expiries", "near_inclusive"): False}), {}),
    ]
    for label, c_use, kw in ablation_specs:
        if c_use is None:
            ablations.append({"label": label, **ema_mark_stats, "kept_sources": {"mark": sum(kept_baseline.values())}})
            continue
        _, _, _, st_a, kept_a = _run_variant(snaps, c_use, pub_csv, **kw)
        ablations.append({"label": label, **asdict(st_a), "kept_sources": kept_a})

    # 10-minute block residual profile (both t_req and t_server)
    blocks_spec = [
        ("06:55-07:00", T_SETTLE_0 - 300, T_SETTLE_0),
        ("07:00-07:10", T_SETTLE_0, T_SETTLE_0 + 600),
        ("07:10-07:20", T_SETTLE_0 + 600, T_SETTLE_0 + 1200),
        ("07:20-07:30", T_SETTLE_0 + 1200, T_SETTLE_0 + 1800),
        ("07:30-07:40", T_SETTLE_0 + 1800, T_SETTLE_0 + 2400),
        ("07:40-07:50", T_SETTLE_0 + 2400, T_SETTLE_0 + 3000),
        ("07:50-08:00", T_SETTLE_0 + 3000, T_SETTLE_1),
        ("08:00-08:05", T_SETTLE_1, T_SETTLE_1 + 300),
    ]
    time_blocks = []
    for label, b0, b1 in blocks_spec:
        sr = replay.tracking_stats(times_req, ema_req_seeded, pub_csv, b0, b1)
        ss = replay.tracking_stats(times_srv, ema_srv_seeded, pub_csv, b0, b1)
        time_blocks.append({"block": label, "t_req": asdict(sr), "t_server": asdict(ss)})

    summary = {
        "currency": cur,
        "elapsed_s": round(time.perf_counter() - t0, 2),
        "n_snapshots": len(snaps),
        "live_vs_csv_settlement_rows": {"live": len(live_win), "csv": len(csv_win), "diffs": live_csv_diffs},
        "server_time_lag_s": {
            "min": min(cts_lags),
            "median": st.median(cts_lags),
            "max": max(cts_lags),
        },
        "kept_sources_baseline": dict(kept_baseline),
        "all_sources_baseline": dict(all_sources_baseline),
        "strikes_near": {"min": min(n_strikes_near), "median": st.median(n_strikes_near), "max": max(n_strikes_near)},
        "strikes_far": {"min": min(n_strikes_far), "median": st.median(n_strikes_far), "max": max(n_strikes_far)},
        "exact_vs_float_checks": exact_checks,
        "raw": raw_stats,
        "ema_req_seeded": ema_req_stats,
        "ema_req_unseeded": ema_req_unseeded_stats,
        "ema_srv_seeded": ema_srv_stats,
        "ema_mark_seeded": ema_mark_stats,
        "ema_on_variance": ema_var_stats,
        "lag_sweep": lag_sweep,
        "ema_sweep": ema_sweep,
        "ablations": ablations,
        "time_blocks": time_blocks,
    }

    series = {
        "times_req": times_req,
        "times_srv": times_srv,
        "pub_req": [pub_csv.get(t) for t in times_req],
        "pub_srv": [pub_csv.get(t) for t in times_srv],
        "raw_req": [round(x, 6) for x in raw_req],
        "ema_req": [round(x, 6) for x in ema_req_seeded],
        "ema_srv": [round(x, 6) for x in ema_srv_seeded],
        "ema_mark": [round(x, 6) for x in ema_mark_seeded],
        "up_far": [round(x, 2) for x in up_far],
        "n_strikes_far": n_strikes_far,
    }
    if cur == "BTC":
        series["wing_mid_minus_mark"] = wing_diag

    print(
        f"[{cur}] done in {summary['elapsed_s']:.1f}s | "
        f"t_req RMSE={ema_req_stats['rmse']:.5f} MAE={ema_req_stats['mae']:.5f} | "
        f"t_srv RMSE={ema_srv_stats['rmse']:.5f} MAE={ema_srv_stats['mae']:.5f} "
        f"within_0.01={100 * ema_srv_stats['within_01']:.1f}%",
        flush=True,
    )
    return summary, series


def analyze_historical_1s() -> dict:
    out = {}
    for cur in ("BTC", "ETH"):
        files = sorted(Path(f"data/raw/{cur}/r1").glob("*.csv.gz"))
        total_rows = 0
        non_flat = 0
        off_grid = 0
        gap_lengths: Counter = Counter()
        inter_gap: list[int] = []
        outages = []
        step_counts: Counter = Counter()
        roll_jumps = []
        daily_missing = []

        prev_ts = None
        prev_val = None
        last_gap_ts = None

        for fp in files:
            day = fp.name.removesuffix(".csv.gz")
            y, m, d = (int(v) for v in day.split("-"))
            day_start = int(dt.datetime(y, m, d, tzinfo=UTC).timestamp() * 1000)
            t_before = day_start + (7 * 3600 + 59 * 60 + 59) * 1000
            t_after = day_start + 8 * 3600 * 1000
            v_before = v_after = None
            day_rows = 0
            with gzip.open(fp, "rt", encoding="utf-8") as f:
                r = csv.reader(f)
                next(r)
                for row in r:
                    ts = int(row[0])
                    o, h, lo, c = float(row[1]), float(row[2]), float(row[3]), float(row[4])
                    total_rows += 1
                    day_rows += 1
                    if not (o == h == lo == c):
                        non_flat += 1
                    if abs(c * 100 - round(c * 100)) > 1e-6:
                        off_grid += 1
                    if prev_ts is not None:
                        dt_s = (ts - prev_ts) // 1000
                        if dt_s > 1:
                            miss = dt_s - 1
                            gap_lengths[miss] += 1
                            if miss >= 60:
                                outages.append(
                                    {
                                        "date": day,
                                        "start_utc": dt.datetime.fromtimestamp((prev_ts + 1000) / 1000, UTC).strftime(
                                            "%Y-%m-%d %H:%M:%S"
                                        ),
                                        "end_utc": dt.datetime.fromtimestamp((ts - 1000) / 1000, UTC).strftime(
                                            "%H:%M:%S"
                                        ),
                                        "missing_s": miss,
                                    }
                                )
                            elif miss <= 5:
                                if last_gap_ts is not None:
                                    iv = (ts - last_gap_ts) // 1000
                                    if 100 <= iv <= 3600:
                                        inter_gap.append(iv)
                                last_gap_ts = ts
                        else:
                            step_counts[min(round(abs(c - prev_val) * 100), 5)] += 1
                    if ts == t_before:
                        v_before = c
                    elif ts == t_after:
                        v_after = c
                    prev_ts = ts
                    prev_val = c
            daily_missing.append({"date": day, "rows": day_rows, "missing": 86400 - day_rows})
            if v_before is not None and v_after is not None:
                roll_jumps.append(
                    {"date": day, "before": v_before, "after": v_after, "diff": round(v_after - v_before, 4)}
                )

        normal = [x["missing"] for x in daily_missing if x["date"] != "2026-10-21" and x["missing"] < 500]
        s_iv = sorted(inter_gap)
        n_iv = len(s_iv)
        tot_steps = sum(step_counts.values())
        out[cur] = {
            "days": len(files),
            "first_day": files[0].name.removesuffix(".csv.gz"),
            "last_day": files[-1].name.removesuffix(".csv.gz"),
            "total_rows": total_rows,
            "non_flat_ohlc": non_flat,
            "off_001_grid": off_grid,
            "normal_day_missing": {
                "n_days": len(normal),
                "min": min(normal),
                "median": st.median(normal),
                "max": max(normal),
            },
            "single_second_gaps": gap_lengths[1],
            "inter_gap_s": {
                "n": n_iv,
                "p10": s_iv[int(0.10 * (n_iv - 1))],
                "median": st.median(s_iv),
                "p90": s_iv[int(0.90 * (n_iv - 1))],
            },
            "outages_ge_60s": outages,
            "step_distribution": {
                (f">={k * 0.01:.2f}" if k == 5 else f"{k * 0.01:.2f}"): {
                    "count": step_counts[k],
                    "pct": round(100.0 * step_counts[k] / tot_steps, 4),
                }
                for k in sorted(step_counts)
            },
            "roll_0800_jumps": {
                "n_days": len(roll_jumps),
                "nonzero": sum(1 for x in roll_jumps if x["diff"] != 0),
                "max_abs": max(abs(x["diff"]) for x in roll_jumps),
            },
            "daily_missing": daily_missing,
        }
    return out


def main() -> None:
    t_all = time.perf_counter()
    # Settlement TWAP checks for both BTC settlement dates
    settlements = {}
    for date_str, delivery in DELIVERY_PRICES.items():
        pub = replay.load_published_csv(Path(f"data/raw/BTC/r1/{date_str}.csv.gz"))
        y, m, d = (int(v) for v in date_str.split("-"))
        missing, rows = replay.settlement_twaps(pub, dt.date(y, m, d), delivery)
        settlements[date_str] = {"delivery_price": delivery, "missing_utc": missing, "rules": rows}

    # Run BTC and ETH live analyses in 2 worker processes (<= 4 workers limit)
    with ProcessPoolExecutor(max_workers=2) as ex:
        f_btc = ex.submit(analyze_live_currency, "BTC")
        f_eth = ex.submit(analyze_live_currency, "ETH")
        btc_sum, btc_ser = f_btc.result()
        eth_sum, eth_ser = f_eth.result()

    hist = analyze_historical_1s()

    summary_doc = {
        "generated_utc": dt.datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "config": CONFIG_PATH.as_posix(),
        "settlements_btc": settlements,
        "live_2026_11_25": {"BTC": btc_sum, "ETH": eth_sum},
        "historical_1s": hist,
    }
    Path("results").mkdir(parents=True, exist_ok=True)
    Path("tmp").mkdir(parents=True, exist_ok=True)
    Path("results/nov25_summary.json").write_text(json.dumps(summary_doc, indent=2) + "\n", encoding="utf-8")
    Path("tmp/nov25_series.json").write_text(
        json.dumps({"BTC": btc_ser, "ETH": eth_ser, "historical_1s": hist}, separators=(",", ":")),
        encoding="utf-8",
    )
    print(
        f"All empirical analyses finished in {time.perf_counter() - t_all:.1f}s -> results/nov25_summary.json",
        flush=True,
    )


if __name__ == "__main__":
    main()

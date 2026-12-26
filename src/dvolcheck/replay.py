"""Replay Deribit's DVOL recipe on recorded live REST snapshots and compute tracking-error statistics.

Reads `options-<CUR>.ndjson` written by `dvolcheck record-live` (top-of-book bid/ask, mark price,
mark IV, underlying forward) together with published 1 s DVOL (`data/raw/<CUR>/r1/<DATE>.csv.gz` or
`dvol-<CUR>.ndjson`), builds `book.Quote` chains using a rolling 60-90 s mark history, evaluates
`book.dvol_raw` (on either the fast float path or the exact Fraction reference path) and `recipe.ema`,
and compares against published 1 s DVOL and futures delivery prices.
"""

from __future__ import annotations

import csv
import datetime as dt
import gzip
import math
import statistics as st
from collections import Counter, deque
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import NamedTuple

from . import black, book, live, recipe

UTC = dt.UTC


def parse_instrument(name: str) -> tuple[str, int, int, str]:
    """`BTC-25DEC26-100000-C` -> ('BTC', expiry_epoch_s, 100000, 'C')."""
    parts = name.split("-")
    if len(parts) != 4 or parts[3] not in ("C", "P"):
        raise ValueError(f"unparseable option instrument {name!r}")
    exp = int(live.expiry_of(name).timestamp())
    return parts[0], exp, int(parts[2]), parts[3]


def load_published_csv(path: Path | str) -> dict[int, float]:
    """Load `data/raw/<CUR>/r1/<DATE>.csv.gz` into `{epoch_s: close}`."""
    out: dict[int, float] = {}
    with gzip.open(path, "rt", encoding="utf-8") as f:
        r = csv.reader(f)
        next(r, None)
        for row in r:
            if row and row[0].isdigit():
                out[int(row[0]) // 1000] = float(row[4])
    return out


def load_published_ndjson(path: Path | str) -> dict[int, float]:
    """Load `dvol-<CUR>.ndjson` into `{epoch_s: close}` (deduped by timestamp)."""
    out: dict[int, float] = {}
    for obj in live.iter_ndjson(path, required_keys=("data",)):
        for row in obj.get("data", ()):
            out[int(row[0]) // 1000] = float(row[4])
    return out


class OptionRow(NamedTuple):
    name: str
    strike: int
    kind: str
    bid: float | None
    ask: float | None
    mark: float
    mark_iv: float  # decimal sigma, e.g. 0.5043
    underlying_price: float
    past_mark: float | None


class Snapshot(NamedTuple):
    t_req_s: int
    t_server_s: int
    chains: dict[int, list[OptionRow]]
    underlyings: dict[int, float]


def iter_snapshots(
    path: Path | str,
    *,
    expiries: set[str] | None = None,
    mark_delay: tuple[int, int] = (60, 90),
) -> Iterator[Snapshot]:
    """Stream `options-<CUR>.ndjson`, attaching the latest mark within `mark_delay` seconds."""
    lo_delay, hi_delay = mark_delay
    mark_hist: dict[str, deque[tuple[int, float]]] = {}
    exp_cache: dict[str, int] = {}

    for obj in live.iter_ndjson(path, required_keys=("t_req_ms", "rows")):
        now_s = int(obj["t_req_ms"]) // 1000
        chains: dict[int, list[OptionRow]] = {}
        underlyings: dict[int, float] = {}
        cts_vals: list[int] = []

        for row in obj["rows"]:
            name, bid, ask, mark, iv, up, _uidx, _ir, cts = row
            parts = name.split("-")
            if len(parts) != 4 or parts[3] not in ("C", "P"):
                continue
            exp_str = parts[1]
            if expiries is not None and exp_str not in expiries:
                continue
            exp = exp_cache.get(exp_str)
            if exp is None:
                exp = int(live.expiry_of(name).timestamp())
                exp_cache[exp_str] = exp
            if mark is None or iv is None or up is None or iv <= 0 or up <= 0:
                continue
            mark_f = float(mark)
            up_f = float(up)
            iv_f = float(iv) / 100.0
            h = mark_hist.setdefault(name, deque())
            h.append((now_s, mark_f))
            while h and now_s - h[0][0] > hi_delay + 5:
                h.popleft()
            past_m = None
            for ts, mv in reversed(h):
                dt_s = now_s - ts
                if lo_delay <= dt_s <= hi_delay:
                    past_m = mv
                    break
                if dt_s > hi_delay:
                    break
            chains.setdefault(exp, []).append(
                OptionRow(
                    name=name,
                    strike=int(parts[2]),
                    kind=parts[3],
                    bid=None if bid is None else float(bid),
                    ask=None if ask is None else float(ask),
                    mark=mark_f,
                    mark_iv=iv_f,
                    underlying_price=up_f,
                    past_mark=past_m,
                )
            )
            underlyings[exp] = up_f
            if cts is not None:
                cts_vals.append(int(cts))

        t_server_s = int(st.median(cts_vals)) // 1000 if cts_vals else now_s
        yield Snapshot(now_s, t_server_s, chains, underlyings)


def _num_val(x: float | int, num: type):
    return Fraction(str(x)) if num is Fraction else float(x)


def _widen_quote(bid: float, ask: float, ticks: int) -> tuple[float, float]:
    tick_b = 0.0001 if bid < 0.005 else 0.0005
    tick_a = 0.0001 if ask < 0.005 else 0.0005
    return max(0.0, round(bid - ticks * tick_b, 4)), round(ask + ticks * tick_a, 4)


def _kept_sources(
    prices: Sequence[tuple[object, object]],
    cutoff,
    src_map: Mapping[tuple[object, str], str],
) -> Counter:
    out: Counter = Counter()
    for k, _ in prices:
        if k < cutoff:
            out[src_map[(k, "P")]] += 1
        elif k > cutoff:
            out[src_map[(k, "C")]] += 1
        else:
            for kd in ("C", "P"):
                if (k, kd) in src_map:
                    out[src_map[(k, kd)]] += 1
    return out


def snapshot_dvol_raw(
    snap: Snapshot,
    cfg: book.Config,
    *,
    price_mode: str = "tob_pastmark",
    fwd_mode: str = "parity",
    delta_mode: str = "b76_underlying",
    use_server_time: bool = False,
    spread_widen_ticks: int = 0,
):
    """Evaluate DVOL.Raw for one live snapshot through `book` / `recipe`.

    Supports both `cfg.num is float` (fast path) and `cfg.num is Fraction` (exact reference path).
    Returns `(dvol_raw_value, near_result, far_result, kept_sources)`.
    """
    if price_mode not in ("tob_pastmark", "tob_mark", "mark_only", "tob_nowide"):
        raise ValueError(f"unknown price_mode {price_mode!r}")
    if fwd_mode not in ("parity", "underlying"):
        raise ValueError(f"unknown fwd_mode {fwd_mode!r}")
    if delta_mode not in ("b76_underlying", "b76_fwd", "prem_adj", "prem_adj_shrink"):
        raise ValueError(f"unknown delta_mode {delta_mode!r}")

    num = cfg.num
    now_s = snap.t_server_s if use_server_time else snap.t_req_s
    ex = cfg.s["expiries"]
    near, far = recipe.select_expiries(
        now_s,
        snap.chains,
        horizon=ex["horizon_days"] * 86400,
        min_age=ex["min_listed_seconds"],
        near_inclusive=ex["near_inclusive"],
    )
    if near is None or far is None:
        raise recipe.RecipeError(f"need a near and a far expiry, got {near}, {far}")

    vol = cfg.s["depth"]["volume"]
    ip = cfg.s["instrument_price"]
    sp = cfg.s["spread"]
    st_cfg = cfg.s["strikes"]
    day_count = cfg.s["time"]["day_count"]
    dk = cfg.depth_kwargs()

    # Fast exact-equivalence path: delegate directly to book.dvol_raw when using standard recipe modes.
    if (
        price_mode in ("tob_pastmark", "tob_mark", "mark_only")
        and fwd_mode == "parity"
        and delta_mode == "b76_underlying"
    ):
        chains_q: dict[int, list[book.Quote]] = {}
        src_maps: dict[int, dict[tuple[object, str], str]] = {}
        fallbacks = {e: _num_val(snap.underlyings[e], num) for e in (near, far)}
        for exp in (near, far):
            t_yr = num(recipe.year_fraction(exp - now_s, day_count=day_count))
            qs = []
            smap: dict[tuple[object, str], str] = {}
            for r in snap.chains[exp]:
                k = Fraction(r.strike) if num is Fraction else float(r.strike)
                up = _num_val(r.underlying_price, num)
                iv = _num_val(r.mark_iv, num)
                mk = _num_val(r.mark, num)
                d = black.delta(up, k, iv, t_yr, r.kind)
                if price_mode == "mark_only":
                    bids: dict = {}
                    asks: dict = {}
                    marks: tuple = ()
                    smap[(k, r.kind)] = "mark"
                else:
                    b_raw, a_raw = r.bid, r.ask
                    if spread_widen_ticks and b_raw is not None and a_raw is not None:
                        b_raw, a_raw = _widen_quote(b_raw, a_raw, spread_widen_ticks)
                    bids = {_num_val(b_raw, num): vol} if b_raw is not None else {}
                    asks = {_num_val(a_raw, num): vol} if a_raw is not None else {}
                    marks = (
                        ((now_s - ip["mark_delay_seconds"][0], _num_val(r.past_mark, num)),)
                        if (price_mode == "tob_pastmark" and r.past_mark is not None)
                        else ()
                    )
                    if (
                        b_raw is not None
                        and a_raw is not None
                        and b_raw <= a_raw
                        and not recipe.is_wide(_num_val(b_raw, num), _num_val(a_raw, num), **sp)
                    ):
                        smap[(k, r.kind)] = "mid"
                    elif marks:
                        smap[(k, r.kind)] = "past_mark"
                    else:
                        smap[(k, r.kind)] = "mark"
                qs.append(book.Quote(k, r.kind, bids, asks, d, mk, (), marks))
            chains_q[exp] = qs
            src_maps[exp] = smap
        val, r1, r2 = book.dvol_raw(now_s, chains_q, cfg, fallbacks=fallbacks)
        kept = _kept_sources(r1.prices, r1.cutoff, src_maps[near])
        kept.update(_kept_sources(r2.prices, r2.cutoff, src_maps[far]))
        return val, r1, r2, kept

    # General sensitivity path (supports tob_nowide, fwd_mode="underlying", delta_mode="b76_fwd" / "prem_adj")
    results: list[book.ExpiryResult] = []
    kept_total: Counter = Counter()
    for exp in (near, far):
        t_yr = num(recipe.year_fraction(exp - now_s, day_count=day_count))
        mids: dict = {}
        rows_p = []
        sources: Counter = Counter()
        for r in snap.chains[exp]:
            k = Fraction(r.strike) if num is Fraction else float(r.strike)
            mk = _num_val(r.mark, num)
            up = _num_val(r.underlying_price, num)
            iv = _num_val(r.mark_iv, num)
            b_raw, a_raw = r.bid, r.ask
            if spread_widen_ticks and b_raw is not None and a_raw is not None:
                b_raw, a_raw = _widen_quote(b_raw, a_raw, spread_widen_ticks)
            if price_mode == "mark_only":
                mid = None
                price, src = mk, "mark"
            elif price_mode == "tob_nowide":
                if b_raw is not None and a_raw is not None:
                    if isinstance(b_raw, bool) or isinstance(a_raw, bool):
                        raise recipe.RecipeError(f"boolean book price ({b_raw!r}, {a_raw!r})")
                    if (isinstance(b_raw, float) and not math.isfinite(b_raw)) or (
                        isinstance(a_raw, float) and not math.isfinite(a_raw)
                    ):
                        raise recipe.RecipeError(f"non-finite book price ({b_raw!r}, {a_raw!r})")
                    bv, av = _num_val(b_raw, num), _num_val(a_raw, num)
                    if bv < 0 or av < 0:
                        raise recipe.RecipeError(f"negative book price ({bv}, {av})")
                    if bv <= av:
                        mid = (bv + av) / 2
                        price, src = mid, "mid"
                    else:
                        mid = None
                        price, src = mk, "mark"
                else:
                    mid = None
                    price, src = mk, "mark"
            else:
                if b_raw is not None and a_raw is not None:
                    if isinstance(b_raw, bool) or isinstance(a_raw, bool):
                        raise recipe.RecipeError(f"boolean book price ({b_raw!r}, {a_raw!r})")
                    if (isinstance(b_raw, float) and not math.isfinite(b_raw)) or (
                        isinstance(a_raw, float) and not math.isfinite(a_raw)
                    ):
                        raise recipe.RecipeError(f"non-finite book price ({b_raw!r}, {a_raw!r})")
                    bv, av = _num_val(b_raw, num), _num_val(a_raw, num)
                    if bv < 0 or av < 0:
                        raise recipe.RecipeError(f"negative book price ({bv}, {av})")
                    mid = None if (bv > av or recipe.is_wide(bv, av, **sp)) else (bv + av) / 2
                else:
                    mid = None
                marks = (
                    ((now_s - ip["mark_delay_seconds"][0], _num_val(r.past_mark, num)),)
                    if (price_mode == "tob_pastmark" and r.past_mark is not None)
                    else ()
                )
                price, src = recipe.instrument_price(
                    now_s,
                    mid=mid,
                    marks=marks,
                    current_mark=mk,
                    trade_window=ip["trade_window_seconds"],
                    mark_delay=ip["mark_delay_seconds"],
                )
            sources[src] += 1
            pair = mids.setdefault(k, [None, None])
            pair[r.kind == "P"] = mid
            rows_p.append((k, r.kind, price, src, mk, iv, up))

        fb = _num_val(snap.underlyings[exp], num)
        if fwd_mode == "underlying":
            fwd = fb
        else:
            fwd = recipe.forward(
                {k: tuple(v) for k, v in mids.items()},
                min_full_strikes=cfg.s["forward"]["min_full_strikes"],
                fallback=fb,
            )

        options: dict = {}
        src_map: dict = {}
        for k, kind, price, src, _mk, iv, up in rows_p:
            f_delta = fwd if delta_mode == "b76_fwd" else up
            d = black.delta(f_delta, k, iv, t_yr, kind)
            if delta_mode == "prem_adj":
                d = d - black.price(f_delta, k, iv, t_yr, kind)
            elif delta_mode == "prem_adj_shrink":
                opt_p = black.price(f_delta, k, iv, t_yr, kind)
                d = d - opt_p if kind == "C" else d + opt_p
            options.setdefault(k, {})[kind] = (price, d)
            src_map[(k, kind)] = src

        prices, cutoff = recipe.strike_prices(
            options,
            fwd,
            delta_cutoff=st_cfg["delta_cutoff"],
            delta_inclusive=st_cfg["delta_inclusive"],
            abs_put_delta=st_cfg["abs_put_delta"],
        )
        kept_total.update(_kept_sources(prices, cutoff, src_map))
        v = recipe.expiry_variance(prices, fwd, cutoff, t_yr)
        results.append(book.ExpiryResult(exp, t_yr, fwd, cutoff, prices, v, sources))

    _ = dk  # keep config validated
    r1, r2 = results
    target = num(Fraction(ex["target_days"], 365))
    v30 = recipe.interpolate(r1.t, r1.variance, r2.t, r2.variance, target=target)
    return recipe.dvol_raw(v30), r1, r2, kept_total


@dataclass(frozen=True)
class TrackingStats:
    n: int
    pub_mean: float
    pred_mean: float
    bias: float
    sd: float
    mae: float
    rmse: float
    p50: float
    p95: float
    p99: float
    max_abs: float
    within_01: float
    within_02: float


def tracking_stats(
    times: Sequence[int],
    pred: Sequence[float],
    published: Mapping[int, float],
    t0: int,
    t1: int,
    *,
    lag_s: int = 0,
) -> TrackingStats:
    """Compare predicted series against published 1 s DVOL on `[t0, t1)`."""
    diffs: list[float] = []
    pub_vals: list[float] = []
    pred_vals: list[float] = []
    for t, p in zip(times, pred, strict=True):
        tp = t + lag_s
        if t0 <= tp < t1 and tp in published:
            pv = published[tp]
            diffs.append(p - pv)
            pub_vals.append(pv)
            pred_vals.append(p)
    if not diffs:
        raise ValueError(f"no overlapping timestamps in [{t0}, {t1})")
    n = len(diffs)
    abs_d = sorted(abs(d) for d in diffs)
    return TrackingStats(
        n=n,
        pub_mean=st.fmean(pub_vals),
        pred_mean=st.fmean(pred_vals),
        bias=st.fmean(diffs),
        sd=st.pstdev(diffs),
        mae=st.fmean(abs_d),
        rmse=math.sqrt(st.fmean(d * d for d in diffs)),
        p50=abs_d[int(0.50 * (n - 1))],
        p95=abs_d[int(0.95 * (n - 1))],
        p99=abs_d[int(0.99 * (n - 1))],
        max_abs=abs_d[-1],
        within_01=sum(1 for d in abs_d if d <= 0.01) / n,
        within_02=sum(1 for d in abs_d if d <= 0.02) / n,
    )


def settlement_twaps(
    published: Mapping[int, float],
    date: dt.date,
    delivery: float,
) -> tuple[list[str], list[dict]]:
    """Compute published 1 s DVOL TWAPs over the 07:00-08:00 UTC settlement window under 6 conventions."""
    t0 = int(dt.datetime(date.year, date.month, date.day, 7, tzinfo=UTC).timestamp())
    t1 = t0 + 3600

    def skip_missing(start: int, stop: int, step: int) -> tuple[float, int]:
        vals = [published[t] for t in range(start, stop, step) if t in published]
        return st.fmean(vals), len(vals)

    def forward_filled(start: int, stop: int) -> tuple[float, int]:
        prior = [k for k in published if k < start]
        last = published[max(prior)] if prior else published[min(published)]
        vals = []
        for t in range(start, stop):
            last = published.get(t, last)
            vals.append(last)
        return st.fmean(vals), len(vals)

    missing = [dt.datetime.fromtimestamp(t, UTC).strftime("%H:%M:%S") for t in range(t0, t1) if t not in published]
    rules = [
        ("1 s, [07:00:00, 08:00:00), skip missing", *skip_missing(t0, t1, 1)),
        ("1 s, [07:00:00, 08:00:00), forward-fill missing", *forward_filled(t0, t1)),
        ("1 s, (07:00:00, 08:00:00], skip missing", *skip_missing(t0 + 1, t1 + 1, 1)),
        ("1 s, [07:00:00, 08:00:00], skip missing", *skip_missing(t0, t1 + 1, 1)),
        ("4 s from 07:00:00, [07:00, 08:00), skip missing", *skip_missing(t0, t1, 4)),
        ("4 s from 07:00:04, (07:00, 08:00], skip missing", *skip_missing(t0 + 4, t1 + 1, 4)),
    ]
    rows = [{"rule": name, "points": n, "twap": mean, "diff": mean - delivery} for name, mean, n in rules]
    return missing, rows

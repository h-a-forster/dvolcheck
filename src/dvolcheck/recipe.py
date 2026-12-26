"""Deribit's DVOL recipe (methodology page, last updated 2023-03-20) as pure functions.

Every function is generic in its number type: pass `fractions.Fraction` for exact arithmetic (the
reference path) or `float` for speed. Nothing here rounds. Only `dvol_raw` takes a square root; with
Fractions it uses `decimal` at `digits` significant digits.

Points the methodology page leaves open (A1-A5) are keyword parameters whose default is option (a):
- A2 tick for depth levels: `tick` (fixed 0.0005) or `tick_steps` (the instrument's tick_size_steps).
- A3 delta cutoff: strict `<` by default; `delta_inclusive=True` discards delta == cutoff;
  `abs_put_delta` compares |delta| for puts.
- A4 day count: `year_fraction(..., day_count="seconds" | "minutes")`.
- A5 expiry roll: `near_inclusive=True` makes an expiry exactly 30 days away the near one (page text).
- A1 EMA form: `ema(..., form="a" | "b" | "c")`.
"""

from __future__ import annotations

import decimal
import functools
import math
from collections.abc import Iterable, Mapping, Sequence
from fractions import Fraction

SECONDS_PER_YEAR = 365 * 86400
THIRTY_DAYS = 30 * 86400
DEPTH_VOLUME_BTC = Fraction(2)
DEPTH_LEVELS = 5
TICK = Fraction("0.0005")
# Deribit BTC options: tick 0.0001 below 0.005 BTC, 0.0005 from 0.005 up (A2 option b).
BTC_TICK_STEPS: tuple[tuple[Fraction, Fraction], ...] = (
    (Fraction(0), Fraction("0.0001")),
    (Fraction("0.005"), Fraction("0.0005")),
)
# Smallest price increment of Deribit option books; depth levels are walked in whole units of it.
PRICE_UNIT = Fraction("0.0001")
MAX_SPREAD_BID_RATIO = Fraction("0.12")
MAX_SPREAD_WIDTH = Fraction("0.03")
MIN_SPREAD_WIDTH = Fraction("0.0025")
DELTA_CUTOFF = Fraction("0.05")


class RecipeError(ValueError):
    """Inputs the recipe cannot handle (it never guesses)."""


# --- step 2: depth price ---------------------------------------------------------------------------


def _check_num(x, name: str) -> None:
    if isinstance(x, bool):
        raise RecipeError(f"{name} must be numeric, not bool {x!r}")
    if isinstance(x, float) and not math.isfinite(x):
        raise RecipeError(f"non-finite {name}: {x!r}")
    if isinstance(x, decimal.Decimal) and not x.is_finite():
        raise RecipeError(f"non-finite {name}: {x!r}")


def _exact(x, name: str) -> Fraction:
    if isinstance(x, (bool, float)):
        raise RecipeError(f"{name} must be exact (Fraction, int or str), not {x!r}")
    _check_num(x, name)
    return Fraction(x)


def _to_units(price, unit: Fraction) -> int:
    """`price` as a whole number of `unit`s; floats within 1e-6 unit of the grid are snapped onto it."""
    q = price / unit
    n = round(q)
    if abs(q - n) > (0 if isinstance(q, Fraction) else 1e-6):
        raise RecipeError(f"price {price} is not a multiple of {unit}")
    return n


@functools.lru_cache(maxsize=64)
def _grid(price_unit: Fraction, tick: Fraction, steps: tuple[tuple[Fraction, Fraction], ...] | None):
    if price_unit <= 0:
        raise RecipeError(f"price_unit must be > 0, got {price_unit}")
    if tick <= 0:
        raise RecipeError(f"tick must be > 0, got {tick}")
    if steps is not None:
        if not steps:
            raise RecipeError("tick_steps must be non-empty")
        for thr, st_tick in steps:
            if thr < 0 or st_tick <= 0:
                raise RecipeError(f"invalid tick step ({thr}, {st_tick})")
    grid = [price_unit, tick] + [x for st in steps or () for x in st if x]
    unit = Fraction(math.gcd(*(g.numerator for g in grid)), math.lcm(*(g.denominator for g in grid)))
    t_fixed = int(tick / unit)
    steps_u = None if steps is None else tuple((int(a / unit), int(b / unit)) for a, b in steps)
    return unit, t_fixed, steps_u


def depth_price(
    book: Mapping | Iterable,
    side: str,
    *,
    depth_volume=DEPTH_VOLUME_BTC,
    depth_levels: int = DEPTH_LEVELS,
    tick=TICK,
    tick_steps=None,
    price_unit=PRICE_UNIT,
):
    """VWAP of filling `depth_volume` over `depth_levels` tick-spaced levels from the best price.

    `book` is one side as {price: size} or (price, size) pairs. Levels count from the best price
    (5 in total, as the page's text and worked example do, not 5 after the first).
    Each level takes the resting size at exactly that price (0 if none); what is still missing after
    the last level is filled one tick further (floored at 0 on the bid side). Returns None for an empty side.

    Levels are walked in whole `price_unit`s (the book's smallest price increment), so float books
    find the same levels as exact ones; `tick`, `tick_steps` and `price_unit` must be exact numbers.
    """
    if side not in ("bid", "ask"):
        raise RecipeError(f"side must be 'bid' or 'ask', not {side!r}")
    _check_num(depth_volume, "depth_volume")
    if depth_volume <= 0:
        raise RecipeError(f"depth_volume must be > 0, got {depth_volume}")
    if isinstance(depth_levels, bool) or depth_levels < 1:
        raise RecipeError(f"depth_levels must be >= 1, got {depth_levels!r}")
    tick = _exact(tick, "tick")
    price_unit = _exact(price_unit, "price_unit")
    steps = (
        None
        if tick_steps is None
        else tuple(sorted((_exact(a, "tick_steps"), _exact(b, "tick_steps")) for a, b in tick_steps))
    )
    unit, t_fixed, steps_u = _grid(price_unit, tick, steps)
    sizes: dict[int, object] = {}
    for p, s in book.items() if isinstance(book, Mapping) else book:
        _check_num(p, "book price")
        _check_num(s, "book size")
        if s < 0:
            raise RecipeError(f"negative book size {s} at price {p}")
        if s > 0:
            if p < 0:
                raise RecipeError(f"negative book price {p}")
            u = _to_units(p, unit)
            sizes[u] = sizes.get(u, 0) + s
    if not sizes:
        return None

    def step(u: int) -> int:  # one tick behind u: the tick of the region just below a bid, or holding an ask
        if steps_u is None:
            t = t_fixed
        elif side == "bid":
            t = max((st for st in steps_u if st[0] < u), default=steps_u[0])[1]
        else:
            t = max((st for st in steps_u if st[0] <= u), default=steps_u[0])[1]
        return max(0, u - t) if side == "bid" else u + t

    u = max(sizes) if side == "bid" else min(sizes)
    need = depth_volume
    cost = 0
    for _ in range(depth_levels):
        take = min(sizes.get(u, 0), need)
        cost += take * u
        need -= take
        if need == 0:
            return cost * unit / depth_volume
        u = step(u)
    return (cost + need * u) * unit / depth_volume


# --- step 3: wide spread ---------------------------------------------------------------------------


def is_wide(
    depth_bid, depth_ask, *, bid_ratio=MAX_SPREAD_BID_RATIO, max_width=MAX_SPREAD_WIDTH, min_width=MIN_SPREAD_WIDTH
) -> bool:
    return depth_ask - depth_bid >= max(min(bid_ratio * depth_bid, max_width), min_width)


def mid_depth_price(bids, asks, **depth_kwargs):
    """Mid of depth bid and ask, or None if a side is empty, crossed (L1 or depth bid > ask), or wide."""
    wide_keys = ("bid_ratio", "max_width", "min_width")
    wide_kwargs = {k: depth_kwargs.pop(k) for k in wide_keys if k in depth_kwargs}
    bid_items = list(bids.items()) if isinstance(bids, Mapping) else list(bids)
    ask_items = list(asks.items()) if isinstance(asks, Mapping) else list(asks)
    bid = depth_price(bid_items, "bid", **depth_kwargs)
    ask = depth_price(ask_items, "ask", **depth_kwargs)
    if bid is None or ask is None:
        return None
    best_bid = max(p for p, s in bid_items if s > 0)
    best_ask = min(p for p, s in ask_items if s > 0)
    if best_bid > best_ask or bid > ask or is_wide(bid, ask, **wide_kwargs):
        return None
    return (bid + ask) / 2


# --- step 4: instrument price ----------------------------------------------------------------------


def instrument_price(
    now,
    *,
    mid=None,
    trades: Sequence = (),
    marks: Sequence = (),
    current_mark=None,
    trade_window=60,
    mark_delay=(60, 90),
):
    """(price, source) by the page's order: mid depth, trade VWAP of the last minute, mark 60-90 s ago,
    current mark. `trades` are (timestamp_s, price, amount); `marks` are (timestamp_s, mark).
    Windows are inclusive at both ends; the latest mark inside the delay window is used."""
    if mid is not None:
        return mid, "mid"
    recent = [(p, a) for ts, p, a in trades if 0 <= now - ts <= trade_window]
    volume = sum(a for _, a in recent)
    if recent and volume > 0:
        return sum(p * a for p, a in recent) / volume, "trades"
    lo, hi = mark_delay
    past = [(ts, m) for ts, m in marks if lo <= now - ts <= hi]
    if past:
        return max(past)[1], "past_mark"
    if current_mark is None:
        raise RecipeError("no mid, trades, past mark or current mark")
    return current_mark, "mark"


# --- step 5: forward -------------------------------------------------------------------------------


def forward(mids: Mapping, *, min_full_strikes: int = 2, fallback=None):
    """Forward from inverse put-call parity: StrikeMin / (1 - C + P), C and P mid depth prices in coin.

    `mids` maps strike -> (call_mid, put_mid), either None. Ties in |C - P| average their forwards.
    With fewer than `min_full_strikes` full strikes it returns `fallback` (the synthetic/future mark,
    chosen by the caller), and raises if there is none."""
    full = {k: (c, p) for k, (c, p) in mids.items() if c is not None and p is not None}
    if len(full) < min_full_strikes:
        if fallback is None:
            raise RecipeError(f"{len(full)} full strikes < {min_full_strikes} and no fallback")
        return fallback
    best = min(abs(c - p) for c, p in full.values())
    fwds = []
    for k, (c, p) in full.items():
        if abs(c - p) == best:
            denom = 1 - c + p
            if denom <= 0:
                raise RecipeError(f"non-positive parity denominator 1 - C + P = {denom} at strike {k}")
            k_num = Fraction(k) if isinstance(k, int) and not isinstance(denom, float) else k
            fwds.append(k_num / denom)
    return sum(fwds) / len(fwds)


# --- step 6: strikes -------------------------------------------------------------------------------


def strike_cutoff(strikes: Iterable, fwd):
    """The strike equal to the forward or the closest one below it; error if all strikes are above."""
    below = [k for k in strikes if k <= fwd]
    if not below:
        raise RecipeError(f"forward {fwd} is below every strike")
    return max(below)


def delta_discarded(delta, *, cutoff=DELTA_CUTOFF, inclusive=False, absolute=True) -> bool:
    d = abs(delta) if absolute else delta
    return d <= cutoff if inclusive else d < cutoff


def strike_prices(options: Mapping, fwd, *, delta_cutoff=DELTA_CUTOFF, delta_inclusive=False, abs_put_delta=True):
    """[(K, StrikePrice)] sorted by K, and the cutoff strike.

    `options` maps strike -> {"C": (price, delta), "P": (price, delta)} (either side may be missing).
    Keeps calls at K >= cutoff and puts at K <= cutoff, drops those whose delta is below the cutoff
    (strict by default, A3), and averages the call and put at the cutoff (or takes the survivor)."""
    cutoff = strike_cutoff(options, fwd)
    out = []
    for k in sorted(options):
        kept = []
        for kind in ("C", "P"):
            if kind not in options[k] or options[k][kind] is None:
                continue
            if (kind == "C" and k < cutoff) or (kind == "P" and k > cutoff):
                continue
            price, delta = options[k][kind]
            if price is None or delta_discarded(
                delta, cutoff=delta_cutoff, inclusive=delta_inclusive, absolute=abs_put_delta or kind == "C"
            ):
                continue
            kept.append(price)
        if kept:
            total_kept = sum(kept)
            if isinstance(total_kept, int):
                total_kept = Fraction(total_kept)
            out.append((k, total_kept / len(kept)))
    return out, cutoff


# --- steps 7-8: widths and variance ----------------------------------------------------------------


def widths(strikes: Sequence) -> list:
    ks = [Fraction(k) if isinstance(k, int) else k for k in sorted(strikes)]  # int / 2 would be a float
    if len(ks) < 2:
        raise RecipeError("need at least 2 strikes for widths")
    n = len(ks)
    return [
        ks[1] - ks[0] if i == 0 else ks[-1] - ks[-2] if i == n - 1 else (ks[i + 1] - ks[i - 1]) / 2 for i in range(n)
    ]


def expiry_variance(prices: Sequence, fwd, cutoff, t):
    """(2 * sum StrikePrice_i * Width_i / K_i^2 * F - (F / cutoff - 1)^2) / t, prices in coin."""
    for val, name in ((fwd, "forward"), (cutoff, "cutoff"), (t, "time to expiry")):
        _check_num(val, name)
    if fwd <= 0:
        raise RecipeError(f"forward {fwd} <= 0")
    if cutoff <= 0:
        raise RecipeError(f"cutoff {cutoff} <= 0")
    if t <= 0:
        raise RecipeError(f"time to expiry {t} <= 0")
    prices = sorted(prices)
    ks = [k for k, _ in prices]
    for k, p in prices:
        _check_num(k, "strike")
        _check_num(p, "option price")
        if k <= 0:
            raise RecipeError("all strikes must be > 0")
        if p < 0:
            raise RecipeError(f"negative option price {p} at strike {k}")
    if len(set(ks)) != len(ks):
        raise RecipeError("duplicate strikes in prices")
    use_float = any(isinstance(v, float) for v in (fwd, cutoff, t)) or any(
        isinstance(k, float) or isinstance(p, float) for k, p in prices
    )
    if not use_float:
        fwd = Fraction(fwd)
        cutoff = Fraction(cutoff)
        t = Fraction(t)
    total = sum(p * w / (k * k) * fwd for (k, p), w in zip(prices, widths(ks), strict=True))
    return (2 * total - (fwd / cutoff - 1) ** 2) / t


def year_fraction(seconds, *, day_count: str = "seconds"):
    """A4: (a) seconds / (365 * 86400); (b) whole minutes, as Cboe counts. Exact (Fraction)."""
    if day_count == "seconds":
        return Fraction(seconds) / SECONDS_PER_YEAR
    if day_count == "minutes":
        return Fraction(int(seconds) // 60, 365 * 1440)
    raise RecipeError(f"day_count must be 'seconds' or 'minutes', not {day_count!r}")


# --- step 1: expiries ------------------------------------------------------------------------------


def select_expiries(
    now: int,
    expiries: Iterable[int],
    *,
    listed: Mapping | None = None,
    horizon: int = THIRTY_DAYS,
    min_age: int = 3600,
    near_inclusive: bool = True,
):
    """(near, far) expiry timestamps (s). Near: furthest with <= 30 days to go (A5: `near_inclusive`
    False makes exactly 30 days far); far: closest beyond that. Expired expiries and those listed less
    than `min_age` s ago (per `listed`) are skipped. Either may be None."""
    live = [e for e in expiries if e > now and (listed is None or now - listed[e] >= min_age)]
    is_near = (lambda e: e - now <= horizon) if near_inclusive else (lambda e: e - now < horizon)
    near = max((e for e in live if is_near(e)), default=None)
    far = min((e for e in live if not is_near(e)), default=None)
    return near, far


# --- step 9: interpolation and DVOL.Raw ------------------------------------------------------------


def interpolate(t1, v1, t2, v2, *, target=Fraction(30, 365)):
    """30-day annualised variance: (t1 V1 (t2 - T) + t2 V2 (T - t1)) / (t2 - t1) / T."""
    for val, name in ((t1, "t1"), (v1, "v1"), (t2, "t2"), (v2, "v2"), (target, "target")):
        _check_num(val, name)
    if not t1 < t2:
        raise RecipeError(f"need t1 < t2, got {t1}, {t2}")
    if target <= 0:
        raise RecipeError(f"target {target} <= 0")
    return (t1 * v1 * (t2 - target) + t2 * v2 * (target - t1)) / (t2 - t1) / target


def dvol_raw(variance, *, digits: int = 50):
    """100 * sqrt(variance). Fractions go through decimal at `digits` digits and come back as Decimal."""
    _check_num(variance, "variance")
    if variance < 0:
        raise RecipeError(f"negative variance {variance}")
    if isinstance(variance, Fraction):
        with decimal.localcontext() as ctx:
            ctx.prec = digits
            return 100 * (decimal.Decimal(variance.numerator) / decimal.Decimal(variance.denominator)).sqrt()
    return 100 * variance**0.5


# --- step 10: smoothing ----------------------------------------------------------------------------


def ema(values: Sequence, *, period: int = 240, form: str = "a", seed=None) -> list:
    """EMA of DVOL.Raw, one output per input (A1).
    (a) recursive, alpha = 2/(period+1), seeded with `seed` (or the first value if seed is None);
    (b) weights (1-alpha)^i over the last `period` points (fewer at the start), renormalised;
    (c) recursive, alpha = 1/period."""
    if isinstance(period, bool) or period < 1:
        raise RecipeError(f"period must be >= 1, got {period!r}")
    if form == "c":
        alpha = Fraction(1, period)
    elif form in ("a", "b"):
        alpha = Fraction(2, period + 1)
    else:
        raise RecipeError(f"form must be 'a', 'b' or 'c', not {form!r}")
    if form == "b" and seed is not None:
        raise RecipeError("seed is only valid for recursive EMA forms 'a' and 'c'")
    if seed is not None:
        _check_num(seed, "seed")
    for x in values:
        _check_num(x, "ema value")
    if (values and isinstance(values[0], float)) or isinstance(seed, float):
        alpha = float(alpha)
    out = []
    if form == "b":
        for i in range(len(values)):
            window = values[max(0, i - period + 1) : i + 1][::-1]
            w = [(1 - alpha) ** j for j in range(len(window))]
            out.append(sum(x * wj for x, wj in zip(window, w, strict=True)) / sum(w))
        return out
    prev = seed
    for x in values:
        prev = x if prev is None else prev + alpha * (x - prev)
        out.append(prev)
    return out

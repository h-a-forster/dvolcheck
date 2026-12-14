"""From a snapshot of option books to DVOL.Raw: recipe.py's steps wired together under one config.

A config file (configs/recipe_v2023.toml) holds the recipe's constants and the A1-A5 switches.
`load_config(path, num=Fraction)` gives the exact reference path, `num=float` the fast one; the quotes
passed in must use the same number type. Tick sizes stay exact in both (recipe.depth_price needs them so).
"""

from __future__ import annotations

import tomllib
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path

from . import recipe

NUM, EXACT, PAIRS, INT_PAIR = "num", "exact", "pairs", "int_pair"
SCHEMA: dict[str, dict] = {
    "expiries": {"horizon_days": int, "near_inclusive": bool, "min_listed_seconds": int, "target_days": int},
    "depth": {
        "volume": NUM,
        "levels": int,
        "tick": EXACT,
        "tick_mode": ("fixed", "steps"),
        "tick_steps": PAIRS,
        "price_unit": EXACT,
    },
    "spread": {"bid_ratio": NUM, "max_width": NUM, "min_width": NUM},
    "instrument_price": {"trade_window_seconds": int, "mark_delay_seconds": INT_PAIR},
    "forward": {"min_full_strikes": int},
    "strikes": {"delta_cutoff": NUM, "delta_inclusive": bool, "abs_put_delta": bool},
    "time": {"day_count": ("seconds", "minutes")},
    "smoothing": {"ema_period": int, "ema_form": ("a", "b", "c")},
}


class ConfigError(ValueError):
    pass


def _value(where: str, kind, v, num):
    def bad(want):
        return ConfigError(f"{where}: expected {want}, got {v!r}")

    if kind is bool:
        if not isinstance(v, bool):
            raise bad("true or false")
        return v
    if kind is int:
        if isinstance(v, bool) or not isinstance(v, int):
            raise bad("an integer")
        return v
    if isinstance(kind, tuple):
        if v not in kind:
            raise bad(" or ".join(map(repr, kind)))
        return v
    if kind in (NUM, EXACT):
        if not isinstance(v, str):  # a TOML float would already have lost exactness
            raise bad('a decimal string such as "0.05"')
        try:
            x = Fraction(v)
        except ValueError:
            raise bad("a decimal string") from None
        return x if kind == EXACT else num(x)
    if kind == PAIRS:
        if not (isinstance(v, list) and all(isinstance(p, list) and len(p) == 2 for p in v)):
            raise bad("a list of [threshold, tick] pairs")
        return tuple((_value(where, EXACT, a, num), _value(where, EXACT, b, num)) for a, b in v)
    if kind == INT_PAIR:
        if not (isinstance(v, list) and len(v) == 2):
            raise bad("[lo, hi]")
        return tuple(_value(where, int, x, num) for x in v)
    raise AssertionError(kind)


@dataclass(frozen=True)
class Config:
    name: str
    num: type
    s: dict = field(repr=False)  # section -> key -> parsed value

    def depth_kwargs(self) -> dict:
        d = self.s["depth"]
        return {
            "depth_volume": d["volume"],
            "depth_levels": d["levels"],
            "tick": d["tick"],
            "tick_steps": d["tick_steps"] if d["tick_mode"] == "steps" else None,
            "price_unit": d["price_unit"],
            **self.s["spread"],
        }

    def ema_kwargs(self) -> dict:
        return {"period": self.s["smoothing"]["ema_period"], "form": self.s["smoothing"]["ema_form"]}


def load_config(path: Path | str, *, num: type = Fraction) -> Config:
    """Parse and validate a recipe config; unknown or missing keys are errors."""
    if num not in (Fraction, float):
        raise ConfigError(f"num must be Fraction or float, not {num!r}")
    doc = tomllib.loads(Path(path).read_text(encoding="utf-8"))
    name = doc.pop("name", None)
    if not isinstance(name, str):
        raise ConfigError(f"{path}: missing name")
    if set(doc) != set(SCHEMA):
        raise ConfigError(f"{path}: sections {sorted(doc)} differ from {sorted(SCHEMA)}")
    parsed = {}
    for sec, keys in SCHEMA.items():
        if set(doc[sec]) != set(keys):
            raise ConfigError(f"{path} [{sec}]: keys {sorted(doc[sec])} differ from {sorted(keys)}")
        parsed[sec] = {k: _value(f"{path} [{sec}] {k}", kind, doc[sec][k], num) for k, kind in keys.items()}
    return Config(name, num, parsed)


@dataclass(frozen=True)
class Quote:
    """One option at one instant. Prices in coin; books as {price: size} or (price, size) pairs;
    `trades` (timestamp_s, price, amount); `marks` (timestamp_s, mark) for the past-mark fallback."""

    strike: object
    kind: str
    bids: Mapping | Sequence = ()
    asks: Mapping | Sequence = ()
    delta: object = None
    mark: object = None
    trades: Sequence = ()
    marks: Sequence = ()


@dataclass(frozen=True)
class ExpiryResult:
    expiry: int
    t: object
    forward: object
    cutoff: object
    prices: list
    variance: object
    sources: Counter


def expiry_variance(now: int, expiry: int, quotes: Sequence[Quote], cfg: Config, *, fallback=None) -> ExpiryResult:
    """Steps 2-8 for one expiry: depth mids, instrument prices, forward, strikes, variance."""
    dk = cfg.depth_kwargs()
    ip = cfg.s["instrument_price"]
    mids: dict = {}
    options: dict = {}
    sources: Counter = Counter()
    for q in quotes:
        if q.kind not in ("C", "P"):
            raise recipe.RecipeError(f"kind must be 'C' or 'P', not {q.kind!r}")
        if q.kind in options.get(q.strike, {}):
            raise recipe.RecipeError(f"two {q.kind} quotes at strike {q.strike}")
        mid = recipe.mid_depth_price(q.bids, q.asks, **dk)
        price, src = recipe.instrument_price(
            now,
            mid=mid,
            trades=q.trades,
            marks=q.marks,
            current_mark=q.mark,
            trade_window=ip["trade_window_seconds"],
            mark_delay=ip["mark_delay_seconds"],
        )
        if q.delta is None:
            raise recipe.RecipeError(f"no delta for {q.kind} {q.strike}")
        sources[src] += 1
        pair = mids.setdefault(q.strike, [None, None])
        pair[q.kind == "P"] = mid
        options.setdefault(q.strike, {})[q.kind] = (price, q.delta)
    fwd = recipe.forward(
        {k: tuple(v) for k, v in mids.items()}, min_full_strikes=cfg.s["forward"]["min_full_strikes"], fallback=fallback
    )
    st = cfg.s["strikes"]
    prices, cutoff = recipe.strike_prices(
        options,
        fwd,
        delta_cutoff=st["delta_cutoff"],
        delta_inclusive=st["delta_inclusive"],
        abs_put_delta=st["abs_put_delta"],
    )
    t = recipe.year_fraction(expiry - now, day_count=cfg.s["time"]["day_count"])
    t = cfg.num(t)
    return ExpiryResult(expiry, t, fwd, cutoff, prices, recipe.expiry_variance(prices, fwd, cutoff, t), sources)


def dvol_raw(
    now: int,
    chains: Mapping[int, Sequence[Quote]],
    cfg: Config,
    *,
    listed: Mapping | None = None,
    fallbacks: Mapping | None = None,
):
    """(DVOL.Raw, near ExpiryResult, far ExpiryResult) at `now` (s) from {expiry_s: quotes}.
    DVOL.Raw is a Decimal on the Fraction path, a float on the float path."""
    ex = cfg.s["expiries"]
    near, far = recipe.select_expiries(
        now,
        chains,
        listed=listed,
        horizon=ex["horizon_days"] * 86400,
        min_age=ex["min_listed_seconds"],
        near_inclusive=ex["near_inclusive"],
    )
    if near is None or far is None:
        raise recipe.RecipeError(f"need a near and a far expiry, got {near}, {far}")
    fb = fallbacks or {}
    r1, r2 = (expiry_variance(now, e, chains[e], cfg, fallback=fb.get(e)) for e in (near, far))
    target = cfg.num(Fraction(ex["target_days"], 365))
    v = recipe.interpolate(r1.t, r1.variance, r2.t, r2.variance, target=target)
    return recipe.dvol_raw(v), r1, r2

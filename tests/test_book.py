"""book.py: the v2023 config and DVOL.Raw from a synthetic Black-76 chain on the exact and float paths."""

from __future__ import annotations

import math
from fractions import Fraction as F
from pathlib import Path

import pytest

from dvolcheck import black, book

CONFIG = Path(__file__).resolve().parents[1] / "configs" / "recipe_v2023.toml"
DAY = 86400
NOW = 1_800_000_000 - 1_800_000_000 % 3600
TICK = F("0.0005")


def test_v2023_config():
    cfg = book.load_config(CONFIG)
    dk = cfg.depth_kwargs()
    assert (dk["depth_volume"], dk["tick"], dk["tick_steps"], dk["bid_ratio"]) == (2, TICK, None, F("0.12"))
    assert cfg.s["strikes"]["delta_cutoff"] == F("0.05") and cfg.ema_kwargs() == {"period": 240, "form": "a"}
    fl = book.load_config(CONFIG, num=float)
    assert isinstance(fl.s["strikes"]["delta_cutoff"], float) and fl.depth_kwargs()["tick"] == TICK


@pytest.mark.parametrize(
    "old, new, match",
    [
        ('delta_cutoff = "0.05"', "delta_cutoff = 0.05", "decimal string"),
        ('ema_form = "a"', 'ema_form = "d"', "'a' or 'b' or 'c'"),
        ("levels = 5", "levels = 5\nlevel = 5", "keys"),
        ("near_inclusive = true", "near_inclusive = 1", "true or false"),
    ],
)
def test_config_errors_are_loud(tmp_path, old, new, match):
    text = CONFIG.read_text(encoding="utf-8")
    assert old in text
    (tmp_path / "c.toml").write_text(text.replace(old, new), encoding="utf-8")
    with pytest.raises(book.ConfigError, match=match):
        book.load_config(tmp_path / "c.toml")


def _chain(fwd, t, days):
    """Exact quotes around Black-76 prices with a smile: tick-grid books, some wide (trade fallback),
    some with an empty bid (mark fallback)."""
    quotes = []
    for i, k in enumerate(range(50000, 200001, 2500)):
        k = F(k)
        sigma = F("0.55") + F("0.8") * (k / fwd - 1) ** 2
        for kind in "CP":
            p = black.price(fwd, k, sigma, t, kind)
            lo, hi = math.floor(p / TICK) * TICK, math.ceil(p / TICK) * TICK + TICK
            sizes = [F(x) for x in ("0.3", "0.5", "1.0", "0", "2.0")]
            sizes = sizes[i % 5 :] + sizes[: i % 5]
            bids = {lo - j * TICK: s for j, s in enumerate(sizes) if lo - j * TICK > 0}
            asks = {hi + j * TICK: s for j, s in enumerate(sizes)}
            trades = marks = ()
            if (i + (kind == "P")) % 7 == 0:  # wide: priced from the last minute's trades
                asks = {a + F("0.04"): s for a, s in asks.items()}
                trades = ((NOW - 50, p, F("0.4")), (NOW - 5, p + TICK, F("1.1")))
            if (i + days) % 11 == 0:  # no bids: priced from the mark 60-90 s ago
                bids, marks = {}, ((NOW - 80, p - TICK), (NOW - 20, p))
            quotes.append(book.Quote(k, kind, bids, asks, black.delta(fwd, k, sigma, t, kind), p, trades, marks))
    return quotes


def _to_float(q):
    fl = float
    return book.Quote(
        fl(q.strike),
        q.kind,
        {fl(a): fl(b) for a, b in q.bids.items()},
        {fl(a): fl(b) for a, b in q.asks.items()},
        fl(q.delta),
        fl(q.mark),
        tuple((ts, fl(p), fl(a)) for ts, p, a in q.trades),
        tuple((ts, fl(m)) for ts, m in q.marks),
    )


def test_float_and_exact_paths_agree():
    chains = {NOW + d * DAY: _chain(F(f), F(d * DAY, 365 * DAY), d) for d, f in ((23, 100500), (37, 101300))}
    exact, n1, n2 = book.dvol_raw(NOW, chains, book.load_config(CONFIG))
    fl, f1, f2 = book.dvol_raw(
        NOW, {e: [_to_float(q) for q in qs] for e, qs in chains.items()}, book.load_config(CONFIG, num=float)
    )
    assert abs(float(exact) - fl) < 1e-10
    assert (n1.cutoff, n2.cutoff, len(n1.prices), len(n2.prices)) == (
        f1.cutoff,
        f2.cutoff,
        len(f1.prices),
        len(f2.prices),
    )
    assert abs(float(n1.forward) - f1.forward) < 1e-8
    # every instrument-price source is exercised, and the level is near the smile's ATM vol
    assert {src for r in (n1, n2) for src in r.sources} == {"mid", "trades", "past_mark", "mark"}
    assert 50 < fl < 70

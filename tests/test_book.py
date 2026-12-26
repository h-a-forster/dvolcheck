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


def _cfg_with(base: book.Config, overrides: dict[tuple[str, str], object]) -> book.Config:
    sections = {sec: dict(vals) for sec, vals in base.s.items()}
    for (sec, key), val in overrides.items():
        sections[sec][key] = val
    return book.Config(base.name, base.num, sections)


def test_a1_a5_switches_crossed_books_and_exact_30d_boundary_parity():
    """Verify A1-A5 switches, crossed-book fallback, and exact 30-day expiry boundary on Fraction vs float."""
    cfg_ex_base = book.load_config(CONFIG, num=F)
    cfg_fl_base = book.load_config(CONFIG, num=float)

    # Three expiries: 16d, exact 30d, and 44d so A5 (near_inclusive True vs False) switches (near, far)
    chains_ex = {
        NOW + 16 * DAY: _chain(F(100200), F(16, 365), 16),
        NOW + 30 * DAY: _chain(F(100800), F(30, 365), 30),
        NOW + 44 * DAY: _chain(F(101500), F(44, 365), 44),
    }
    # Inject a crossed book (best bid > best ask) on one liquid strike in the 30d chain; must fall back cleanly
    crossed_list = list(chains_ex[NOW + 30 * DAY])
    q0 = crossed_list[10]
    crossed_list[10] = book.Quote(
        q0.strike,
        q0.kind,
        {F("0.0500"): F("3.0")},
        {F("0.0400"): F("3.0")},
        q0.delta,
        q0.mark,
        (),
        ((NOW - 75, q0.mark),),
    )
    chains_ex[NOW + 30 * DAY] = crossed_list
    chains_fl = {e: [_to_float(q) for q in qs] for e, qs in chains_ex.items()}

    # Crossed quote falls back to past_mark identically on both paths (matches empty-side quote)
    empty_list = list(crossed_list)
    empty_list[10] = book.Quote(q0.strike, q0.kind, {}, {}, q0.delta, q0.mark, (), ((NOW - 75, q0.mark),))
    v_cross, _, _ = book.dvol_raw(NOW, chains_ex, cfg_ex_base)
    v_empty, _, _ = book.dvol_raw(NOW, {**chains_ex, NOW + 30 * DAY: empty_list}, cfg_ex_base)
    assert v_cross == v_empty

    # Matrix of A2, A3, A4, A5 overrides: Fraction vs float must agree to <= 1e-10 on every switch
    switches = [
        {},  # baseline v2023 (A2=fixed, A3=<0.05/abs, A4=seconds, A5=near_inclusive)
        {("depth", "tick_mode"): "steps"},  # A2(b)
        {("strikes", "delta_inclusive"): True},  # A3 inclusive
        {("strikes", "abs_put_delta"): False},  # A3 signed puts
        {("time", "day_count"): "minutes"},  # A4(b)
        {("expiries", "near_inclusive"): False},  # A5(b): exact 30d becomes far -> (16d, 30d)
    ]
    results = []
    for ov in switches:
        ce = _cfg_with(cfg_ex_base, ov)
        cf = _cfg_with(cfg_fl_base, ov)
        ve, e1, e2 = book.dvol_raw(NOW, chains_ex, ce)
        vf, f1, f2 = book.dvol_raw(NOW, chains_fl, cf)
        assert abs(float(ve) - vf) < 1e-10
        assert (e1.expiry, e2.expiry, int(e1.cutoff), int(e2.cutoff)) == (
            f1.expiry,
            f2.expiry,
            int(f1.cutoff),
            int(f2.cutoff),
        )
        results.append((ov, float(ve), e1.expiry, e2.expiry))

    # A5 exact 30d boundary: near_inclusive=True picks (30d, 44d), near_inclusive=False picks (16d, 30d),
    # and both weight the 30d variance 100%, so DVOL.Raw is identical!
    assert results[0][2:] == (NOW + 30 * DAY, NOW + 44 * DAY)
    assert results[-1][2:] == (NOW + 16 * DAY, NOW + 30 * DAY)
    assert results[0][1] == pytest.approx(results[-1][1], abs=1e-12)

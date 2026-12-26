"""recipe.py against the methodology's worked example and hand-computed cases, in exact Fractions."""

from __future__ import annotations

from fractions import Fraction as F

import pytest

from dvolcheck import black
from dvolcheck import recipe as r

DAY = 86400

# The page's worked example (sizes in BTC, prices in BTC).
BIDS = {F("0.1505"): F("0.1"), F("0.1495"): F("0.2"), F("0.1485"): F("1.0"), F("0.1475"): F(0), F("0.1400"): F("0.5")}
ASKS = {F("0.1600"): F("1.2"), F("0.1610"): F("1.0")}


def test_depth_worked_example():
    bid = r.depth_price(BIDS, "bid")
    ask = r.depth_price(ASKS, "ask")
    assert bid == F("0.148525") and ask == F("0.1604")
    assert not r.is_wide(bid, ask)
    assert r.mid_depth_price(BIDS, ASKS) == F("0.1544625")


def test_depth_variants():
    assert r.depth_price({F("0.15"): F(2), F("0.149"): F(5)}, "bid") == F("0.15")
    assert r.depth_price({}, "ask") is None
    assert r.mid_depth_price(BIDS, {}) is None
    # Crossed depth books (depth_bid > depth_ask) must be rejected as None rather than treated as narrow.
    assert r.mid_depth_price({F("0.0200"): F(5)}, {F("0.0150"): F(5)}) is None
    assert r.mid_depth_price({0.0200: 5.0}, {0.0150: 5.0}, depth_volume=2.0) is None
    # A2: fixed 0.0005 tick skips the 0.0001-tick levels below 0.005; tick_size_steps uses them.
    book = {F("0.0055"): F("0.5"), F("0.0050"): F("0.5"), F("0.0049"): F("0.5"), F("0.0048"): F("0.5")}
    assert r.depth_price(book, "bid") == F("0.004125")
    assert r.depth_price(book, "bid", tick_steps=r.BTC_TICK_STEPS) == F("0.00505")
    asks = {F("0.0048"): F("0.5"), F("0.0049"): F("0.5"), F("0.0050"): F("0.5"), F("0.0055"): F("0.5")}
    assert r.depth_price(asks, "ask", tick_steps=r.BTC_TICK_STEPS) == F("0.00505")


def test_depth_float_book_matches_exact():
    """Float prices find the same levels as exact ones (walking by float subtraction misses them)."""
    book = {F("0.0055"): F("0.5"), F("0.0050"): F("0.5"), F("0.0049"): F("0.5"), F("0.0048"): F("0.5")}
    for side, b in (("bid", BIDS), ("bid", book), ("ask", ASKS), ("ask", book)):
        for steps in (None, r.BTC_TICK_STEPS):
            exact = r.depth_price(b, side, tick_steps=steps)
            fl = r.depth_price({float(p): float(q) for p, q in b.items()}, side, depth_volume=2.0, tick_steps=steps)
            assert fl == pytest.approx(float(exact), rel=1e-14)
    with pytest.raises(r.RecipeError, match="not a multiple"):
        r.depth_price({F("0.00015"): F(1)}, "bid")
    with pytest.raises(r.RecipeError, match="exact"):
        r.depth_price(BIDS, "bid", tick=0.0005)


@pytest.mark.parametrize(
    "bid, wide_ask, narrow_ask",
    [
        (F("0.1"), F("0.112"), F("0.1119")),  # 12% of bid
        (F("0.5"), F("0.53"), F("0.5299")),  # 0.03 cap
        (F("0.01"), F("0.0125"), F("0.0124")),  # 0.0025 floor
    ],
)
def test_wide_spread_regimes(bid, wide_ask, narrow_ask):
    assert r.is_wide(bid, wide_ask)
    assert not r.is_wide(bid, narrow_ask)


def test_instrument_price_fallback_order():
    now = 1000
    assert r.instrument_price(now, mid=F(1), current_mark=F(9)) == (F(1), "mid")
    trades = [(now - 59, F(2), F(1)), (now - 59, F(4), F(3)), (now - 61, F(100), F(1))]
    assert r.instrument_price(now, trades=trades, current_mark=F(9)) == (F("3.5"), "trades")
    marks = [(now - 75, F(5)), (now - 30, F(6))]
    assert r.instrument_price(now, trades=trades[2:], marks=marks, current_mark=F(9)) == (F(5), "past_mark")
    assert r.instrument_price(now, marks=marks[1:], current_mark=F(9)) == (F(9), "mark")


def test_forward_inverse_parity():
    fwd = F(101000)
    mids = {k: (F(1, 10) + max(0, 1 - k / fwd), F(1, 10) + max(0, k / fwd - 1)) for k in (90000, 100000, 110000)}
    assert r.forward(mids) == fwd


def _black_chain(fwd, sigma, t, strikes):
    return {
        k: {kind: (black.price(fwd, k, sigma, t, kind), black.delta(fwd, k, sigma, t, kind)) for kind in "CP"}
        for k in strikes
    }


def test_forward_on_black76_chain():
    strikes = range(60000, 160001, 5000)
    chain = _black_chain(F("101234.5"), F("0.6"), F(30, 365), strikes)
    assert r.forward({k: (o["C"][0], o["P"][0]) for k, o in chain.items()}) == F("101234.5")
    chain = _black_chain(101234.5, 0.6, 30 / 365, [float(k) for k in strikes])
    assert r.forward({k: (o["C"][0], o["P"][0]) for k, o in chain.items()}) == pytest.approx(101234.5, rel=1e-12)


def test_flat_vol_dense_grid_variance():
    """With flat Black-76 vol and no delta cut the variance converges to sigma^2 at O(dK^2)."""
    fwd, sigma, t = 101234.5, 0.6, 30 / 365
    errors = []
    for step in (500, 250):
        chain = _black_chain(fwd, sigma, t, [float(k) for k in range(20000, 400001, step)])
        prices, cutoff = r.strike_prices(chain, fwd, delta_cutoff=0)
        errors.append(r.expiry_variance(prices, fwd, cutoff, t) / sigma**2 - 1)
    assert 0 < errors[1] < 5e-5
    assert errors[0] / errors[1] == pytest.approx(4, rel=0.05)


def test_forward_tie_and_fallback():
    mids = {100: (F("0.1"), F("0.05")), 110: (F("0.05"), F("0.1")), 120: (F("0.01"), None)}
    assert r.forward(mids) == (100 / F("0.95") + 110 / F("1.05")) / 2
    one = {100: (F("0.1"), F("0.05")), 110: (None, F("0.1"))}
    assert r.forward(one, fallback=F(104)) == 104
    with pytest.raises(r.RecipeError):
        r.forward(one)


def test_strike_cutoff():
    assert r.strike_cutoff([90, 100, 110], 100) == 100
    assert r.strike_cutoff([90, 100, 110], F("109.99")) == 100
    with pytest.raises(r.RecipeError):
        r.strike_cutoff([90, 100, 110], 89)


def _opts(rows):
    return {k: {"C": (c, F("0.5")), "P": (p, F("-0.5"))} for k, c, p in rows}


def test_strike_selection_and_delta_switch():
    opts = _opts([(90, F("0.2"), F("0.01")), (100, F("0.08"), F("0.03")), (110, F("0.04"), F("0.2"))])
    opts[80] = {"C": (F("0.3"), F("0.95")), "P": (F("0.002"), F("-0.05"))}
    opts[70] = {"C": (F("0.4"), F("0.99")), "P": (F("0.001"), F("-0.0499"))}
    prices, cutoff = r.strike_prices(opts, 105)
    assert cutoff == 100
    # one put per strike below, one call above, the average of both at the cutoff; delta 0.05 is kept
    assert prices == [(80, F("0.002")), (90, F("0.01")), (100, F("0.055")), (110, F("0.04"))]
    inclusive, _ = r.strike_prices(opts, 105, delta_inclusive=True)
    assert [k for k, _ in inclusive] == [90, 100, 110]
    # signed put deltas are all < 0.05, so without abs() every put goes
    signed, _ = r.strike_prices(opts, 105, abs_put_delta=False)
    assert signed == [(100, F("0.08")), (110, F("0.04"))]


def test_widths():
    w = r.widths([90, 100, 120, 125])
    assert w == [10, 15, F(25, 2), 5] and all(isinstance(x, F) for x in w)


def test_variance_four_strikes_by_hand():
    opts = _opts(
        [(90, F("0.3"), F("0.01")), (100, F("0.08"), F("0.03")), (110, F("0.04"), F("0.2")), (120, F("0.02"), F("0.3"))]
    )
    prices, cutoff = r.strike_prices(opts, F(105))
    # Widths are all 10; contributions price * 10 / K^2 * 105 worked by hand:
    hand = 2 * (F(7, 5400) + F(231, 40000) + F(21, 6050) + F(7, 4800)) - F(1, 20) ** 2
    assert r.expiry_variance(prices, F(105), cutoff, F(1, 12)) == hand * 12


def test_interpolation():
    for t1, t2 in ((F(1, 365), F(31, 365)), (F(26, 365), F(54, 365)), (F(29, 365), F(400, 365))):
        assert r.interpolate(t1, F("0.3"), t2, F("0.3")) == F("0.3")
    assert r.interpolate(F(26, 365), F("0.25"), F(54, 365), F("0.36")) == F("233.76") / 840
    assert r.dvol_raw(F("0.25")) == 50


def test_year_fraction():
    assert r.year_fraction(DAY * 365) == 1
    assert r.year_fraction(119, day_count="minutes") == F(1, 365 * 1440)
    with pytest.raises(r.RecipeError):
        r.year_fraction(1, day_count="days")


def test_select_expiries():
    now = 10 * DAY
    e30, e37, e23 = now + 30 * DAY, now + 37 * DAY, now + 23 * DAY
    assert r.select_expiries(now, [e23, e30, e37]) == (e30, e37)
    assert r.select_expiries(now - 1, [e23, e30, e37]) == (e23, e30)  # 30 days + 1 s is far
    assert r.select_expiries(now, [e23, e30, e37], near_inclusive=False) == (e23, e30)  # A5
    listed = {e23: 0, e30: 0, e37: now - 3599}
    assert r.select_expiries(now, [e23, e30, e37], listed=listed) == (e30, None)
    listed[e37] = now - 3600
    assert r.select_expiries(now, [e23, e30, e37], listed=listed) == (e30, e37)
    assert r.select_expiries(now, [now, e37]) == (None, e37)  # expiring now is gone


def test_ema_step_closed_forms():
    n = 300
    x = [F(0)] + [F(1)] * n
    a = r.ema(x, form="a")
    b = r.ema(x, form="b")
    q = 1 - F(2, 241)
    assert a[n] == 1 - q**n
    for i in (1, 100, 239):
        assert b[i] == 1 - q**i / sum(q**j for j in range(i + 1))
    # once the 0 has left the 240-point window, (b) is exactly 1; (a) still lags by q^240 (~0.136)
    assert b[240] == 1 and 1 - a[240] == q**240
    c = r.ema(x, form="c")
    assert c[n] == 1 - (1 - F(1, 240)) ** n
    assert r.ema([0.0, 1.0], form="a")[1] == pytest.approx(2 / 241)


def test_depth_bid_floors_at_zero_and_validates_inputs():
    # Deep OTM bid with unfilled volume cannot walk into negative option prices
    thin = {F("0.0002"): F("0.5")}
    assert r.depth_price(thin, "bid") == F("0.00005")  # 0.5 * 0.0002 / 2, rest at 0
    assert r.depth_price(thin, "bid", tick_steps=r.BTC_TICK_STEPS) == F("0.00005")
    assert r.depth_price({0.0002: 0.5}, "bid", depth_volume=2.0) == pytest.approx(0.00005, rel=1e-14)
    with pytest.raises(r.RecipeError, match="depth_volume"):
        r.depth_price(BIDS, "bid", depth_volume=0)
    with pytest.raises(r.RecipeError, match="depth_levels"):
        r.depth_price(BIDS, "bid", depth_levels=0)
    with pytest.raises(r.RecipeError, match="negative"):
        r.depth_price({F("-0.0005"): F(1)}, "bid")
    with pytest.raises(r.RecipeError, match="tick"):
        r.depth_price(BIDS, "bid", tick=F(0))


def test_forward_interpolate_ema_edge_cases():
    with pytest.raises(r.RecipeError, match="denominator"):
        r.forward({100: (F("1.0"), F("0.0")), 110: (F("1.1"), F("0.0"))})
    with pytest.raises(r.RecipeError, match="target"):
        r.interpolate(F(1, 365), F("0.3"), F(31, 365), F("0.3"), target=F(0))
    with pytest.raises(r.RecipeError, match="period"):
        r.ema([F(50)], period=0)
    with pytest.raises(r.RecipeError, match="seed"):
        r.ema([F(50)], form="b", seed=F(49))
    # Seeded recursive EMA applies one update at index 0 from the prior state
    seeded = r.ema([F(60), F(60)], period=3, form="a", seed=F(50))
    assert seeded == [F(55), F(115, 2)]
    seeded_f = r.ema([60.0, 60.0], period=3, form="a", seed=50.0)
    assert seeded_f == pytest.approx([55.0, 57.5])


def test_nonfinite_bool_and_degenerate_variance_guards():
    with pytest.raises(r.RecipeError, match="depth_volume"):
        r.depth_price(BIDS, "bid", depth_volume=float("nan"))
    with pytest.raises(r.RecipeError, match="depth_volume"):
        r.depth_price(BIDS, "bid", depth_volume=True)
    with pytest.raises(r.RecipeError, match="depth_levels"):
        r.depth_price(BIDS, "bid", depth_levels=True)
    with pytest.raises(r.RecipeError, match="non-finite"):
        r.depth_price({float("nan"): 1.0}, "bid", depth_volume=2.0)
    with pytest.raises(r.RecipeError, match="non-finite"):
        r.depth_price({0.1: float("inf")}, "bid", depth_volume=2.0)
    with pytest.raises(r.RecipeError, match="bool"):
        r.depth_price({F("0.1"): True}, "bid")
    with pytest.raises(r.RecipeError, match="forward"):
        r.expiry_variance([(F(90), F("0.01")), (F(100), F("0.02"))], F(0), F(100), F(1, 12))
    with pytest.raises(r.RecipeError, match="cutoff"):
        r.expiry_variance([(F(90), F("0.01")), (F(100), F("0.02"))], F(100), F(0), F(1, 12))
    with pytest.raises(r.RecipeError, match="strikes must be > 0"):
        r.expiry_variance([(F(0), F("0.01")), (F(100), F("0.02"))], F(100), F(100), F(1, 12))
    with pytest.raises(r.RecipeError, match="non-finite"):
        r.dvol_raw(float("nan"))
    with pytest.raises(r.RecipeError, match="non-finite"):
        r.dvol_raw(float("inf"))
    with pytest.raises(r.RecipeError, match="bool"):
        r.dvol_raw(True)
    with pytest.raises(r.RecipeError, match="exact"):
        r.depth_price(BIDS, "bid", tick=True)
    with pytest.raises(r.RecipeError, match="negative book size"):
        r.depth_price({F("0.01"): F(-1)}, "bid")
    # Thin crossed L1 book (best_bid > best_ask) must return None even when depth walk pushes depth_bid < depth_ask
    assert r.mid_depth_price({F("0.0110"): F("0.1")}, {F("0.0105"): F(5)}) is None
    with pytest.raises(r.RecipeError, match="duplicate strikes"):
        r.expiry_variance([(F(100), F("0.1")), (F(100), F("0.2")), (F(200), F("0.05"))], F(100), F(100), F(1, 12))
    with pytest.raises(r.RecipeError, match="negative option price"):
        r.expiry_variance([(F(90), F("-0.01")), (F(100), F("0.02"))], F(100), F(100), F(1, 12))
    with pytest.raises(r.RecipeError, match="period"):
        r.ema([F(50)], period=True)
    with pytest.raises(r.RecipeError, match="non-finite"):
        r.ema([float("nan"), 50.0])
    with pytest.raises(r.RecipeError, match="non-finite"):
        r.interpolate(F(1, 365), float("nan"), F(31, 365), 0.3)
    # Direct all-int calls stay exact Fractions (no int / int float leak)
    assert isinstance(r.forward({100: (0, 0), 110: (0, 0)}), F)
    sp_int, _ = r.strike_prices({90: {"P": (1, F("-0.5"))}, 100: {"C": (1, F("0.5")), "P": (2, F("-0.5"))}}, 100)
    assert all(isinstance(p, F) for _, p in sp_int)
    assert isinstance(r.expiry_variance([(90, 1), (100, 1)], 100, 100, 1), F)

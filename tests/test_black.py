"""black.py: normal CDF accuracy, float/Fraction agreement and exact inverse put-call parity."""

from __future__ import annotations

from fractions import Fraction as F

import pytest

from dvolcheck import black


@pytest.mark.parametrize(
    "x, expected", [(0, 0.5), (1.96, 0.9750021048517795), (-3, 0.0013498980316300946), (-8, 6.220960574271785e-16)]
)
def test_ncdf_known_values(x, expected):
    assert black.ncdf(float(x)) == pytest.approx(expected, rel=1e-14)
    assert float(black.ncdf(F(x))) == pytest.approx(expected, rel=1e-14)


def test_ncdf_fraction_precision():
    # 50 digits: N(x) + N(-x) is 1 within 1e-48 although each side is evaluated on its own
    for x in (F("0.3"), F("2.5"), F(7)):
        assert abs(black.ncdf(x) + black.ncdf(-x) - 1) < F(1, 10**48)
    assert black.ncdf(F(0)) == F(1, 2)
    assert black.ncdf(F(20)) == 1 and black.ncdf(F(-20)) == 0  # tail below 1e-52


def test_price_parity_and_delta():
    fwd, sigma, t = F(100000), F("0.6"), F(30, 365)
    for k in (F(50000), F(100000), F(180000)):
        c, p = (black.price(fwd, k, sigma, t, kind) for kind in "CP")
        assert c - p == 1 - k / fwd  # exact, whatever the precision of N
        assert black.price(fwd, k, sigma, t, "C", unit="usd") == c * fwd
        assert black.delta(fwd, k, sigma, t, "C") - black.delta(fwd, k, sigma, t, "P") == 1
        assert float(c) == pytest.approx(black.price(1e5, float(k), 0.6, 30 / 365, "C"), rel=1e-12)
    # ATM call in USD: F (2 N(s/2) - 1), s = sigma sqrt t
    s = 0.6 * (30 / 365) ** 0.5
    assert black.price(1e5, 1e5, 0.6, 30 / 365, "C", unit="usd") == pytest.approx(1e5 * (2 * black.ncdf(s / 2) - 1))
    with pytest.raises(ValueError):
        black.price(fwd, F(1), sigma, F(0), "C")
    for bad in (
        (float("inf"), 100.0, 0.5, 0.1),
        (100.0, float("nan"), 0.5, 0.1),
        (True, 100, 1, 1),
        (F(100), F(100), F("0.5"), False),
    ):
        with pytest.raises(ValueError):
            black.d1_d2(*bad)


def test_black76_parity_battery_across_regimes():
    """Exact put-call parity, delta parity, and float agreement across 12 regimes."""
    regimes = [
        (F(50000), F(30000), F("0.55"), F(30, 365)),
        (F(50000), F(50000), F("0.55"), F(30, 365)),
        (F(50000), F(80000), F("0.55"), F(30, 365)),
        (F(2000), F(1200), F("0.75"), F(7, 365)),
        (F(2000), F(2000), F("0.75"), F(7, 365)),
        (F(2000), F(3200), F("0.75"), F(7, 365)),
        (F(90000), F(88000), F("0.20"), F(1, 365 * 24)),
        (F(90000), F(92000), F("0.20"), F(1, 365 * 24)),
        (F(60000), F(40000), F("2.20"), F(60, 365)),
        (F(60000), F(120000), F("2.20"), F(60, 365)),
        (F(3500), F(3500), F("0.15"), F(180, 365)),
        (F("44218.51"), F(44000), F("0.671"), F(42, 365)),
    ]
    for fwd, k, sig, t in regimes:
        c = black.price(fwd, k, sig, t, "C")
        p = black.price(fwd, k, sig, t, "P")
        dc = black.delta(fwd, k, sig, t, "C")
        dp = black.delta(fwd, k, sig, t, "P")
        assert c - p == 1 - k / fwd
        assert dc - dp == 1
        assert float(c) == pytest.approx(
            black.price(float(fwd), float(k), float(sig), float(t), "C"), rel=1e-12, abs=1e-15
        )
        assert float(p) == pytest.approx(
            black.price(float(fwd), float(k), float(sig), float(t), "P"), rel=1e-12, abs=1e-15
        )
        assert float(dc) == pytest.approx(
            black.delta(float(fwd), float(k), float(sig), float(t), "C"), rel=1e-12, abs=1e-15
        )
        assert float(dp) == pytest.approx(
            black.delta(float(fwd), float(k), float(sig), float(t), "P"), rel=1e-12, abs=1e-15
        )

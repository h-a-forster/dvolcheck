"""black.py: normal CDF accuracy, float/Fraction agreement and exact inverse put-call parity."""

from __future__ import annotations

from fractions import Fraction as F

import pytest

from dvolcheck import black


@pytest.mark.parametrize("x, expected", [(0, 0.5), (1.96, 0.9750021048517795), (-3, 0.0013498980316300946),
                                         (-8, 6.220960574271785e-16)])
def test_ncdf_known_values(x, expected):
    assert black.ncdf(float(x)) == pytest.approx(expected, rel=1e-14)
    assert float(black.ncdf(F(x))) == pytest.approx(expected, rel=1e-14)


def test_ncdf_fraction_precision():
    # 50 digits: N(x) + N(-x) is 1 within 1e-48 although each side is evaluated on its own
    for x in (F("0.3"), F("2.5"), F(7)):
        assert abs(black.ncdf(x) + black.ncdf(-x) - 1) < F(1, 10 ** 48)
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

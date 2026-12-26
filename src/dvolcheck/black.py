"""Black-76 prices and deltas for Deribit's inverse (coin-settled) options, number-generic like recipe.py.

Pass floats for speed or `fractions.Fraction` for the reference path. With Fractions the normal CDF is
evaluated in `decimal` at `digits` significant digits and returned as an exact Fraction, and every price
is built from N(d) with N(-d) = 1 - N(d) exactly, so inverse put-call parity
C - P = 1 - K/F (coin prices) holds exactly whatever `digits` is. That is the identity the recipe's
forward step inverts, so `recipe.forward` on a Fraction chain returns the input forward exactly.

Prices are undiscounted (Deribit's DVOL methodology takes no rate): USD price = F N(d1) - K N(d2) for a
call, coin price = USD price / F.
"""

from __future__ import annotations

import decimal
import math
from fractions import Fraction

D = decimal.Decimal


def _pi(ctx: decimal.Context) -> D:
    """pi at ctx.prec digits (the series from the `decimal` module's documentation)."""
    with decimal.localcontext(ctx) as c:
        c.prec += 2
        three = D(3)
        lasts, t, s, n, na, d, da = 0, three, three, 1, 0, 0, 24
        while s != lasts:
            lasts = s
            n, na = n + na, na + 8
            d, da = d + da, da + 32
            t = (t * n) / d
            s += t
    return +s


def _dec(x) -> D:
    if isinstance(x, Fraction):
        return D(x.numerator) / D(x.denominator)
    return D(x)


def _ncdf_decimal(x: D, digits: int) -> Fraction:
    """Phi(x) to within 10**-digits (absolute), by Marsaglia's series Phi(x) = 1/2 + phi(x) sum x^(2n+1)/(2n+1)!!.
    All terms of the sum share the sign of x, so the sum does not cancel; for x < 0 the final 1/2 + ... does,
    so far-left tail values carry fewer significant digits than `digits`."""
    if x * x / 2 > (digits + 2) * math.log(10):  # the tail is below phi(x) < 10**-(digits+2)
        return Fraction(1) if x > 0 else Fraction(0)
    with decimal.localcontext() as c:
        c.prec = digits + 10
        eps = D(10) ** -(digits + 5)
        term = total = x
        x2, k = x * x, 1
        while abs(term) > eps * abs(total) or k < 3:
            k += 2
            term = term * x2 / k
            total += term
        phi = (-x2 / 2).exp() / (2 * _pi(c)).sqrt()
        return Fraction(D(1) / 2 + phi * total)


_FLOAT_INT = (int, float)
_INV_SQRT2 = 1.0 / math.sqrt(2.0)
_INV_SQRT_2PI = 1.0 / math.sqrt(2.0 * math.pi)


def _npdf_decimal(x: D, digits: int) -> Fraction:
    """phi(x) = exp(-x^2 / 2) / sqrt(2 pi) to within 10**-digits (absolute)."""
    if x * x / 2 > (digits + 2) * math.log(10):
        return Fraction(0)
    with decimal.localcontext() as c:
        c.prec = digits + 10
        x2 = x * x
        return Fraction((-x2 / 2).exp() / (2 * _pi(c)).sqrt())


def ncdf(x, *, digits: int = 50):
    """Standard normal CDF: float in, float out; Fraction or Decimal in, Fraction out."""
    if isinstance(x, float):
        return 0.5 * math.erfc(-x * _INV_SQRT2)
    return _ncdf_decimal(_dec(x), digits)


def npdf(x, *, digits: int = 50):
    """Standard normal PDF: float in, float out; Fraction or Decimal in, Fraction out."""
    if isinstance(x, float):
        return _INV_SQRT_2PI * math.exp(-0.5 * x * x)
    return _npdf_decimal(_dec(x), digits)


def d1_d2(fwd, strike, sigma, t, *, digits: int = 50):
    """(d1, d2) = (ln(F/K) +- sigma^2 t / 2) / (sigma sqrt t). Floats, or Decimals at `digits` + 10 digits."""
    vals = (fwd, strike, sigma, t)
    if any(isinstance(v, bool) for v in vals):
        raise ValueError(f"booleans are not valid numeric inputs: {vals!r}")
    if any((isinstance(v, float) and not math.isfinite(v)) or (isinstance(v, D) and not v.is_finite()) for v in vals):
        raise ValueError(f"need finite F, K, sigma, t > 0, got {fwd}, {strike}, {sigma}, {t}")
    if not (fwd > 0 and strike > 0 and sigma > 0 and t > 0):
        raise ValueError(f"need F, K, sigma, t > 0, got {fwd}, {strike}, {sigma}, {t}")
    if (
        isinstance(fwd, _FLOAT_INT)
        and isinstance(strike, _FLOAT_INT)
        and isinstance(sigma, _FLOAT_INT)
        and isinstance(t, _FLOAT_INT)
    ):
        s = float(sigma) * math.sqrt(float(t))
        m = math.log(float(fwd) / float(strike))
        return m / s + s / 2.0, m / s - s / 2.0
    with decimal.localcontext() as c:
        c.prec = digits + 10
        s = _dec(sigma) * _dec(t).sqrt()
        m = (_dec(fwd) / _dec(strike)).ln()
        return m / s + s / 2, m / s - s / 2


def _n_pair(fwd, strike, sigma, t, digits):
    d1, d2 = d1_d2(fwd, strike, sigma, t, digits=digits)
    if isinstance(d1, float):
        return ncdf(d1), ncdf(d2), ncdf(-d1), ncdf(-d2)
    n1, n2 = _ncdf_decimal(d1, digits), _ncdf_decimal(d2, digits)
    return n1, n2, 1 - n1, 1 - n2


def _kind(kind: str) -> str:
    if kind not in ("C", "P"):
        raise ValueError(f"kind must be 'C' or 'P', not {kind!r}")
    return kind


def price(fwd, strike, sigma, t, kind: str, *, unit: str = "coin", digits: int = 50):
    """Black-76 price of a call ("C") or put ("P"), in coin (USD price / F) or "usd"."""
    _kind(kind)
    if unit not in ("coin", "usd"):
        raise ValueError(f"unit must be 'coin' or 'usd', not {unit!r}")
    n1, n2, m1, m2 = _n_pair(fwd, strike, sigma, t, digits)
    if isinstance(n1, Fraction):
        fwd, strike = Fraction(fwd), Fraction(strike)
    usd = fwd * n1 - strike * n2 if kind == "C" else strike * m2 - fwd * m1
    return usd if unit == "usd" else usd / fwd


def delta(fwd, strike, sigma, t, kind: str, *, digits: int = 50):
    """Black-76 forward delta: N(d1) for a call, N(d1) - 1 for a put (not premium-adjusted)."""
    _kind(kind)
    d1, _ = d1_d2(fwd, strike, sigma, t, digits=digits)
    if isinstance(d1, float):
        return ncdf(d1) if kind == "C" else -ncdf(-d1)
    n1 = _ncdf_decimal(d1, digits)
    return n1 if kind == "C" else n1 - 1

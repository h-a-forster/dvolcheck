"""Black-76 and coin-margined (inverse) option Greeks, exact-rational parity, and Deribit delta-cutoff audit.

Every formula function is generic in its number type: pass `fractions.Fraction` (or `int`, coerced to
`Fraction`) for the exact reference path, or `float` for speed. Mixing `float` and `Fraction` raises
`GreeksError` so exact callers never lose precision silently.

Deribit options are inverse (coin-margined): prices are quoted in coin (`V_coin = V_usd / F`) while
Deribit's published `greeks.{delta,gamma,vega,theta,rho}` follow undiscounted Black-76 / Black-Scholes
(r = 0) USD conventions:
- Black-76 forward delta:        `delta_b76 = N(d1)` (C), `N(d1) - 1 = -N(-d1)` (P); `delta_C - delta_P = 1`.
- Coin-margined (premium-adj):   `delta_prem_adj = delta_b76 - V_coin = +(K/F) N(d2)` (C),
                                 `-(K/F) N(-d2)` (P); `delta_C - delta_P = K/F`.
  Equivalently `F * d(V_coin)/dF`, the coin-space hedge ratio in underlying units (for calls, smaller in
  magnitude than `delta_b76`; for puts, larger in magnitude than `|delta_b76|` because paying put premium
  in coin adds negative underlying exposure).
- Black-76 gamma (USD):          `phi(d1) / (F * sigma * sqrt(t))` (identical for C and P).
- Coin-margined gamma:           `d(delta_prem_adj)/dF = gamma_b76 - delta_prem_adj / F`.
- Vega (USD per +1% IV):         `F * phi(d1) * sqrt(t) / 100` (`vega_coin = vega_usd / F`).
- Theta (USD per calendar day):  `-F * phi(d1) * sigma / (2 * sqrt(t) * days_per_year)`.
- Rho (BS r=0, USD per +1% r):   `+K * t * N(d2) / 100` (C), `-K * t * N(-d2) / 100` (P).
"""

from __future__ import annotations

import datetime as dt
import decimal
import json
import math
import statistics as st
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from fractions import Fraction
from pathlib import Path
from typing import Any

from . import black, book, recipe, replay
from .deribit_rest import Client

UTC = dt.UTC
SECONDS_PER_DAY = 86400
DEFAULT_DAYS_PER_YEAR = 365


class GreeksError(ValueError):
    """Invalid input to an option-Greeks calculation."""


def _validate_kind(kind: str) -> str:
    if kind not in ("C", "P"):
        raise GreeksError(f"kind must be 'C' or 'P', not {kind!r}")
    return kind


def _prepare_inputs(fwd, strike, sigma, t):
    """Validate positive finite inputs and dispatch to either fast float or exact Fraction path."""
    vals = (fwd, strike, sigma, t)
    if any(isinstance(v, bool) for v in vals):
        raise GreeksError(f"booleans are not valid numeric inputs: {vals!r}")
    has_float = any(isinstance(v, float) for v in vals)
    has_exact = any(isinstance(v, (Fraction, decimal.Decimal)) for v in vals)
    if has_float and has_exact:
        raise GreeksError("cannot mix float with Fraction/Decimal; pass all floats/ints or all Fractions/ints")
    if has_float:
        f_v, k_v, s_v, t_v = float(fwd), float(strike), float(sigma), float(t)
        if not (
            math.isfinite(f_v)
            and math.isfinite(k_v)
            and math.isfinite(s_v)
            and math.isfinite(t_v)
            and f_v > 0.0
            and k_v > 0.0
            and s_v > 0.0
            and t_v > 0.0
        ):
            raise GreeksError(f"need finite F, K, sigma, t > 0, got {fwd}, {strike}, {sigma}, {t}")
        return True, f_v, k_v, s_v, t_v
    if any(isinstance(v, decimal.Decimal) and not v.is_finite() for v in vals):
        raise GreeksError(f"need finite F, K, sigma, t > 0, got {fwd}, {strike}, {sigma}, {t}")
    f_v, k_v, s_v, t_v = (Fraction(v) for v in vals)
    if not (f_v > 0 and k_v > 0 and s_v > 0 and t_v > 0):
        raise GreeksError(f"need finite F, K, sigma, t > 0, got {fwd}, {strike}, {sigma}, {t}")
    return False, f_v, k_v, s_v, t_v


def _sqrt_exact(x: Fraction, digits: int) -> Fraction:
    with decimal.localcontext() as c:
        c.prec = digits + 10
        return Fraction((decimal.Decimal(x.numerator) / decimal.Decimal(x.denominator)).sqrt())


@dataclass(frozen=True)
class OptionGreeks:
    """Complete Black-76 and coin-margined Greeks for one European inverse option (r = 0)."""

    price_coin: Any
    price_usd: Any
    delta_b76: Any
    delta_prem_adj: Any
    delta_coin_per_usd: Any
    delta_sym_shrink: Any
    gamma_b76: Any
    gamma_prem_adj: Any
    vega_usd: Any
    vega_coin: Any
    theta_usd: Any
    theta_coin: Any
    rho_bs: Any
    rho_b76: Any


def compute_greeks(
    fwd,
    strike,
    sigma,
    t,
    kind: str,
    *,
    days_per_year=DEFAULT_DAYS_PER_YEAR,
    scale=100,
    digits: int = 50,
) -> OptionGreeks:
    """Evaluate all Black-76 and coin-margined Greeks from a single (d1, d2, N, phi) pass."""
    _validate_kind(kind)
    use_float, f_v, k_v, s_v, t_v = _prepare_inputs(fwd, strike, sigma, t)
    if isinstance(days_per_year, bool) or isinstance(scale, bool):
        raise GreeksError(f"days_per_year and scale must be numeric, not bool: {days_per_year!r}, {scale!r}")
    if use_float:
        dpy, sc = float(days_per_year), float(scale)
        if not (math.isfinite(dpy) and math.isfinite(sc) and dpy > 0.0 and sc > 0.0):
            raise GreeksError(f"days_per_year and scale must be finite and > 0, got {days_per_year}, {scale}")
    else:
        if any(isinstance(v, float) for v in (days_per_year, scale)):
            raise GreeksError("cannot mix float days_per_year/scale with exact Fraction/Decimal inputs")
        if any(isinstance(v, decimal.Decimal) and not v.is_finite() for v in (days_per_year, scale)):
            raise GreeksError(f"days_per_year and scale must be finite and > 0, got {days_per_year}, {scale}")
        dpy, sc = Fraction(days_per_year), Fraction(scale)
        if dpy <= 0 or sc <= 0:
            raise GreeksError(f"days_per_year and scale must be finite and > 0, got {days_per_year}, {scale}")

    d1, d2 = black.d1_d2(f_v, k_v, s_v, t_v, digits=digits)
    if use_float:
        sqrt_t = math.sqrt(t_v)
        n1 = black.ncdf(d1)
        n2 = black.ncdf(d2)
        m1 = black.ncdf(-d1)
        m2 = black.ncdf(-d2)
        phi1 = black.npdf(d1)
        two = 2.0
    else:
        sqrt_t = _sqrt_exact(t_v, digits)
        n1 = black.ncdf(d1, digits=digits)
        n2 = black.ncdf(d2, digits=digits)
        m1 = Fraction(1) - n1
        m2 = Fraction(1) - n2
        phi1 = black.npdf(d1, digits=digits)
        two = Fraction(2)

    if kind == "C":
        price_usd = f_v * n1 - k_v * n2
        price_coin = price_usd / f_v
        d_b76 = n1
        d_pa = (k_v / f_v) * n2  # identically equals d_b76 - price_coin
        d_sym = d_b76 - price_coin
        r_bs = k_v * t_v * n2 / sc
    else:
        price_usd = k_v * m2 - f_v * m1
        price_coin = price_usd / f_v
        d_b76 = -m1 if use_float else n1 - Fraction(1)
        d_pa = -(k_v / f_v) * m2  # identically equals d_b76 - price_coin
        d_sym = d_b76 + price_coin
        r_bs = -k_v * t_v * m2 / sc

    d_coin_usd = d_pa / f_v
    g_b76 = phi1 / (f_v * s_v * sqrt_t)
    g_pa = g_b76 - d_pa / f_v
    v_coin = phi1 * sqrt_t / sc
    v_usd = f_v * v_coin
    th_coin = -(phi1 * s_v) / (two * sqrt_t * dpy)
    th_usd = f_v * th_coin
    r_b76 = -t_v * price_usd / sc

    return OptionGreeks(
        price_coin=price_coin,
        price_usd=price_usd,
        delta_b76=d_b76,
        delta_prem_adj=d_pa,
        delta_coin_per_usd=d_coin_usd,
        delta_sym_shrink=d_sym,
        gamma_b76=g_b76,
        gamma_prem_adj=g_pa,
        vega_usd=v_usd,
        vega_coin=v_coin,
        theta_usd=th_usd,
        theta_coin=th_coin,
        rho_bs=r_bs,
        rho_b76=r_b76,
    )


def delta_b76(fwd, strike, sigma, t, kind: str, *, digits: int = 50):
    """Black-76 forward delta: N(d1) for a call, N(d1) - 1 for a put."""
    _validate_kind(kind)
    use_float, f_v, k_v, s_v, t_v = _prepare_inputs(fwd, strike, sigma, t)
    d1, _ = black.d1_d2(f_v, k_v, s_v, t_v, digits=digits)
    if use_float:
        return black.ncdf(d1) if kind == "C" else -black.ncdf(-d1)
    n1 = black.ncdf(d1, digits=digits)
    return n1 if kind == "C" else n1 - Fraction(1)


def delta_premium_adjusted(fwd, strike, sigma, t, kind: str, *, digits: int = 50):
    """Coin-margined (premium-adjusted) delta: delta_b76 - V_coin = +(K/F) N(d2) (C), -(K/F) N(-d2) (P)."""
    _validate_kind(kind)
    use_float, f_v, k_v, s_v, t_v = _prepare_inputs(fwd, strike, sigma, t)
    _, d2 = black.d1_d2(f_v, k_v, s_v, t_v, digits=digits)
    if use_float:
        return (k_v / f_v) * black.ncdf(d2) if kind == "C" else -(k_v / f_v) * black.ncdf(-d2)
    n2 = black.ncdf(d2, digits=digits)
    return (k_v / f_v) * n2 if kind == "C" else -(k_v / f_v) * (Fraction(1) - n2)


def delta_symmetric_shrink(fwd, strike, sigma, t, kind: str, *, digits: int = 50):
    """Symmetric magnitude-shrink delta: delta_b76 - C_coin (C), delta_b76 + P_coin (P).

    Included to contrast the common put-sign mistake against true coin-margined delta (`delta_b76 - V_coin`).
    """
    return compute_greeks(fwd, strike, sigma, t, kind, digits=digits).delta_sym_shrink


def gamma_b76(fwd, strike, sigma, t, *, digits: int = 50):
    """Black-76 gamma: phi(d1) / (F * sigma * sqrt(t)) (USD delta change per $1 move in F)."""
    use_float, f_v, k_v, s_v, t_v = _prepare_inputs(fwd, strike, sigma, t)
    d1, _ = black.d1_d2(f_v, k_v, s_v, t_v, digits=digits)
    if use_float:
        return black.npdf(d1) / (f_v * s_v * math.sqrt(t_v))
    return black.npdf(d1, digits=digits) / (f_v * s_v * _sqrt_exact(t_v, digits))


def gamma_premium_adjusted(fwd, strike, sigma, t, kind: str, *, digits: int = 50):
    """Coin-margined gamma: d(delta_prem_adj)/dF = gamma_b76 - delta_prem_adj / F."""
    return compute_greeks(fwd, strike, sigma, t, kind, digits=digits).gamma_prem_adj


def vega(fwd, strike, sigma, t, *, scale=100, unit: str = "usd", digits: int = 50):
    """Undiscounted Black-76 vega: F * phi(d1) * sqrt(t) / scale ('usd') or divided by F ('coin')."""
    if unit not in ("usd", "coin"):
        raise GreeksError(f"unit must be 'usd' or 'coin', not {unit!r}")
    g = compute_greeks(fwd, strike, sigma, t, "C", scale=scale, digits=digits)
    return g.vega_usd if unit == "usd" else g.vega_coin


def theta(fwd, strike, sigma, t, *, days_per_year=DEFAULT_DAYS_PER_YEAR, unit: str = "usd", digits: int = 50):
    """Undiscounted Black-76 theta per calendar day: -F * phi(d1) * sigma / (2 * sqrt(t) * days_per_year)."""
    if unit not in ("usd", "coin"):
        raise GreeksError(f"unit must be 'usd' or 'coin', not {unit!r}")
    g = compute_greeks(fwd, strike, sigma, t, "C", days_per_year=days_per_year, digits=digits)
    return g.theta_usd if unit == "usd" else g.theta_coin


def rho_bs(fwd, strike, sigma, t, kind: str, *, scale=100, digits: int = 50):
    """Spot Black-Scholes (r = 0) rho per +1% rate: +K*t*N(d2)/scale (C), -K*t*N(-d2)/scale (P)."""
    return compute_greeks(fwd, strike, sigma, t, kind, scale=scale, digits=digits).rho_bs


def rho_b76(fwd, strike, sigma, t, kind: str, *, scale=100, digits: int = 50):
    """Black-76 futures-option rho per +1% rate: -t * V_usd / scale."""
    return compute_greeks(fwd, strike, sigma, t, kind, scale=scale, digits=digits).rho_b76


# --- live Deribit chain capture & published-Greeks audit -------------------------------------------


def _err_summary(diffs: Sequence[float], *, rel_base: Sequence[float] | None = None) -> dict[str, Any]:
    if not diffs:
        return {"n": 0}
    abs_d = sorted(abs(d) for d in diffs)
    n = len(abs_d)
    out: dict[str, Any] = {
        "n": n,
        "bias": st.fmean(diffs),
        "mae": st.fmean(abs_d),
        "median_abs": abs_d[n // 2],
        "p95_abs": abs_d[int(0.95 * (n - 1))],
        "max_abs": abs_d[-1],
    }
    if rel_base is not None:
        rels = [abs(d) / abs(b) for d, b in zip(diffs, rel_base, strict=True) if abs(b) > 1e-12]
        if rels:
            rels.sort()
            out["median_rel"] = rels[len(rels) // 2]
            out["p95_rel"] = rels[int(0.95 * (len(rels) - 1))]
    return out


def capture_live_chain(
    client: Client,
    currencies: Sequence[str] = ("BTC", "ETH"),
    *,
    out_path: Path | None = None,
) -> dict[str, Any]:
    """Capture near+far DVOL option chains with Deribit published `public/ticker` Greeks & live DVOL."""
    captured_utc = dt.datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    result: dict[str, Any] = {"captured_utc": captured_utc, "currencies": {}}

    for cur in currencies:
        now_s = int(dt.datetime.now(UTC).timestamp())
        now_ms = now_s * 1000
        dvol_res = client.get(
            "public/get_volatility_index_data",
            {
                "currency": cur,
                "resolution": "1",
                "start_timestamp": now_ms - 60_000,
                "end_timestamp": now_ms,
            },
        )
        dvol_rows = dvol_res.get("data", [])
        latest_dvol = {"timestamp_ms": int(dvol_rows[-1][0]), "close": float(dvol_rows[-1][4])} if dvol_rows else None

        summaries = client.get("public/get_book_summary_by_currency", {"currency": cur, "kind": "option"})
        by_exp: dict[int, list[dict[str, Any]]] = {}
        for row in summaries:
            name = row.get("instrument_name", "")
            try:
                _, exp_s, _, _ = replay.parse_instrument(name)
            except (ValueError, KeyError, IndexError):
                continue
            by_exp.setdefault(exp_s, []).append(row)

        near, far = recipe.select_expiries(now_s, by_exp)
        if near is None or far is None:
            raise GreeksError(f"{cur}: could not select near/far expiries from {len(by_exp)} expiries")

        options: list[dict[str, Any]] = []
        for exp_s in (near, far):
            exp_rows = sorted(
                by_exp[exp_s], key=lambda r: (int(r["instrument_name"].split("-")[2]), r["instrument_name"])
            )
            for row in exp_rows:
                name = row["instrument_name"]
                tk = client.get("public/ticker", {"instrument_name": name})
                g = tk.get("greeks") or {}
                if tk.get("mark_iv") is None or tk.get("underlying_price") is None:
                    continue
                if float(tk["mark_iv"]) <= 0 or float(tk["underlying_price"]) <= 0:
                    continue
                options.append(
                    {
                        "instrument_name": name,
                        "expiry_s": exp_s,
                        "timestamp_ms": int(tk["timestamp"]),
                        "underlying_price": float(tk["underlying_price"]),
                        "underlying_index": tk.get("underlying_index"),
                        "index_price": float(tk["index_price"]),
                        "mark_price": float(tk["mark_price"]),
                        "mark_iv": float(tk["mark_iv"]),
                        "interest_rate": float(tk.get("interest_rate", 0.0)),
                        "best_bid_price": None
                        if tk.get("best_bid_price") in (None, 0)
                        else float(tk["best_bid_price"]),
                        "best_bid_amount": float(tk.get("best_bid_amount", 0.0)),
                        "best_ask_price": None
                        if tk.get("best_ask_price") in (None, 0)
                        else float(tk["best_ask_price"]),
                        "best_ask_amount": float(tk.get("best_ask_amount", 0.0)),
                        "greeks": {
                            k: None if g.get(k) is None else float(g[k])
                            for k in ("delta", "gamma", "vega", "theta", "rho")
                        },
                    }
                )

        result["currencies"][cur] = {
            "snapshot_s": now_s,
            "near_expiry_s": near,
            "far_expiry_s": far,
            "near_expiry_utc": dt.datetime.fromtimestamp(near, UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "far_expiry_utc": dt.datetime.fromtimestamp(far, UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "published_dvol": latest_dvol,
            "n_options": len(options),
            "options": options,
        }

    if out_path is not None:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    return result


def _eval_chain_dvol_for_delta_mode(
    options: Sequence[Mapping[str, Any]],
    now_s: int,
    near: int,
    far: int,
    cfg: book.Config,
    delta_mode: str,
) -> tuple[float, dict[int, set[tuple[int, str]]], dict[int, float]]:
    """Compute DVOL.Raw on a captured ticker snapshot under a chosen delta definition."""
    sp = cfg.s["spread"]
    st_cfg = cfg.s["strikes"]
    day_count = cfg.s["time"]["day_count"]

    by_exp: dict[int, list[Mapping[str, Any]]] = {near: [], far: []}
    for o in options:
        exp_s = int(o["expiry_s"])
        if exp_s in by_exp:
            by_exp[exp_s].append(o)

    exp_results: list[book.ExpiryResult] = []
    kept_keys: dict[int, set[tuple[int, str]]] = {}
    fwds: dict[int, float] = {}

    for exp_s in (near, far):
        t_yr = float(recipe.year_fraction(exp_s - now_s, day_count=day_count))
        mids: dict[float, list[float | None]] = {}
        rows_p = []
        underlyings: list[float] = []
        for o in by_exp[exp_s]:
            _, _, strike_i, kind = replay.parse_instrument(o["instrument_name"])
            k = float(strike_i)
            mk = float(o["mark_price"])
            up = float(o["underlying_price"])
            iv = float(o["mark_iv"]) / 100.0
            underlyings.append(up)
            bid, ask = o.get("best_bid_price"), o.get("best_ask_price")
            if bid is not None and ask is not None:
                bv, av = float(bid), float(ask)
                if not (math.isfinite(bv) and math.isfinite(av)) or bv < 0.0 or av < 0.0:
                    raise GreeksError(f"invalid bid/ask ({bid!r}, {ask!r}) for {o['instrument_name']}")
                if bv <= av and not recipe.is_wide(bv, av, **sp):
                    mid = (bv + av) / 2.0
                    price = mid
                else:
                    mid = None
                    price = mk
            else:
                mid = None
                price = mk
            pair = mids.setdefault(k, [None, None])
            pair[kind == "P"] = mid
            rows_p.append((strike_i, k, kind, price, mk, iv, up, o["greeks"]["delta"], int(o["timestamp_ms"])))

        fb = st.median(underlyings)
        fwd = recipe.forward(
            {k: tuple(v) for k, v in mids.items()},
            min_full_strikes=cfg.s["forward"]["min_full_strikes"],
            fallback=fb,
        )
        fwds[exp_s] = fwd

        opts_map: dict[float, dict[str, tuple[float, float]]] = {}
        for _si, k, kind, price, _mk, iv, up, pub_d, ts_ms in rows_p:
            t_opt = (exp_s - ts_ms / 1000.0) / (365.0 * SECONDS_PER_DAY)
            if delta_mode == "published":
                d = float(pub_d)
            elif delta_mode == "b76":
                d = delta_b76(up, k, iv, t_opt, kind)
            elif delta_mode == "b76_fwd":
                d = delta_b76(fwd, k, iv, t_yr, kind)
            elif delta_mode == "prem_adj":
                d = delta_premium_adjusted(up, k, iv, t_opt, kind)
            elif delta_mode == "sym_shrink":
                d = delta_symmetric_shrink(up, k, iv, t_opt, kind)
            else:
                raise GreeksError(f"unknown delta_mode {delta_mode!r}")
            opts_map.setdefault(k, {})[kind] = (price, d)

        prices, cutoff = recipe.strike_prices(
            opts_map,
            fwd,
            delta_cutoff=st_cfg["delta_cutoff"],
            delta_inclusive=st_cfg["delta_inclusive"],
            abs_put_delta=st_cfg["abs_put_delta"],
        )
        kept: set[tuple[int, str]] = set()
        for k_kept, _ in prices:
            ki = int(round(k_kept))
            if k_kept < cutoff:
                kept.add((ki, "P"))
            elif k_kept > cutoff:
                kept.add((ki, "C"))
            else:
                for kd in ("C", "P"):
                    if kd in opts_map[k_kept] and not recipe.delta_discarded(
                        opts_map[k_kept][kd][1],
                        cutoff=st_cfg["delta_cutoff"],
                        inclusive=st_cfg["delta_inclusive"],
                        absolute=st_cfg["abs_put_delta"] or kd == "C",
                    ):
                        kept.add((ki, kd))
        kept_keys[exp_s] = kept
        v = recipe.expiry_variance(prices, fwd, cutoff, t_yr)
        exp_results.append(book.ExpiryResult(exp_s, t_yr, fwd, cutoff, prices, v, Counter()))

    r1, r2 = exp_results
    target = float(Fraction(cfg.s["expiries"]["target_days"], 365))
    v30 = recipe.interpolate(r1.t, r1.variance, r2.t, r2.variance, target=target)
    return float(recipe.dvol_raw(v30)), kept_keys, fwds


def audit_live_snapshot(
    snapshot: Mapping[str, Any],
    cfg: book.Config,
    *,
    exact_check: bool = True,
    exact_sample_per_currency: int = 20,
    return_rows: bool = False,
) -> dict[str, Any]:
    """Compare Black-76 vs coin-margined Greeks against Deribit published `public/ticker` Greeks."""
    out: dict[str, Any] = {"captured_utc": snapshot.get("captured_utc"), "currencies": {}}

    for cur, block in snapshot["currencies"].items():
        opts = block["options"]
        now_s = int(block["snapshot_s"])
        near = int(block["near_expiry_s"])
        far = int(block["far_expiry_s"])

        diffs: dict[str, list[float]] = {
            "mark_b76_365": [],
            "delta_b76_365": [],
            "delta_b76_36525": [],
            "delta_prem_adj": [],
            "delta_prem_adj_calls": [],
            "delta_prem_adj_puts": [],
            "delta_sym_shrink": [],
            "gamma_b76_365": [],
            "gamma_prem_adj": [],
            "vega_usd_365": [],
            "vega_usd_36525": [],
            "vega_coin": [],
            "theta_usd_365": [],
            "theta_usd_36525": [],
            "theta_coin": [],
            "rho_bs_365": [],
            "rho_b76_365": [],
        }
        bases: dict[str, list[float]] = {
            "gamma_b76_365": [],
            "vega_usd_365": [],
            "theta_usd_365": [],
            "rho_bs_365": [],
        }
        call_put_parity_pub: list[float] = []
        by_exp_strike: dict[tuple[int, int], dict[str, Mapping[str, Any]]] = {}
        detail_rows: list[dict[str, Any]] = []
        iv_floor_within = {"delta": 0, "vega": 0, "theta": 0, "total": 0}

        for o in opts:
            _, exp_s, strike_i, kind = replay.parse_instrument(o["instrument_name"])
            ts_ms = int(o["timestamp_ms"])
            rem_s = exp_s - ts_ms / 1000.0
            if rem_s <= 0:
                continue
            f_v = float(o["underlying_price"])
            k_v = float(strike_i)
            iv = float(o["mark_iv"]) / 100.0
            t_365 = rem_s / (365.0 * SECONDS_PER_DAY)
            t_36525 = rem_s / (365.25 * SECONDS_PER_DAY)

            g365 = compute_greeks(f_v, k_v, iv, t_365, kind, days_per_year=365)
            g36525 = compute_greeks(f_v, k_v, iv, t_36525, kind, days_per_year=365.25)
            pub_g = o["greeks"]
            pub_mark = float(o["mark_price"])

            diffs["mark_b76_365"].append(g365.price_coin - pub_mark)

            if pub_g.get("delta") is not None:
                pd = float(pub_g["delta"])
                diffs["delta_b76_365"].append(g365.delta_b76 - pd)
                diffs["delta_b76_36525"].append(g36525.delta_b76 - pd)
                diffs["delta_prem_adj"].append(g365.delta_prem_adj - pd)
                diffs["delta_sym_shrink"].append(g365.delta_sym_shrink - pd)
                if kind == "C":
                    diffs["delta_prem_adj_calls"].append(g365.delta_prem_adj - pd)
                else:
                    diffs["delta_prem_adj_puts"].append(g365.delta_prem_adj - pd)

            if pub_g.get("gamma") is not None:
                pg = float(pub_g["gamma"])
                diffs["gamma_b76_365"].append(g365.gamma_b76 - pg)
                diffs["gamma_prem_adj"].append(g365.gamma_prem_adj - pg)
                bases["gamma_b76_365"].append(pg)

            if pub_g.get("vega") is not None:
                pv = float(pub_g["vega"])
                diffs["vega_usd_365"].append(g365.vega_usd - pv)
                diffs["vega_usd_36525"].append(g36525.vega_usd - pv)
                diffs["vega_coin"].append(g365.vega_coin - pv)
                bases["vega_usd_365"].append(pv)

            if pub_g.get("theta") is not None:
                pt = float(pub_g["theta"])
                diffs["theta_usd_365"].append(g365.theta_usd - pt)
                diffs["theta_usd_36525"].append(g36525.theta_usd - pt)
                diffs["theta_coin"].append(g365.theta_coin - pt)
                bases["theta_usd_365"].append(pt)

            if pub_g.get("rho") is not None:
                pr = float(pub_g["rho"])
                diffs["rho_bs_365"].append(g365.rho_bs - pr)
                diffs["rho_b76_365"].append(g365.rho_b76 - pr)
                bases["rho_bs_365"].append(pr)

            # Check whether residual fits within +/-0.005% mark_iv rounding plus print / F-jitter tolerance
            # (strict 5-decimal print rounding is 5e-6; vega/theta allow 5e-4 USD for $0.01 F / timestamp jitter)
            if all(pub_g.get(k) is not None for k in ("delta", "vega", "theta")) and iv > 0.001:
                g_lo = compute_greeks(f_v, k_v, iv - 5e-5, t_365, kind)
                g_hi = compute_greeks(f_v, k_v, iv + 5e-5, t_365, kind)
                iv_floor_within["total"] += 1
                if abs(g365.delta_b76 - float(pub_g["delta"])) <= abs(g_hi.delta_b76 - g_lo.delta_b76) / 2.0 + 1.5e-5:
                    iv_floor_within["delta"] += 1
                if abs(g365.vega_usd - float(pub_g["vega"])) <= abs(g_hi.vega_usd - g_lo.vega_usd) / 2.0 + 5e-4:
                    iv_floor_within["vega"] += 1
                if abs(g365.theta_usd - float(pub_g["theta"])) <= abs(g_hi.theta_usd - g_lo.theta_usd) / 2.0 + 5e-4:
                    iv_floor_within["theta"] += 1

            by_exp_strike.setdefault((exp_s, strike_i), {})[kind] = o
            if return_rows:
                detail_rows.append(
                    {
                        "instrument_name": o["instrument_name"],
                        "expiry_s": exp_s,
                        "strike": strike_i,
                        "kind": kind,
                        "moneyness": strike_i / f_v,
                        "mark_price": pub_mark,
                        "mark_iv": float(o["mark_iv"]),
                        "pub_delta": pub_g.get("delta"),
                        "b76_delta": g365.delta_b76,
                        "prem_adj_delta": g365.delta_prem_adj,
                        "sym_shrink_delta": g365.delta_sym_shrink,
                        "pub_gamma": pub_g.get("gamma"),
                        "b76_gamma": g365.gamma_b76,
                        "prem_adj_gamma": g365.gamma_prem_adj,
                        "pub_vega": pub_g.get("vega"),
                        "b76_vega": g365.vega_usd,
                        "pub_theta": pub_g.get("theta"),
                        "b76_theta": g365.theta_usd,
                        "pub_rho": pub_g.get("rho"),
                        "bs_rho": g365.rho_bs,
                        "b76_rho": g365.rho_b76,
                    }
                )

        for pair in by_exp_strike.values():
            if "C" in pair and "P" in pair:
                dc = pair["C"]["greeks"].get("delta")
                dp = pair["P"]["greeks"].get("delta")
                if dc is not None and dp is not None:
                    call_put_parity_pub.append((float(dc) - float(dp)) - 1.0)

        # Exact Fraction vs float parity check on evenly spaced sample of live options
        parity_max: dict[str, float] = {}
        if exact_check and opts:
            step = max(1, len(opts) // max(1, exact_sample_per_currency))
            sample = opts[::step][:exact_sample_per_currency]
            fields = (
                "price_coin",
                "delta_b76",
                "delta_prem_adj",
                "gamma_b76",
                "gamma_prem_adj",
                "vega_usd",
                "theta_usd",
                "rho_bs",
            )
            parity_max = {f: 0.0 for f in fields}
            for o in sample:
                _, exp_s, strike_i, kind = replay.parse_instrument(o["instrument_name"])
                rem_ms = exp_s * 1000 - int(o["timestamp_ms"])
                if rem_ms <= 0:
                    continue
                t_ex = Fraction(rem_ms, 365 * SECONDS_PER_DAY * 1000)
                f_ex = Fraction(str(o["underlying_price"]))
                k_ex = Fraction(strike_i)
                s_ex = Fraction(str(o["mark_iv"])) / Fraction(100)
                g_ex = compute_greeks(f_ex, k_ex, s_ex, t_ex, kind)
                g_fl = compute_greeks(float(f_ex), float(k_ex), float(s_ex), float(t_ex), kind)
                # Verify exact rational identity on every sampled live option
                assert g_ex.delta_prem_adj == g_ex.delta_b76 - g_ex.price_coin
                assert g_ex.gamma_prem_adj == g_ex.gamma_b76 - g_ex.delta_prem_adj / f_ex
                for fld in fields:
                    err = abs(float(getattr(g_ex, fld)) - float(getattr(g_fl, fld)))
                    if err > parity_max[fld]:
                        parity_max[fld] = err

        # Live DVOL.Raw strike-inclusion comparison across delta definitions
        dvol_modes: dict[str, Any] = {}
        kept_by_mode: dict[str, dict[int, set[tuple[int, str]]]] = {}
        for mode in ("published", "b76", "b76_fwd", "prem_adj", "sym_shrink"):
            val, kept, fwds = _eval_chain_dvol_for_delta_mode(opts, now_s, near, far, cfg, mode)
            kept_by_mode[mode] = kept
            dvol_modes[mode] = {
                "dvol_raw": round(val, 6),
                "near_strikes": len(kept[near]),
                "far_strikes": len(kept[far]),
                "near_fwd": round(fwds[near], 2),
                "far_fwd": round(fwds[far], 2),
            }

        boundary_flips: dict[str, list[dict[str, Any]]] = {}
        for mode in ("b76", "b76_fwd", "prem_adj", "sym_shrink"):
            flips = []
            for label, exp_s in (("near", near), ("far", far)):
                pub_set = kept_by_mode["published"][exp_s]
                mod_set = kept_by_mode[mode][exp_s]
                for strike_i, kind in sorted(pub_set - mod_set):
                    flips.append({"expiry": label, "strike": strike_i, "kind": kind, "change": "dropped"})
                for strike_i, kind in sorted(mod_set - pub_set):
                    flips.append({"expiry": label, "strike": strike_i, "kind": kind, "change": "added"})
            boundary_flips[mode] = flips

        cur_out: dict[str, Any] = {
            "snapshot_s": now_s,
            "near_expiry_utc": block["near_expiry_utc"],
            "far_expiry_utc": block["far_expiry_utc"],
            "published_dvol": block.get("published_dvol"),
            "n_options": len(opts),
            "call_put_delta_parity_err": _err_summary(call_put_parity_pub),
            "iv_rounding_floor_capture": iv_floor_within,
            "greeks_vs_published": {
                "mark_price_b76_365": _err_summary(diffs["mark_b76_365"]),
                "delta_b76_365": _err_summary(diffs["delta_b76_365"]),
                "delta_b76_36525": _err_summary(diffs["delta_b76_36525"]),
                "delta_prem_adj": _err_summary(diffs["delta_prem_adj"]),
                "delta_prem_adj_calls": _err_summary(diffs["delta_prem_adj_calls"]),
                "delta_prem_adj_puts": _err_summary(diffs["delta_prem_adj_puts"]),
                "delta_sym_shrink": _err_summary(diffs["delta_sym_shrink"]),
                "gamma_b76_365": _err_summary(diffs["gamma_b76_365"], rel_base=bases["gamma_b76_365"]),
                "gamma_prem_adj": _err_summary(diffs["gamma_prem_adj"], rel_base=bases["gamma_b76_365"]),
                "vega_usd_365": _err_summary(diffs["vega_usd_365"], rel_base=bases["vega_usd_365"]),
                "vega_usd_36525": _err_summary(diffs["vega_usd_36525"], rel_base=bases["vega_usd_365"]),
                "vega_coin": _err_summary(diffs["vega_coin"]),
                "theta_usd_365": _err_summary(diffs["theta_usd_365"], rel_base=bases["theta_usd_365"]),
                "theta_usd_36525": _err_summary(diffs["theta_usd_36525"], rel_base=bases["theta_usd_365"]),
                "theta_coin": _err_summary(diffs["theta_coin"]),
                "rho_bs_365": _err_summary(diffs["rho_bs_365"], rel_base=bases["rho_bs_365"]),
                "rho_b76_365": _err_summary(diffs["rho_b76_365"], rel_base=bases["rho_bs_365"]),
            },
            "exact_vs_float_max_abs": parity_max,
            "dvol_raw_by_delta_mode": dvol_modes,
            "boundary_flips_vs_published": boundary_flips,
        }
        if return_rows:
            cur_out["rows"] = detail_rows
        out["currencies"][cur] = cur_out

    return out


# --- 2026-11-25 settlement-window delta-cutoff audit -----------------------------------------------


def _kept_strike_set(prices: Sequence[tuple[float, float]], cutoff: float) -> set[tuple[int, str]]:
    out: set[tuple[int, str]] = set()
    for k, _ in prices:
        ki = int(round(k))
        if k < cutoff:
            out.add((ki, "P"))
        elif k > cutoff:
            out.add((ki, "C"))
        else:
            out.add((ki, "ATM"))
    return out


def audit_nov25_delta_cutoff(
    live_dir: Path,
    raw_dir: Path,
    cfg_path: Path,
    *,
    currencies: Sequence[str] = ("BTC", "ETH"),
    exact_sample: int = 5,
    return_series: bool = False,
) -> dict[str, Any]:
    """Audit Black-76 vs true coin-margined vs symmetric-shrink delta cutoffs on 2026-11-25 settlement data."""
    cfg_f = book.load_config(cfg_path, num=float)
    cfg_e = book.load_config(cfg_path, num=Fraction)
    target_expiries = {"11DEC26", "25DEC26", "29JAN27"}
    t0 = int(dt.datetime(2026, 11, 25, 7, 0, tzinfo=UTC).timestamp())
    t1 = int(dt.datetime(2026, 11, 25, 8, 0, tzinfo=UTC).timestamp())
    modes = ("b76_underlying", "b76_fwd", "prem_adj", "prem_adj_shrink")

    out: dict[str, Any] = {"date": "2026-11-25", "window_utc": "07:00-08:00", "currencies": {}}

    for cur in currencies:
        pub = replay.load_published_csv(raw_dir / cur / "r1" / "2026-11-25.csv.gz")
        snaps = list(replay.iter_snapshots(live_dir / f"options-{cur}.ndjson", expiries=target_expiries))

        mode_series: dict[str, dict[str, list]] = {}
        mode_kept: dict[str, list[tuple[set[tuple[int, str]], set[tuple[int, str]]]]] = {m: [] for m in modes}

        for mode in modes:
            times: list[int] = []
            raws: list[float] = []
            for snap in snaps:
                val, r1, r2, _ = replay.snapshot_dvol_raw(snap, cfg_f, delta_mode=mode, use_server_time=True)
                times.append(snap.t_server_s)
                raws.append(float(val))
                mode_kept[mode].append((_kept_strike_set(r1.prices, r1.cutoff), _kept_strike_set(r2.prices, r2.cutoff)))
            seed = pub.get(times[0]) if times else None
            em = recipe.ema(raws, period=240, form="a", seed=seed)
            st_eval = replay.tracking_stats(times, em, pub, t0, t1)
            mode_series[mode] = {"times": times, "raw": raws, "ema": em, "stats": asdict(st_eval)}

        # Strike-level inclusion flip analysis relative to b76_underlying inside [07:00, 08:00)
        base_times = mode_series["b76_underlying"]["times"]
        flips_by_mode: dict[str, dict[str, Any]] = {}
        for mode in ("b76_fwd", "prem_adj", "prem_adj_shrink"):
            dropped: Counter[str] = Counter()
            added: Counter[str] = Counter()
            n_win = 0
            n_any_diff = 0
            for idx_s, ts in enumerate(base_times):
                if not (t0 <= ts < t1):
                    continue
                n_win += 1
                diff_here = False
                for exp_lbl, pos in (("near", 0), ("far", 1)):
                    b_set = mode_kept["b76_underlying"][idx_s][pos]
                    m_set = mode_kept[mode][idx_s][pos]
                    for k_i, kd in b_set - m_set:
                        dropped[f"{exp_lbl}:{k_i}-{kd}"] += 1
                        diff_here = True
                    for k_i, kd in m_set - b_set:
                        added[f"{exp_lbl}:{k_i}-{kd}"] += 1
                        diff_here = True
                if diff_here:
                    n_any_diff += 1
            flips_by_mode[mode] = {
                "n_window_snaps": n_win,
                "snaps_with_strike_diff": n_any_diff,
                "dropped_strike_seconds": dict(dropped.most_common()),
                "added_strike_seconds": dict(added.most_common()),
            }

        # Exact Fraction vs float check on live settlement snapshots for b76_underlying and prem_adj
        exact_checks: list[dict[str, Any]] = []
        if exact_sample > 0 and snaps:
            win_snaps = [s for s in snaps if t0 <= s.t_server_s < t1]
            step = max(1, len(win_snaps) // exact_sample)
            for snap in win_snaps[::step][:exact_sample]:
                row_chk: dict[str, Any] = {
                    "utc": dt.datetime.fromtimestamp(snap.t_server_s, UTC).strftime("%H:%M:%S"),
                }
                for dm in ("b76_underlying", "prem_adj"):
                    ve, _, _, _ = replay.snapshot_dvol_raw(snap, cfg_e, delta_mode=dm, use_server_time=True)
                    vf, _, _, _ = replay.snapshot_dvol_raw(snap, cfg_f, delta_mode=dm, use_server_time=True)
                    row_chk[f"{dm}_abs_diff"] = abs(float(ve) - float(vf))
                exact_checks.append(row_chk)

        cur_doc: dict[str, Any] = {
            "n_snapshots": len(snaps),
            "modes": {m: mode_series[m]["stats"] for m in modes},
            "strike_flips_vs_b76": flips_by_mode,
            "exact_vs_float_checks": exact_checks,
        }
        if return_series:
            cur_doc["series"] = {
                "times": base_times,
                "pub": [pub.get(t) for t in base_times],
                **{f"ema_{m}": [round(x, 6) for x in mode_series[m]["ema"]] for m in modes},
            }
        out["currencies"][cur] = cur_doc

    return out

"""greeks.py: exact-rational Black-76 & coin-margined Greeks, finite-diff checks, parity, and CLI audit."""

from __future__ import annotations

import datetime as dt
import json
import math
import threading
import urllib.parse
from fractions import Fraction as F
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from dvolcheck import black, book, greeks
from dvolcheck.__main__ import main

UTC = dt.UTC
CONFIG = Path(__file__).resolve().parents[1] / "configs" / "recipe_v2023.toml"


@pytest.mark.parametrize("x", [-4.0, -1.5, 0.0, 0.7, 2.5])
def test_npdf_float_and_fraction_agree(x):
    expected = math.exp(-0.5 * x * x) / math.sqrt(2.0 * math.pi)
    assert black.npdf(x) == pytest.approx(expected, rel=1e-14, abs=1e-16)
    ex = black.npdf(F(str(x)))
    assert isinstance(ex, F)
    assert float(ex) == pytest.approx(expected, rel=1e-14, abs=1e-16)
    assert black.npdf(F(str(-x))) == ex
    assert black.npdf(F(25)) == F(0)


def test_exact_algebraic_identities_and_float_parity():
    fwd = F("44218.51")
    sigma = F("0.671")
    t = F(42, 365)

    for strike in (F(30000), F(44000), F(69000)):
        gc = greeks.compute_greeks(fwd, strike, sigma, t, "C")
        gp = greeks.compute_greeks(fwd, strike, sigma, t, "P")

        # Exact Fraction types throughout
        assert isinstance(gc.delta_b76, F)
        assert isinstance(gc.delta_prem_adj, F)
        assert isinstance(gc.gamma_b76, F)
        assert isinstance(gc.vega_usd, F)
        assert isinstance(gc.theta_usd, F)
        assert isinstance(gc.rho_bs, F)

        # Exact Black-76 and coin-margined identities (zero rounding error on Fraction)
        assert gc.price_coin - gp.price_coin == F(1) - strike / fwd
        assert gc.delta_b76 - gp.delta_b76 == F(1)
        assert gc.delta_prem_adj == gc.delta_b76 - gc.price_coin
        assert gp.delta_prem_adj == gp.delta_b76 - gp.price_coin
        assert gc.delta_prem_adj - gp.delta_prem_adj == strike / fwd
        assert gc.gamma_b76 == gp.gamma_b76
        assert gc.gamma_prem_adj == gc.gamma_b76 - gc.delta_prem_adj / fwd
        assert gp.gamma_prem_adj == gp.gamma_b76 - gp.delta_prem_adj / fwd
        assert gc.vega_usd == gp.vega_usd == fwd * gc.vega_coin
        assert gc.theta_usd == gp.theta_usd == fwd * gc.theta_coin
        assert gc.rho_bs - gp.rho_bs == strike * t / F(100)

        # Call premium-adjusted delta shrinks magnitude; put premium-adjusted delta EXPANDS magnitude
        assert 0 < gc.delta_prem_adj < gc.delta_b76
        assert gp.delta_prem_adj < gp.delta_b76 < 0
        assert abs(gp.delta_prem_adj) > abs(gp.delta_b76)

        # Standalone functions match compute_greeks identically on Fraction
        assert greeks.delta_b76(fwd, strike, sigma, t, "C") == gc.delta_b76
        assert greeks.delta_b76(fwd, strike, sigma, t, "P") == gp.delta_b76
        assert greeks.delta_premium_adjusted(fwd, strike, sigma, t, "C") == gc.delta_prem_adj
        assert greeks.delta_premium_adjusted(fwd, strike, sigma, t, "P") == gp.delta_prem_adj
        assert greeks.gamma_b76(fwd, strike, sigma, t) == gc.gamma_b76
        assert greeks.gamma_premium_adjusted(fwd, strike, sigma, t, "C") == gc.gamma_prem_adj
        assert greeks.vega(fwd, strike, sigma, t, unit="usd") == gc.vega_usd
        assert greeks.vega(fwd, strike, sigma, t, unit="coin") == gc.vega_coin
        assert greeks.theta(fwd, strike, sigma, t, unit="usd") == gc.theta_usd
        assert greeks.theta(fwd, strike, sigma, t, unit="coin") == gc.theta_coin
        assert greeks.rho_bs(fwd, strike, sigma, t, "C") == gc.rho_bs
        assert greeks.rho_b76(fwd, strike, sigma, t, "C") == gc.rho_b76

        # Float vs Fraction parity <= 1e-12 relative
        for kind, g_ex in (("C", gc), ("P", gp)):
            g_fl = greeks.compute_greeks(float(fwd), float(strike), float(sigma), float(t), kind)
            for field in (
                "price_coin",
                "price_usd",
                "delta_b76",
                "delta_prem_adj",
                "delta_coin_per_usd",
                "delta_sym_shrink",
                "gamma_b76",
                "gamma_prem_adj",
                "vega_usd",
                "vega_coin",
                "theta_usd",
                "theta_coin",
                "rho_bs",
                "rho_b76",
            ):
                assert getattr(g_fl, field) == pytest.approx(float(getattr(g_ex, field)), rel=1e-12, abs=1e-15)


@pytest.mark.parametrize("kind", ["C", "P"])
def test_finite_difference_derivatives(kind):
    f, k, sig, t = 50000.0, 54000.0, 0.58, 30.0 / 365.0
    g = greeks.compute_greeks(f, k, sig, t, kind)

    df = 1e-2
    c_up_usd = black.price(f + df, k, sig, t, kind, unit="usd")
    c_dn_usd = black.price(f - df, k, sig, t, kind, unit="usd")
    assert (c_up_usd - c_dn_usd) / (2 * df) == pytest.approx(g.delta_b76, rel=1e-8)

    df_g = 2.0
    g_up_usd = black.price(f + df_g, k, sig, t, kind, unit="usd")
    g_dn_usd = black.price(f - df_g, k, sig, t, kind, unit="usd")
    g_mid_usd = black.price(f, k, sig, t, kind, unit="usd")
    assert (g_up_usd - 2 * g_mid_usd + g_dn_usd) / (df_g * df_g) == pytest.approx(g.gamma_b76, rel=1e-6)
    db_up = greeks.delta_b76(f + df, k, sig, t, kind)
    db_dn = greeks.delta_b76(f - df, k, sig, t, kind)
    assert (db_up - db_dn) / (2 * df) == pytest.approx(g.gamma_b76, rel=1e-8)

    # Coin-space derivatives: d(V_coin)/dF == delta_prem_adj / F, d(delta_prem_adj)/dF == gamma_prem_adj
    c_up_coin = black.price(f + df, k, sig, t, kind, unit="coin")
    c_dn_coin = black.price(f - df, k, sig, t, kind, unit="coin")
    assert (c_up_coin - c_dn_coin) / (2 * df) == pytest.approx(g.delta_coin_per_usd, rel=1e-8)
    dpa_up = greeks.delta_premium_adjusted(f + df, k, sig, t, kind)
    dpa_dn = greeks.delta_premium_adjusted(f - df, k, sig, t, kind)
    assert (dpa_up - dpa_dn) / (2 * df) == pytest.approx(g.gamma_prem_adj, rel=1e-7)

    # Vega (per +1% vol point = 0.01) and Theta (per calendar day = 1/365 year)
    ds = 1e-5
    v_fd = (black.price(f, k, sig + ds, t, kind, unit="usd") - black.price(f, k, sig - ds, t, kind, unit="usd")) / (
        2 * ds * 100.0
    )
    assert v_fd == pytest.approx(g.vega_usd, rel=1e-8)

    dt_y = 1e-6
    th_fd = -(
        black.price(f, k, sig, t + dt_y, kind, unit="usd") - black.price(f, k, sig, t - dt_y, kind, unit="usd")
    ) / (2 * dt_y * 365.0)
    assert th_fd == pytest.approx(g.theta_usd, rel=1e-7)


def test_validation_errors():
    import decimal

    with pytest.raises(greeks.GreeksError, match="kind"):
        greeks.compute_greeks(50000.0, 50000.0, 0.5, 0.1, "X")
    with pytest.raises(greeks.GreeksError, match="mix float"):
        greeks.compute_greeks(50000.0, F(50000), 0.5, 0.1, "C")
    with pytest.raises(greeks.GreeksError, match="> 0"):
        greeks.compute_greeks(50000.0, 50000.0, 0.0, 0.1, "C")
    with pytest.raises(greeks.GreeksError, match="finite"):
        greeks.compute_greeks(float("inf"), 50000.0, 0.5, 0.1, "C")
    with pytest.raises(greeks.GreeksError, match="finite"):
        greeks.compute_greeks(50000.0, float("nan"), 0.5, 0.1, "C")
    with pytest.raises(greeks.GreeksError, match="finite"):
        greeks.compute_greeks(decimal.Decimal("Infinity"), F(50000), F("0.5"), F("0.1"), "C")
    with pytest.raises(greeks.GreeksError, match="boolean"):
        greeks.compute_greeks(True, 50000, 1, 1, "C")
    with pytest.raises(greeks.GreeksError, match="finite"):
        greeks.compute_greeks(50000.0, 50000.0, 0.5, 0.1, "C", days_per_year=float("inf"))
    with pytest.raises(greeks.GreeksError, match="mix float"):
        greeks.compute_greeks(F(50000), F(50000), F("0.5"), F("0.1"), "C", days_per_year=365.25)
    with pytest.raises(greeks.GreeksError, match="unit"):
        greeks.vega(50000.0, 50000.0, 0.5, 0.1, unit="eth")


def test_extreme_regimes_coin_gamma_sign_and_rho_finite_diff():
    # Deep ITM call: delta_prem_adj = (K/F) N(d2) falls with F, so gamma_prem_adj < 0!
    gc_itm = greeks.compute_greeks(50000.0, 15000.0, 0.60, 30.0 / 365.0, "C")
    assert gc_itm.gamma_prem_adj < 0.0
    # Deep ITM put: delta_prem_adj = -(K/F) N(-d2) < 0, so gamma_prem_adj = gamma_b76 - delta_pa/F > gamma_b76 > 0!
    gp_itm = greeks.compute_greeks(1400.0, 5000.0, 0.75, 42.0 / 365.0, "P")
    assert gp_itm.gamma_prem_adj > gp_itm.gamma_b76 > 0.0

    # Verify d^2(V_coin)/dF^2 = (gamma_b76 - 2*delta_prem_adj/F)/F and both rho_bs & rho_b76 on short T / high IV
    for f, k, sig, t in (
        (50000.0, 51000.0, 0.80, 1.0 / (365.0 * 24.0)),
        (50000.0, 80000.0, 2.50, 60.0 / 365.0),
    ):
        for kind in ("C", "P"):
            g = greeks.compute_greeks(f, k, sig, t, kind)
            g_ex = greeks.compute_greeks(F(str(f)), F(str(k)), F(str(sig)), F(str(t)), kind)
            assert g.delta_prem_adj == pytest.approx(float(g_ex.delta_prem_adj), rel=1e-12, abs=1e-15)
            assert g.gamma_prem_adj == pytest.approx(float(g_ex.gamma_prem_adj), rel=1e-12, abs=1e-15)

            df = f * 1e-4
            vp = black.price(f + df, k, sig, t, kind, unit="coin")
            v0 = black.price(f, k, sig, t, kind, unit="coin")
            vm = black.price(f - df, k, sig, t, kind, unit="coin")
            assert (vp - 2 * v0 + vm) / (df * df) == pytest.approx(
                (g.gamma_b76 - 2.0 * g.delta_prem_adj / f) / f, rel=1e-4, abs=1e-12
            )

            dr = 1e-5

            def _bs(r_val: float, _f=f, _k=k, _sig=sig, _t=t, _kind=kind) -> float:
                sq = _sig * math.sqrt(_t)
                d1 = (math.log(_f / _k) + (r_val + 0.5 * _sig * _sig) * _t) / sq
                d2 = d1 - sq
                disc = math.exp(-r_val * _t)
                if _kind == "C":
                    return _f * black.ncdf(d1) - _k * disc * black.ncdf(d2)
                return _k * disc * black.ncdf(-d2) - _f * black.ncdf(-d1)

            fd_rho_bs = (_bs(dr) - _bs(-dr)) / (2 * dr * 100.0)
            fd_rho_b76 = (math.exp(-dr * t) - math.exp(dr * t)) * g.price_usd / (2 * dr * 100.0)
            assert fd_rho_bs == pytest.approx(g.rho_bs, rel=1e-5, abs=1e-10)
            assert fd_rho_b76 == pytest.approx(g.rho_b76, rel=1e-5, abs=1e-10)


def _serve_greeks_stub():
    now_s = int(dt.datetime.now(UTC).timestamp())
    exp1_dt = dt.datetime.fromtimestamp(now_s, UTC).replace(hour=8, minute=0, second=0, microsecond=0) + dt.timedelta(
        days=15
    )
    exp2_dt = exp1_dt + dt.timedelta(days=28)
    exps = [
        (int(exp1_dt.timestamp()), exp1_dt.strftime("%d%b%y").upper()),
        (int(exp2_dt.timestamp()), exp2_dt.strftime("%d%b%y").upper()),
    ]
    fwd = 50000.0
    sigma = 0.55
    # Include a boundary call near 0.052 B76 delta whose prem_adj delta drops below 0.05
    strikes = [36000, 40000, 44000, 48000, 50000, 52000, 56000, 62000, 66000]

    tickers: dict[str, dict] = {}
    summaries: list[dict] = []
    for exp_s, code in exps:
        t_yr = (exp_s - now_s) / (365.0 * 86400.0)
        for k in strikes:
            for kind in ("C", "P"):
                name = f"BTC-{code}-{k}-{kind}"
                g = greeks.compute_greeks(fwd, float(k), sigma, t_yr, kind)
                p = g.price_coin
                tick = 0.0001 if p < 0.005 else 0.0005
                bid = round(max(tick, round(p / tick) * tick - tick), 4)
                ask = round(bid + 2 * tick, 4)
                summaries.append(
                    {"instrument_name": name, "underlying_price": fwd, "mark_price": p, "mark_iv": sigma * 100}
                )
                tickers[name] = {
                    "instrument_name": name,
                    "timestamp": now_s * 1000,
                    "underlying_price": fwd,
                    "underlying_index": f"BTC-{code}",
                    "index_price": fwd - 25.0,
                    "mark_price": round(p, 6),
                    "mark_iv": round(sigma * 100.0, 2),
                    "interest_rate": 0.0,
                    "best_bid_price": bid,
                    "best_bid_amount": 10.0,
                    "best_ask_price": ask,
                    "best_ask_amount": 10.0,
                    "greeks": {
                        "delta": round(g.delta_b76, 5),
                        "gamma": round(g.gamma_b76, 8),
                        "vega": round(g.vega_usd, 5),
                        "theta": round(g.theta_usd, 5),
                        "rho": round(g.rho_bs, 5),
                    },
                }

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            u = urllib.parse.urlsplit(self.path)
            q = dict(urllib.parse.parse_qsl(u.query))
            if u.path.endswith("get_volatility_index_data"):
                result = {"data": [[now_s * 1000, 55.0, 55.0, 55.0, 55.0]]}
            elif u.path.endswith("get_book_summary_by_currency"):
                result = summaries
            elif u.path.endswith("ticker"):
                result = tickers[q["instrument_name"]]
            else:
                self.send_error(404)
                return
            body = json.dumps({"jsonrpc": "2.0", "result": result}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def test_live_greeks_audit_and_cli_against_stub(tmp_path, capsys):
    srv = _serve_greeks_stub()
    try:
        snap_path = tmp_path / "live_greeks.json"
        out_json = tmp_path / "audit.json"
        rc = main(
            [
                "audit-greeks",
                "--currencies",
                "BTC",
                "--config",
                str(CONFIG),
                "--no-nov25",
                "--save-snapshot",
                str(snap_path),
                "--out-json",
                str(out_json),
                "--rate",
                "10",
                "--base-url",
                f"http://127.0.0.1:{srv.server_address[1]}/api/v2",
            ]
        )
        assert rc == 0
        stdout = capsys.readouterr().out
        assert "[live BTC" in stdout
        doc = json.loads(out_json.read_text(encoding="utf-8"))
        btc = doc["live"]["currencies"]["BTC"]
        gv = btc["greeks_vs_published"]
        # Published ticker greeks are Black-76 rounded to 5 decimals; prem_adj differs substantially
        assert gv["delta_b76_365"]["max_abs"] < 1e-5
        assert gv["delta_prem_adj"]["mae"] > 0.01
        assert gv["gamma_b76_365"]["max_abs"] < 1e-7
        assert gv["vega_usd_365"]["max_abs"] < 1e-4
        assert gv["theta_usd_365"]["max_abs"] < 1e-4
        assert gv["rho_bs_365"]["max_abs"] < 1e-4
        assert max(btc["exact_vs_float_max_abs"].values()) < 1e-12
        assert btc["dvol_raw_by_delta_mode"]["published"]["dvol_raw"] == pytest.approx(
            btc["dvol_raw_by_delta_mode"]["b76"]["dvol_raw"], abs=1e-4
        )
        # Re-running offline from --live-snapshot requires no network
        cfg = book.load_config(CONFIG, num=float)
        snap_doc = json.loads(snap_path.read_text(encoding="utf-8"))
        rep2 = greeks.audit_live_snapshot(snap_doc, cfg, exact_check=False)
        assert rep2["currencies"]["BTC"]["n_options"] == btc["n_options"]

        # Crossed best_bid > best_ask must fall back to mark_price rather than returning a bogus mid
        btc_blk = snap_doc["currencies"]["BTC"]
        crossed_opts = [dict(o) for o in btc_blk["options"]]
        target = crossed_opts[len(crossed_opts) // 2]
        target["best_bid_price"] = round(target["mark_price"] + 0.05, 4)
        target["best_ask_price"] = round(max(0.0005, target["mark_price"] - 0.05), 4)
        no_quote_opts = [dict(o) for o in btc_blk["options"]]
        no_quote_opts[len(no_quote_opts) // 2]["best_bid_price"] = None
        no_quote_opts[len(no_quote_opts) // 2]["best_ask_price"] = None
        v_cross, _, _ = greeks._eval_chain_dvol_for_delta_mode(
            crossed_opts,
            int(btc_blk["snapshot_s"]),
            int(btc_blk["near_expiry_s"]),
            int(btc_blk["far_expiry_s"]),
            cfg,
            "b76",
        )
        v_mark, _, _ = greeks._eval_chain_dvol_for_delta_mode(
            no_quote_opts,
            int(btc_blk["snapshot_s"]),
            int(btc_blk["near_expiry_s"]),
            int(btc_blk["far_expiry_s"]),
            cfg,
            "b76",
        )
        assert v_cross == pytest.approx(v_mark, abs=1e-12)

        # Negative bid/ask must raise GreeksError rather than producing a negative mid
        neg_opts = [dict(o) for o in btc_blk["options"]]
        neg_opts[len(neg_opts) // 2]["best_bid_price"] = -0.02
        neg_opts[len(neg_opts) // 2]["best_ask_price"] = -0.01
        with pytest.raises(greeks.GreeksError, match="invalid bid/ask"):
            greeks._eval_chain_dvol_for_delta_mode(
                neg_opts,
                int(btc_blk["snapshot_s"]),
                int(btc_blk["near_expiry_s"]),
                int(btc_blk["far_expiry_s"]),
                cfg,
                "b76",
            )
    finally:
        srv.shutdown()


def test_greeks_battery_12_regimes_exact_and_delta_cutoff_tie():
    """12-regime Greeks battery: exact identities, float parity <= 1e-12, call/put sign, |delta|=0.05 tie."""
    regimes = [
        (F(50000), F(32000), F("0.55"), F(30, 365)),
        (F(50000), F(45000), F("0.55"), F(30, 365)),
        (F(50000), F(50000), F("0.55"), F(30, 365)),
        (F(50000), F(65000), F("0.55"), F(30, 365)),
        (F(2000), F(1100), F("0.75"), F(14, 365)),
        (F(2000), F(2000), F("0.75"), F(14, 365)),
        (F(2000), F(3200), F("0.75"), F(14, 365)),
        (F(90000), F(85000), F("0.20"), F(7, 365)),
        (F(90000), F(95000), F("0.20"), F(7, 365)),
        (F(60000), F(40000), F("1.80"), F(60, 365)),
        (F(60000), F(110000), F("1.80"), F(60, 365)),
        (F(3500), F(3500), F("0.35"), F(180, 365)),
    ]
    for fwd, k, sig, t in regimes:
        gc = greeks.compute_greeks(fwd, k, sig, t, "C")
        gp = greeks.compute_greeks(fwd, k, sig, t, "P")
        assert gc.price_coin - gp.price_coin == 1 - k / fwd
        assert gc.delta_b76 - gp.delta_b76 == 1
        assert gc.delta_prem_adj - gp.delta_prem_adj == k / fwd
        assert 0 < gc.delta_prem_adj < gc.delta_b76
        assert gp.delta_prem_adj < gp.delta_b76 < 0
        assert abs(gp.delta_prem_adj) > abs(gp.delta_b76)
        assert gc.gamma_b76 == gp.gamma_b76 > 0
        assert gc.vega_usd == gp.vega_usd > 0
        assert gc.theta_usd == gp.theta_usd < 0
        assert gc.rho_bs - gp.rho_bs == k * t / F(100)
        for kind, g_ex in (("C", gc), ("P", gp)):
            g_fl = greeks.compute_greeks(float(fwd), float(k), float(sig), float(t), kind)
            for fld in (
                "price_coin",
                "delta_b76",
                "delta_prem_adj",
                "gamma_b76",
                "gamma_prem_adj",
                "vega_usd",
                "theta_usd",
                "rho_bs",
                "rho_b76",
            ):
                assert getattr(g_fl, fld) == pytest.approx(float(getattr(g_ex, fld)), rel=1e-12, abs=1e-15)

    # Exact |delta| == 0.05 boundary tie: inclusive=False keeps it, inclusive=True drops it
    from dvolcheck import recipe

    assert not recipe.delta_discarded(F("0.05"), cutoff=F("0.05"), inclusive=False)
    assert not recipe.delta_discarded(F("-0.05"), cutoff=F("0.05"), inclusive=False)
    assert recipe.delta_discarded(F("0.05"), cutoff=F("0.05"), inclusive=True)
    assert recipe.delta_discarded(F("-0.05"), cutoff=F("0.05"), inclusive=True)

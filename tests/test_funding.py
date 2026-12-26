"""Unit, exact-rational parity, conservation, and stub-HTTP fetcher tests for dvolcheck.funding."""

from __future__ import annotations

import datetime as dt
import json
import threading
import urllib.parse
from fractions import Fraction
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from dvolcheck.__main__ import main
from dvolcheck.deribit_rest import Client
from dvolcheck.funding import (
    CAP_BTC_PERPETUAL,
    CAP_ETH_PERPETUAL,
    CAP_LINEAR_PERPETUAL,
    FUNDING_PERIOD_MS,
    HOUR_MS,
    FundingError,
    FundingFetcher,
    FundingManifest,
    audit_instrument,
    basis_ema_mark,
    classify_regime,
    combine_inverse_8h,
    combine_naive_8h,
    dampened_rate,
    funding_rate,
    instrument_cap,
    integrate_twap,
    premium_rate,
    verify_funding,
)

UTC = dt.UTC


# --- exact Fraction deadband, clamp, and cap boundaries --------------------------------------------


def test_exact_deadband_boundaries_are_rational_zero():
    idx = Fraction(40_000)
    # Exact boundary: +0.025% = +10 USD on 40,000; -0.025% = -10 USD
    for mark in (Fraction(39_990), Fraction(39_995), Fraction(40_000), Fraction(40_005), Fraction(40_010)):
        prem = premium_rate(mark, idx)
        rate = funding_rate(mark, idx)
        assert isinstance(prem, Fraction)
        assert isinstance(rate, Fraction)
        assert rate == Fraction(0)
        assert classify_regime(prem) == "deadband"


def test_exact_active_and_capped_regimes():
    idx = Fraction(10_000)
    # Just outside deadband: +0.035% -> +0.010% = 1/10000
    r_pos = funding_rate(Fraction("10003.5"), idx)
    assert isinstance(r_pos, Fraction)
    assert r_pos == Fraction("0.0001")
    assert classify_regime(premium_rate(Fraction("10003.5"), idx)) == "positive"

    # Negative active: -0.045% -> -0.020% = -2/10000
    r_neg = funding_rate(Fraction("9995.5"), idx)
    assert isinstance(r_neg, Fraction)
    assert r_neg == Fraction("-0.0002")
    assert classify_regime(premium_rate(Fraction("9995.5"), idx)) == "negative"

    # Positive cap on BTC (±0.5%): premium = +0.525% hits exact cap boundary; +0.6% clamps to +0.5%
    assert funding_rate(Fraction("10052.5"), idx, cap=CAP_BTC_PERPETUAL) == CAP_BTC_PERPETUAL
    assert classify_regime(premium_rate(Fraction("10052.5"), idx), cap=CAP_BTC_PERPETUAL) == "positive"
    assert funding_rate(Fraction("10060"), idx, cap=CAP_BTC_PERPETUAL) == CAP_BTC_PERPETUAL
    assert classify_regime(premium_rate(Fraction("10060"), idx), cap=CAP_BTC_PERPETUAL) == "pos_cap"

    # Negative cap on ETH (±1.0%): premium = -1.5% clamps to -1.0%
    assert funding_rate(Fraction("9850"), idx, cap=CAP_ETH_PERPETUAL) == -CAP_ETH_PERPETUAL
    assert classify_regime(premium_rate(Fraction("9850"), idx), cap=CAP_ETH_PERPETUAL) == "neg_cap"


def test_instrument_cap_lookup():
    assert instrument_cap("BTC-PERPETUAL") == CAP_BTC_PERPETUAL
    assert instrument_cap("ETH-PERPETUAL") == CAP_ETH_PERPETUAL
    assert instrument_cap("BTC_USDC-PERPETUAL") == CAP_LINEAR_PERPETUAL
    assert instrument_cap("SOL_USDC-PERPETUAL") == CAP_LINEAR_PERPETUAL


def test_int_inputs_stay_exact_fraction():
    # AGENTS.md invariant: int / int must not leak float on the exact path
    p = premium_rate(40_100, 40_000)
    r = funding_rate(40_100, 40_000)
    assert isinstance(p, Fraction) and p == Fraction(1, 400)
    assert isinstance(r, Fraction) and r == Fraction(9, 4000)


# --- exact Fraction vs float parity ----------------------------------------------------------------


def test_exact_vs_float_parity_across_regimes():
    idx_q = Fraction("46401.51")
    marks_str = [
        "46000.00",  # strong negative
        "46150.00",  # near BTC cap
        "46389.23",  # live BTC-PERPETUAL example (-0.0000146466)
        "46395.00",  # inside deadband
        "46401.51",  # exact zero
        "46410.00",  # inside deadband
        "46425.00",  # active positive
        "46750.00",  # capped positive
    ]
    rates_q = [funding_rate(Fraction(m), idx_q) for m in marks_str]
    rates_f = [funding_rate(float(m), float(idx_q)) for m in marks_str]
    for rq, rf in zip(rates_q, rates_f, strict=True):
        assert isinstance(rq, Fraction)
        assert isinstance(rf, float)
        assert abs(float(rq) - rf) < 1e-15

    ts = [i * HOUR_MS for i in range(len(marks_str))]
    for method in ("trapezoid", "left", "right", "mean"):
        tq = integrate_twap(rates_q, timestamps_ms=ts, period_ms=FUNDING_PERIOD_MS, method=method)
        tf = integrate_twap(rates_f, timestamps_ms=ts, period_ms=FUNDING_PERIOD_MS, method=method)
        assert isinstance(tq, Fraction)
        assert isinstance(tf, float)
        assert abs(float(tq) - tf) < 1e-15


def test_basis_ema_mark_exact_and_float_parity():
    trades_q = [Fraction(x) for x in ("46400", "46420", "46390", "46450", "46440")]
    idxs_q = [Fraction(x) for x in ("46405", "46410", "46400", "46430", "46435")]
    mq = basis_ema_mark(trades_q, idxs_q, alpha=Fraction(1, 2))
    mf = basis_ema_mark([float(x) for x in trades_q], [float(x) for x in idxs_q], alpha=0.5)
    assert all(isinstance(v, Fraction) for v in mq)
    assert all(isinstance(v, float) for v in mf)
    for a, b in zip(mq, mf, strict=True):
        assert abs(float(a) - b) < 1e-12


# --- algebraic inverse-perpetual conservation law --------------------------------------------------


def test_inverse_perpetual_accumulator_conservation_exact():
    """Verify I_0 * sum(r_k / I_{k-1}) matches delta(IV) * I_0 exactly while naive sum drifts."""
    # Simulate 8 hours of coin-denominated interest_value IV[0..8] under moving index prices I[0..8].
    idx = [Fraction(x) for x in (47000, 47500, 48200, 47800, 46900, 46200, 45800, 46400, 46700)]
    # Hourly coin accrual dIV_k (in BTC per USD)
    div = [Fraction(k, 10**10) for k in (-3, -5, -2, 0, 1, 4, -6, -4)]
    iv = [Fraction(0)]
    for d in div:
        iv.append(iv[-1] + d)
    # Deribit reports interest_1h[k] = (IV[k] - IV[k-1]) * I[k-1] and interest_8h = (IV[8] - IV[0]) * I[0]
    i1h = [(iv[k] - iv[k - 1]) * idx[k - 1] for k in range(1, 9)]
    true_8h = (iv[8] - iv[0]) * idx[0]

    rebuilt_q = combine_inverse_8h(i1h, idx[:-1])
    rebuilt_f = combine_inverse_8h([float(x) for x in i1h], [float(x) for x in idx[:-1]])
    naive_q = combine_naive_8h(i1h)

    assert isinstance(rebuilt_q, Fraction)
    assert rebuilt_q == true_8h  # Exact rational identity!
    assert abs(float(true_8h) - rebuilt_f) < 1e-15
    assert naive_q != true_8h  # Naive sum drifts whenever index moves!


# --- validation & error paths ----------------------------------------------------------------------


def test_validation_errors():
    with pytest.raises(FundingError):
        premium_rate(Fraction(100), Fraction(0))
    with pytest.raises(FundingError):
        premium_rate(Fraction(-1), Fraction(100))
    with pytest.raises(FundingError):
        dampened_rate(Fraction(0), damper=Fraction("-0.0001"))
    with pytest.raises(FundingError):
        funding_rate(Fraction(100), Fraction(100), cap=Fraction("-0.001"))
    with pytest.raises(FundingError):
        # Mixing float damper into Fraction premium fails loudly
        dampened_rate(Fraction("0.001"), damper=0.00025)
    with pytest.raises(FundingError):
        integrate_twap([])
    with pytest.raises(FundingError):
        integrate_twap([Fraction(1)], method="trapezoid")
    with pytest.raises(FundingError):
        integrate_twap([Fraction(1), Fraction(2)], timestamps_ms=[1000, 1000])
    with pytest.raises(FundingError):
        integrate_twap([Fraction(1), Fraction(2)], timestamps_ms=[0, 1000], period_ms=0)
    with pytest.raises(FundingError):
        integrate_twap([Fraction(1), Fraction(2)], method="simpson")
    with pytest.raises(FundingError):
        combine_inverse_8h([Fraction(1)], [Fraction(0)])
    with pytest.raises(FundingError):
        combine_inverse_8h([Fraction(1)], [Fraction(100), Fraction(200)])
    with pytest.raises(FundingError):
        basis_ema_mark([Fraction(100)], [Fraction(100)], alpha=Fraction(0))


# --- local stub HTTP server: fetcher, manifest, verify, and CLI end-to-end -------------------------


DAY0 = dt.datetime(2026, 10, 1, tzinfo=UTC)
DAY0_MS = int(DAY0.timestamp() * 1000)


def _synth_index(ts_ms: int) -> float:
    h = (ts_ms - DAY0_MS) // HOUR_MS
    return round(50000.0 + 150.0 * ((h % 13) - 6), 2)


def _synth_mark(ts_ms: int) -> float:
    h = (ts_ms - DAY0_MS) // HOUR_MS
    idx = _synth_index(ts_ms)
    # Alternate across deadband, positive, and negative regimes
    bps = (-4.0, -1.0, 0.0, 1.5, 4.5, 6.0, -5.5)[h % 7]
    return round(idx * (1.0 + bps / 1e4), 2)


class FundingStub:
    """Offline stub for Deribit's perpetual funding, TradingView candle, and ticker endpoints."""

    def __init__(self):
        self.calls: list[tuple[str, dict[str, str]]] = []
        stub = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                u = urllib.parse.urlsplit(self.path)
                q = dict(urllib.parse.parse_qsl(u.query))
                method = u.path.split("/api/v2/", 1)[-1]
                stub.calls.append((method, q))
                if method == "public/get_funding_rate_history":
                    res = stub._history(int(q["start_timestamp"]), int(q["end_timestamp"]))
                elif method == "public/get_tradingview_chart_data":
                    res = stub._candles(int(q["start_timestamp"]), int(q["end_timestamp"]), int(q["resolution"]))
                elif method == "public/get_funding_chart_data":
                    res = stub._chart_24h()
                elif method == "public/ticker":
                    res = stub._ticker()
                else:
                    self.send_response(404)
                    self.end_headers()
                    return
                body = json.dumps({"jsonrpc": "2.0", "result": res}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.server.server_port}/api/v2"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def _history(self, start_ms: int, end_ms: int) -> list[dict]:
        # Build synthetic exact inverse-perpetual accumulator from DAY0 - 10h through end_ms
        t_min = DAY0_MS - 10 * HOUR_MS
        hours = list(range(t_min, end_ms + 1, HOUR_MS))
        # Instantaneous rate at each hour endpoint
        idxs = [_synth_index(t) for t in hours]
        rates = [funding_rate(_synth_mark(t), idxs[i]) for i, t in enumerate(hours)]
        iv = [0.0]
        for i in range(1, len(hours)):
            avg_r = 0.5 * (rates[i - 1] + rates[i])
            # Exact inverse-perpetual accrual: dIV = (avg_r / 8) / idx[i-1]
            iv.append(iv[-1] + (avg_r / 8.0) / idxs[i - 1])
        out = []
        for i in range(8, len(hours)):
            ts = hours[i]
            if start_ms <= ts <= end_ms:
                out.append(
                    {
                        "timestamp": ts,
                        "index_price": idxs[i],
                        "prev_index_price": idxs[i - 1],
                        "interest_1h": (iv[i] - iv[i - 1]) * idxs[i - 1],
                        "interest_8h": (iv[i] - iv[i - 8]) * idxs[i - 8],
                    }
                )
        # Mimic Deribit's 744-row cap
        return out[-744:]

    def _candles(self, start_ms: int, end_ms: int, resolution: int) -> dict:
        step = resolution * 60_000
        t = start_ms - (start_ms % step)
        if t < start_ms:
            t += step
        ticks, opens, highs, lows, closes, vols, costs = [], [], [], [], [], [], []
        while t <= end_ms:
            # Bar [t, t+step) closes at t+step
            px_open = _synth_mark(t)
            px_close = _synth_mark(t + step) if resolution == 60 else _synth_mark(t)
            ticks.append(t)
            opens.append(px_open)
            highs.append(max(px_open, px_close))
            lows.append(min(px_open, px_close))
            closes.append(px_close)
            vols.append(10.0)
            costs.append(500_000.0)
            t += step
        return {
            "status": "ok",
            "ticks": ticks,
            "open": opens,
            "high": highs,
            "low": lows,
            "close": closes,
            "volume": vols,
            "cost": costs,
        }

    def _chart_24h(self) -> dict:
        t0 = DAY0_MS + 34 * 86400_000
        pts = []
        for m in range(60):
            ts = t0 + m * 60_000
            idx = _synth_index(ts)
            mk = _synth_mark(ts)
            pts.append({"timestamp": ts, "index_price": idx, "interest_8h": funding_rate(mk, idx)})
        return {"current_interest": pts[-1]["interest_8h"], "interest_8h": pts[-1]["interest_8h"], "data": pts}

    def _ticker(self) -> dict:
        idx = 46401.51
        mk = 46389.23
        cf = round(funding_rate(mk, idx), 8)
        return {
            "timestamp": DAY0_MS + 35 * 86400_000,
            "index_price": idx,
            "mark_price": mk,
            "last_price": mk,
            "current_funding": cf,
            "funding_8h": cf,
            "interest_value": -0.07,
        }


@pytest.fixture
def funding_stub():
    s = FundingStub()
    yield s
    s.server.shutdown()


def test_fetcher_paginates_manifest_verify_and_audit(funding_stub, tmp_path):
    # Fetch 35 days (> 30-day chunk limit!) to verify multi-chunk pagination + manifest + idempotency
    since = DAY0
    until = DAY0 + dt.timedelta(days=35)
    cl = Client(funding_stub.url, rate=1000, backoff_base=0, sleep=lambda s: None)
    fetcher = FundingFetcher(cl, tmp_path, tmp_path / "fetch.log", clock=lambda: until + dt.timedelta(hours=2))
    fetcher.run(["BTC-PERPETUAL"], since, until, include_24h=True, ticker_samples=2)

    # 35 days -> 2 chunks for history + 2 chunks for candles_60 + 1 chart_24h + 1 candles_1m + 2 ticker = 8 calls
    assert len(funding_stub.calls) == 8
    m = FundingManifest(tmp_path)
    hist_entries = [e for e in m.entries.values() if e["dataset"] == "history"]
    assert len(hist_entries) == 35
    assert all(e["rows"] == 24 and e["expected_rows"] == 24 for e in hist_entries)
    assert verify_funding(tmp_path) == []

    # Idempotent rerun makes 0 API calls
    calls_before = len(funding_stub.calls)
    fetcher.run(["BTC-PERPETUAL"], since, until, include_24h=True, ticker_samples=2)
    assert len(funding_stub.calls) == calls_before

    # Audit synthetic data: conservation law AND exact hourly trapezoid rebuild should be near machine precision!
    rep = audit_instrument(tmp_path, "BTC-PERPETUAL", exact_check=True)
    assert rep["window"]["rows"] == 35 * 24
    assert rep["exact_float_parity"]["instantaneous_max_abs"] < 1e-14
    assert rep["exact_float_parity"]["twap_8h_max_abs"] < 1e-14
    assert rep["exact_float_parity"]["conservation_8h_max_abs"] < 1e-14
    assert rep["conservation_8h"]["exact_inverse_weighted"]["max_abs"] < 1e-14
    assert (
        rep["conservation_8h"]["exact_inverse_weighted"]["exact_lt_1e15"]
        == rep["conservation_8h"]["exact_inverse_weighted"]["n"]
    )
    # Naive sum must show non-zero inverse-index drift on our moving-index synthetic data
    assert rep["conservation_8h"]["naive_unweighted_sum"]["max_abs"] > 1e-8
    assert rep["hourly_rebuild_8h"]["overall"]["mae_bps"] < 0.05
    assert rep["snapshot_1m_24h"]["raw_1m_close"]["max_abs"] < 1e-14
    assert rep["live_ticker"]["max_abs_diff"] < 1e-8

    # Tamper detection via verify_funding
    first_file = tmp_path / "funding" / hist_entries[0]["file"]
    first_file.write_bytes(b"corrupted")
    probs = verify_funding(tmp_path)
    assert any("sha256 mismatch" in p for p in probs)


def test_cli_fetch_audit_verify_end_to_end(funding_stub, tmp_path, capsys):
    # Test CLI subcommands against local stub
    rc = main(
        [
            "fetch-funding",
            "--instruments",
            "BTC-PERPETUAL",
            "--since",
            "2026-10-01",
            "--until",
            "2026-10-03",
            "--ticker-samples",
            "1",
            "--rate",
            "10",
            "--data-dir",
            str(tmp_path),
            "--log",
            str(tmp_path / "cli.log"),
            "--base-url",
            funding_stub.url,
        ]
    )
    assert rc == 0
    out_json = tmp_path / "audit.json"
    rc2 = main(
        [
            "audit-funding",
            "--instruments",
            "BTC-PERPETUAL",
            "--data-dir",
            str(tmp_path),
            "--out-json",
            str(out_json),
        ]
    )
    assert rc2 == 0
    captured = capsys.readouterr().out
    assert "BTC-PERPETUAL" in captured
    assert "cons_exact_mae=" in captured
    parsed = json.loads(out_json.read_text(encoding="utf-8"))
    assert parsed["BTC-PERPETUAL"]["window"]["rows"] == 48

    rc3 = main(["verify", "--data-dir", str(tmp_path)])
    assert rc3 == 0


def test_funding_rejects_nonfinite_and_bool_inputs():
    with pytest.raises(FundingError, match="non-finite"):
        funding_rate(float("nan"), 100.0)
    with pytest.raises(FundingError, match="non-finite"):
        funding_rate(float("inf"), 100.0)
    with pytest.raises(FundingError, match="non-finite"):
        dampened_rate(float("nan"))
    with pytest.raises(FundingError, match="boolean"):
        dampened_rate(True)
    with pytest.raises(FundingError, match="boolean"):
        funding_rate(True, 100.0)

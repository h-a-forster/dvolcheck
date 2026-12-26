"""Deribit perpetual funding rate exact formula, public REST fetcher, and empirical audit.

Every formula function is generic in its number type: pass `fractions.Fraction` (or `int`, which is
coerced to `Fraction`) for exact rational arithmetic (the reference path), or `float` for speed.
Nothing in the core formula rounds.

Published Deribit perpetual funding mechanics:
- Instantaneous premium rate: ``p = (mark_price - index_price) / index_price``.
- Damper (±0.025% deadband): ``u = max(damper, p) + min(-damper, p)`` (zero inside ``[-damper, +damper]``).
- Cap: ``f = min(cap, max(-cap, u))`` (``±0.5%`` for ``BTC-PERPETUAL``, ``±1.0%`` for ``ETH-PERPETUAL``,
  ``±5.0%`` for linear USDC perpetuals).
- Continuous accrual on inverse perpetuals: Deribit accumulates ``interest_value`` in coin-per-USD units
  ``d(IV) = f(t) / (8h * I(t)) dt`` and reports ``get_funding_rate_value(t0, t1) = (IV(t1) - IV(t0)) * I(t0)``.
  Across 8 consecutive hourly records in ``public/get_funding_rate_history``, this yields the exact
  inverse-perpetual conservation law:
      ``interest_8h[i] = prev_index_price[i - 7] * sum_{k=i-7..i} (interest_1h[k] / prev_index_price[k])``.
"""

from __future__ import annotations

import csv
import datetime as dt
import gzip
import io
import json
import math
import os
import statistics as st
import threading
import time
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import Any

from .deribit_rest import Client
from .dvol import PUBLISH_LAG, _iso, _ms, sha256_file

UTC = dt.UTC

# Exact rational Deribit funding constants
DAMPER = Fraction("0.00025")  # ±0.025% = ±2.5 bps deadband
CAP_BTC_PERPETUAL = Fraction("0.005")  # ±0.5% per 8h
CAP_ETH_PERPETUAL = Fraction("0.01")  # ±1.0% per 8h
CAP_LINEAR_PERPETUAL = Fraction("0.05")  # ±5.0% per 8h
FUNDING_PERIOD_HOURS = 8
FUNDING_PERIOD_MS = FUNDING_PERIOD_HOURS * 3600_000
HOUR_MS = 3600_000
DAY_MS = 86400_000

INSTRUMENT_CAPS: dict[str, Fraction] = {
    "BTC-PERPETUAL": CAP_BTC_PERPETUAL,
    "ETH-PERPETUAL": CAP_ETH_PERPETUAL,
    "BTC_USDC-PERPETUAL": CAP_LINEAR_PERPETUAL,
    "ETH_USDC-PERPETUAL": CAP_LINEAR_PERPETUAL,
}

HISTORY_METHOD = "public/get_funding_rate_history"
CHART_METHOD = "public/get_funding_chart_data"
CANDLES_METHOD = "public/get_tradingview_chart_data"
TICKER_METHOD = "public/ticker"

HISTORY_HEADER = ["timestamp_ms", "index_price", "prev_index_price", "interest_1h", "interest_8h"]
CANDLES_HEADER = ["timestamp_ms", "open", "high", "low", "close", "volume", "cost"]
CHART_HEADER = ["timestamp_ms", "index_price", "interest_8h"]

# Deribit get_funding_rate_history returns at most 744 hourly rows (31 days) per request.
MAX_HISTORY_DAYS_PER_CALL = 30
# Deribit get_tradingview_chart_data comfortably serves 30 days of 60m bars (720 bars) in one call.
MAX_CANDLE60_DAYS_PER_CALL = 30


class FundingError(ValueError):
    """Invalid input to a funding-rate calculation."""


# --- exact / number-generic funding formula --------------------------------------------------------


def _coerce_num(x, ref_is_float: bool):
    """Keep Fraction exact on the reference path; convert to float only when the caller uses floats."""
    if isinstance(x, bool):
        raise FundingError(f"booleans are not valid numeric inputs: {x!r}")
    if ref_is_float:
        v = float(x)
        if not math.isfinite(v):
            raise FundingError(f"non-finite numeric input {x!r}")
        return v
    if isinstance(x, float):
        raise FundingError(f"mixed float {x!r} on exact rational path; pass Fraction, int, or str")
    if isinstance(x, Fraction):
        return x
    try:
        return Fraction(x)
    except (ValueError, TypeError) as exc:
        raise FundingError(f"invalid numeric input {x!r}") from exc


def instrument_cap(instrument: str) -> Fraction:
    """Return the documented 8h funding cap for a Deribit perpetual instrument."""
    if instrument in INSTRUMENT_CAPS:
        return INSTRUMENT_CAPS[instrument]
    if instrument.endswith("_USDC-PERPETUAL"):
        return CAP_LINEAR_PERPETUAL
    return CAP_BTC_PERPETUAL


def premium_rate(mark_price, index_price):
    """Instantaneous perpetual premium rate: ``(mark_price - index_price) / index_price``."""
    use_float = isinstance(mark_price, float) or isinstance(index_price, float)
    m = _coerce_num(mark_price, use_float)
    idx = _coerce_num(index_price, use_float)
    if idx <= 0:
        raise FundingError(f"index_price must be > 0, got {index_price!r}")
    if m <= 0:
        raise FundingError(f"mark_price must be > 0, got {mark_price!r}")
    return (m - idx) / idx


def dampened_rate(premium, *, damper=DAMPER):
    """Apply Deribit's ±0.025% deadband damper: ``max(d, p) + min(-d, p)``."""
    use_float = isinstance(premium, float)
    p = _coerce_num(premium, use_float)
    d = _coerce_num(damper, use_float)
    if d < 0:
        raise FundingError(f"damper must be >= 0, got {damper!r}")
    return max(d, p) + min(-d, p)


def funding_rate(mark_price, index_price, *, damper=DAMPER, cap=CAP_BTC_PERPETUAL):
    """Instantaneous 8h-equivalent Deribit perpetual funding rate (exact Fraction or float)."""
    use_float = isinstance(mark_price, float) or isinstance(index_price, float)
    c = _coerce_num(cap, use_float)
    if c < 0:
        raise FundingError(f"cap must be >= 0, got {cap!r}")
    prem = premium_rate(mark_price, index_price)
    uncapped = dampened_rate(prem, damper=damper)
    return min(c, max(-c, uncapped))


def classify_regime(premium, *, damper=DAMPER, cap=CAP_BTC_PERPETUAL) -> str:
    """Classify a premium rate into Deribit's five clamp regimes.

    Returns one of ``'deadband'``, ``'positive'``, ``'negative'``, ``'pos_cap'``, ``'neg_cap'``.
    """
    use_float = isinstance(premium, float)
    p = _coerce_num(premium, use_float)
    d = _coerce_num(damper, use_float)
    c = _coerce_num(cap, use_float)
    if d < 0 or c < 0:
        raise FundingError("damper and cap must be >= 0")
    if -d <= p <= d:
        return "deadband"
    if p > d + c:
        return "pos_cap"
    if p < -(d + c):
        return "neg_cap"
    return "positive" if p > d else "negative"


def integrate_twap(
    rates: Sequence,
    *,
    timestamps_ms: Sequence[int] | None = None,
    period_ms: int = FUNDING_PERIOD_MS,
    method: str = "trapezoid",
):
    """Integrate instantaneous 8h-equivalent rates over a window, scaled by ``elapsed / period_ms``.

    - ``method='trapezoid'`` (default): exact piecewise-linear integral over ``[t_0, t_{n-1}]``.
    - ``method='left'`` / ``'right'``: step-function integral over ``[t_0, t_{n-1}]``.
    - ``method='mean'``: equal-weight arithmetic mean (requires ``timestamps_ms is None`` or scales by
      ``elapsed / period_ms`` when timestamps are given).
    """
    if not rates:
        raise FundingError("rates must be non-empty")
    if period_ms <= 0:
        raise FundingError(f"period_ms must be > 0, got {period_ms}")
    if method not in ("trapezoid", "left", "right", "mean"):
        raise FundingError(f"unknown integration method {method!r}")

    use_float = any(isinstance(r, float) for r in rates)
    vals = [_coerce_num(r, use_float) for r in rates]
    zero = 0.0 if use_float else Fraction(0)

    if timestamps_ms is None:
        if method == "mean":
            n = len(vals)
            total = sum(vals, zero)
            return total / n if use_float else total / Fraction(n)
        if len(vals) < 2:
            raise FundingError(f"method {method!r} requires at least 2 points")
        intervals = len(vals) - 1
        if method == "trapezoid":
            two = 2.0 if use_float else Fraction(2)
            acc = sum((vals[i] + vals[i + 1]) / two for i in range(intervals))
        elif method == "left":
            acc = sum(vals[:-1], zero)
        else:
            acc = sum(vals[1:], zero)
        return acc / intervals if use_float else acc / Fraction(intervals)

    if len(timestamps_ms) != len(vals):
        raise FundingError(f"len(timestamps_ms)={len(timestamps_ms)} != len(rates)={len(vals)}")
    if len(vals) < 2:
        raise FundingError("timestamped integration requires at least 2 points")
    for i in range(1, len(timestamps_ms)):
        if timestamps_ms[i] <= timestamps_ms[i - 1]:
            raise FundingError(f"timestamps must be strictly increasing at index {i}")

    elapsed = timestamps_ms[-1] - timestamps_ms[0]
    if method == "mean":
        n = len(vals)
        mean_r = sum(vals, zero) / (float(n) if use_float else Fraction(n))
        scale = elapsed / period_ms if use_float else Fraction(elapsed, period_ms)
        return mean_r * scale

    acc = zero
    two = 2.0 if use_float else Fraction(2)
    for i in range(len(vals) - 1):
        dt_ms = timestamps_ms[i + 1] - timestamps_ms[i]
        w = dt_ms / period_ms if use_float else Fraction(dt_ms, period_ms)
        if method == "trapezoid":
            acc += ((vals[i] + vals[i + 1]) / two) * w
        elif method == "left":
            acc += vals[i] * w
        else:
            acc += vals[i + 1] * w
    return acc


def combine_inverse_8h(hourly_rates: Sequence, prev_index_prices: Sequence):
    """Exact inverse-perpetual funding accumulator conservation law across consecutive hours.

    Given hourly funding rates ``r_k`` and starting index prices ``I_{k-1} = prev_index_price[k]``,
    returns ``I_0 * sum_k (r_k / I_{k-1})``. On Deribit's ``BTC-PERPETUAL`` and ``ETH-PERPETUAL``,
    this reproduces reported ``interest_8h`` to IEEE-754 double precision (< 1e-15) across normal hours.
    """
    if not hourly_rates or len(hourly_rates) != len(prev_index_prices):
        raise FundingError("hourly_rates and prev_index_prices must be non-empty and equal length")
    use_float = any(isinstance(x, float) for x in hourly_rates) or any(isinstance(x, float) for x in prev_index_prices)
    rs = [_coerce_num(r, use_float) for r in hourly_rates]
    ps = [_coerce_num(p, use_float) for p in prev_index_prices]
    for p in ps:
        if p <= 0:
            raise FundingError(f"prev_index_price must be > 0, got {p!r}")
    zero = 0.0 if use_float else Fraction(0)
    coin_sum = sum((r / p for r, p in zip(rs, ps, strict=True)), zero)
    return ps[0] * coin_sum


def combine_naive_8h(hourly_rates: Sequence):
    """Unweighted sum of hourly funding rates (ablation baseline ignoring inverse-index drift)."""
    if not hourly_rates:
        raise FundingError("hourly_rates must be non-empty")
    use_float = any(isinstance(x, float) for x in hourly_rates)
    rs = [_coerce_num(r, use_float) for r in hourly_rates]
    return sum(rs, 0.0 if use_float else Fraction(0))


def basis_ema_mark(trade_prices: Sequence, index_prices: Sequence, *, alpha) -> list:
    """Reconstruct an EMA-smoothed perpetual mark proxy ``M_t = I_t + EMA_alpha(P_t - I_t)``.

    Models Deribit's ``Mark Price = Index + EMA_30s(Fair - Index)`` smoothing on discrete bars.
    Generic in ``Fraction`` or ``float``.
    """
    if not trade_prices or len(trade_prices) != len(index_prices):
        raise FundingError("trade_prices and index_prices must be non-empty and equal length")
    use_float = (
        isinstance(alpha, float)
        or any(isinstance(x, float) for x in trade_prices)
        or any(isinstance(x, float) for x in index_prices)
    )
    a = _coerce_num(alpha, use_float)
    one = 1.0 if use_float else Fraction(1)
    if not (0 < a <= one):
        raise FundingError(f"alpha must be in (0, 1], got {alpha!r}")
    ps = [_coerce_num(x, use_float) for x in trade_prices]
    idxs = [_coerce_num(x, use_float) for x in index_prices]
    out = []
    ema_b = None
    for p, idx in zip(ps, idxs, strict=True):
        if p <= 0 or idx <= 0:
            raise FundingError("prices must be > 0")
        raw_b = p - idx
        ema_b = raw_b if ema_b is None else a * raw_b + (one - a) * ema_b
        out.append(idx + ema_b)
    return out


# --- deterministic storage & SHA-256 manifest ------------------------------------------------------


def _write_gz_csv(path: Path, header: list[str], rows: list[list[Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".csv.gz.tmp")
    with open(tmp, "wb") as raw, gzip.GzipFile(fileobj=raw, mode="wb", mtime=0) as gz:
        w = io.TextIOWrapper(gz, encoding="utf-8", newline="")
        cw = csv.writer(w)
        cw.writerow(header)
        cw.writerows(rows)
        w.flush()
        w.detach()
    os.replace(tmp, path)


def _read_gz_csv(path: Path, expected_header: list[str]) -> list[list[str]]:
    with gzip.open(path, "rt", encoding="utf-8", newline="") as f:
        r = csv.reader(f)
        hdr = next(r, None)
        if hdr != expected_header:
            raise ValueError(f"{path}: bad header {hdr!r}, expected {expected_header!r}")
        return list(r)


def _day_dates(since: dt.datetime, until: dt.datetime) -> list[dt.datetime]:
    """Return whole UTC day starts in ``[since, until)``."""
    t = since.replace(hour=0, minute=0, second=0, microsecond=0)
    out: list[dt.datetime] = []
    while t + dt.timedelta(days=1) <= until:
        out.append(t)
        t += dt.timedelta(days=1)
    return out


def _chunk_days(days: list[dt.datetime], max_span_days: int) -> list[list[dt.datetime]]:
    """Group contiguous (or nearby) missing days into API request windows of at most ``max_span_days``."""
    if not days:
        return []
    chunks: list[list[dt.datetime]] = [[days[0]]]
    for d in days[1:]:
        span = (d - chunks[-1][0]).days + 1
        if span <= max_span_days:
            chunks[-1].append(d)
        else:
            chunks.append([d])
    return chunks


class FundingManifest:
    """``data/FUNDING_MANIFEST.json`` tracking SHA-256 and row counts for ``data/funding/``."""

    def __init__(self, data_dir: Path):
        self.data_dir = Path(data_dir)
        self.path = self.data_dir / "FUNDING_MANIFEST.json"
        self.lock = threading.RLock()
        self.entries: dict[str, dict[str, Any]] = {}
        if self.path.exists():
            self.entries = json.loads(self.path.read_text(encoding="utf-8"))["entries"]

    def put(self, key: str, entry: dict[str, Any]) -> None:
        with self.lock:
            self.entries[key] = entry
            self.save()

    def save(self) -> None:
        with self.lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            doc = {
                "sources": {
                    "history": f"Deribit {HISTORY_METHOD}",
                    "candles_60": f"Deribit {CANDLES_METHOD} (resolution=60)",
                    "chart_24h": f"Deribit {CHART_METHOD} (length=24h)",
                    "candles_1m": f"Deribit {CANDLES_METHOD} (resolution=1)",
                    "ticker": f"Deribit {TICKER_METHOD}",
                },
                "entries": dict(sorted(self.entries.items())),
            }
            tmp = self.path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(doc, indent=1) + "\n", encoding="utf-8")
            os.replace(tmp, self.path)


class FundingFetcher:
    """Resumable, polite fetcher for Deribit perpetual funding history, candles, and 24h snapshots."""

    def __init__(self, client: Client, data_dir: Path, log_path: Path, *, clock=lambda: dt.datetime.now(UTC)):
        self.client = client
        self.clock = clock
        self.data_dir = Path(data_dir)
        self.root = self.data_dir / "funding"
        self.manifest = FundingManifest(self.data_dir)
        self.log_path = Path(log_path)
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        self._log_lock = threading.Lock()

    def log(self, msg: str) -> None:
        line = f"{dt.datetime.now(UTC).strftime('%Y-%m-%dT%H:%M:%SZ')} {msg}"
        with self._log_lock, open(self.log_path, "a", encoding="utf-8") as f:
            f.write(line + "\n")

    def _done(self, key: str) -> bool:
        e = self.manifest.entries.get(key)
        if e is None:
            return False
        if e["file"] is None:
            return True
        p = self.root / e["file"]
        if not p.exists() or sha256_file(p) != e["sha256"]:
            raise RuntimeError(f"{p} is missing or differs from FUNDING_MANIFEST.json; restore or remove entry")
        return True

    def _record_csv(
        self,
        key: str,
        rel_path: Path,
        header: list[str],
        rows: list[list[Any]],
        *,
        instrument: str,
        dataset: str,
        period: str,
        expected_rows: int,
    ) -> None:
        entry: dict[str, Any] = {
            "instrument": instrument,
            "dataset": dataset,
            "period": period,
            "rows": len(rows),
            "expected_rows": expected_rows,
            "fetched_at": dt.datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        if rows:
            out = self.root / rel_path
            _write_gz_csv(out, header, rows)
            first_ts = int(rows[0][0])
            last_ts = int(rows[-1][0])
            entry.update(
                file=rel_path.as_posix(),
                bytes=out.stat().st_size,
                sha256=sha256_file(out),
                first_ts=first_ts,
                last_ts=last_ts,
                first_utc=_iso(first_ts),
                last_utc=_iso(last_ts),
            )
        else:
            entry["file"] = None
        self.manifest.put(key, entry)

    def fetch_history_days(self, instrument: str, days: list[dt.datetime]) -> int:
        """Fetch hourly ``get_funding_rate_history`` for whole UTC days ``[day 00:00, day+1 00:00]``."""
        missing = [d for d in days if not self._done(f"{instrument}/history/{d.strftime('%Y-%m-%d')}")]
        fetched = 0
        for chunk in _chunk_days(missing, MAX_HISTORY_DAYS_PER_CALL):
            start_ms = _ms(chunk[0])
            end_ms = _ms(chunk[-1] + dt.timedelta(days=1))
            # Deribit returns rows with start_timestamp < ts <= end_timestamp when aligned to hours;
            # request start_ms + 1 ms so day 0's 01:00..24:00 (24 rows) are covered cleanly.
            raw = self.client.get(
                HISTORY_METHOD,
                {"instrument_name": instrument, "start_timestamp": start_ms + 1, "end_timestamp": end_ms},
            )
            by_day: dict[str, list[dict[str, Any]]] = {d.strftime("%Y-%m-%d"): [] for d in chunk}
            for item in raw:
                ts = int(item["timestamp"])
                # Row at ts covers hour (ts - 1h, ts], so ts - 1ms belongs to its UTC day.
                day_name = dt.datetime.fromtimestamp((ts - 1) / 1000, UTC).strftime("%Y-%m-%d")
                if day_name in by_day:
                    by_day[day_name].append(item)
            for d in chunk:
                name = d.strftime("%Y-%m-%d")
                items = sorted(
                    {int(x["timestamp"]): x for x in by_day[name]}.values(), key=lambda x: int(x["timestamp"])
                )
                rows = [
                    [
                        int(x["timestamp"]),
                        repr(x["index_price"]),
                        repr(x["prev_index_price"]),
                        repr(x["interest_1h"]),
                        repr(x["interest_8h"]),
                    ]
                    for x in items
                ]
                self._record_csv(
                    f"{instrument}/history/{name}",
                    Path(instrument) / "history" / f"{name}.csv.gz",
                    HISTORY_HEADER,
                    rows,
                    instrument=instrument,
                    dataset="history",
                    period=name,
                    expected_rows=24,
                )
                fetched += 1
        self.log(f"{instrument} history fetched_days={fetched} total_days={len(days)}")
        return fetched

    def fetch_candle60_days(self, instrument: str, days: list[dt.datetime]) -> int:
        """Fetch hourly ``get_tradingview_chart_data`` (resolution=60) for whole UTC days."""
        missing = [d for d in days if not self._done(f"{instrument}/candles_60/{d.strftime('%Y-%m-%d')}")]
        fetched = 0
        for chunk in _chunk_days(missing, MAX_CANDLE60_DAYS_PER_CALL):
            start_ms = _ms(chunk[0])
            end_ms = _ms(chunk[-1] + dt.timedelta(days=1)) - 1
            res = self.client.get(
                CANDLES_METHOD,
                {
                    "instrument_name": instrument,
                    "start_timestamp": start_ms,
                    "end_timestamp": end_ms,
                    "resolution": "60",
                },
            )
            by_day: dict[str, dict[int, list[Any]]] = {d.strftime("%Y-%m-%d"): {} for d in chunk}
            ticks = res.get("ticks", [])
            opens = res.get("open", [])
            highs = res.get("high", [])
            lows = res.get("low", [])
            closes = res.get("close", [])
            vols = res.get("volume", [])
            costs = res.get("cost", [])
            for t, o, hi, lo, cl, v, co in zip(ticks, opens, highs, lows, closes, vols, costs, strict=True):
                ts = int(t)
                day_name = dt.datetime.fromtimestamp(ts / 1000, UTC).strftime("%Y-%m-%d")
                if day_name in by_day:
                    by_day[day_name][ts] = [ts, repr(o), repr(hi), repr(lo), repr(cl), repr(v), repr(co)]
            for d in chunk:
                name = d.strftime("%Y-%m-%d")
                rows = [by_day[name][ts] for ts in sorted(by_day[name])]
                self._record_csv(
                    f"{instrument}/candles_60/{name}",
                    Path(instrument) / "candles_60" / f"{name}.csv.gz",
                    CANDLES_HEADER,
                    rows,
                    instrument=instrument,
                    dataset="candles_60",
                    period=name,
                    expected_rows=24,
                )
                fetched += 1
        self.log(f"{instrument} candles_60 fetched_days={fetched} total_days={len(days)}")
        return fetched

    def fetch_snapshot_24h(self, instrument: str, tag: str, *, ticker_samples: int = 5) -> None:
        """Capture 24h 1-minute ``get_funding_chart_data``, matching 1m candles, and live ``ticker`` probes."""
        chart_key = f"{instrument}/chart_24h/{tag}"
        candle_key = f"{instrument}/candles_1m/{tag}"
        ticker_key = f"{instrument}/ticker/{tag}"

        if not self._done(chart_key):
            res = self.client.get(CHART_METHOD, {"instrument_name": instrument, "length": "24h"})
            pts = sorted(
                {int(p["timestamp"]): p for p in res.get("data", [])}.values(), key=lambda x: int(x["timestamp"])
            )
            rows = [[int(p["timestamp"]), repr(p["index_price"]), repr(p["interest_8h"])] for p in pts]
            self._record_csv(
                chart_key,
                Path(instrument) / "chart_24h" / f"{tag}.csv.gz",
                CHART_HEADER,
                rows,
                instrument=instrument,
                dataset="chart_24h",
                period=tag,
                expected_rows=1440,
            )
            t0, t1 = (int(pts[0]["timestamp"]), int(pts[-1]["timestamp"])) if pts else (None, None)
        else:
            e = self.manifest.entries[chart_key]
            t0, t1 = e.get("first_ts"), e.get("last_ts")

        if t0 is not None and t1 is not None and not self._done(candle_key):
            res = self.client.get(
                CANDLES_METHOD,
                {
                    "instrument_name": instrument,
                    "start_timestamp": t0 - 60_000,
                    "end_timestamp": t1 + 60_000,
                    "resolution": "1",
                },
            )
            by_ts: dict[int, list[Any]] = {}
            for t, o, hi, lo, cl, v, co in zip(
                res.get("ticks", []),
                res.get("open", []),
                res.get("high", []),
                res.get("low", []),
                res.get("close", []),
                res.get("volume", []),
                res.get("cost", []),
                strict=True,
            ):
                ts = int(t)
                by_ts[ts] = [ts, repr(o), repr(hi), repr(lo), repr(cl), repr(v), repr(co)]
            rows = [by_ts[ts] for ts in sorted(by_ts)]
            self._record_csv(
                candle_key,
                Path(instrument) / "candles_1m" / f"{tag}.csv.gz",
                CANDLES_HEADER,
                rows,
                instrument=instrument,
                dataset="candles_1m",
                period=tag,
                expected_rows=len(rows),
            )

        if ticker_samples > 0 and not self._done(ticker_key):
            samples = []
            for idx_s in range(ticker_samples):
                tk = self.client.get(TICKER_METHOD, {"instrument_name": instrument})
                samples.append(
                    {
                        "timestamp": int(tk["timestamp"]),
                        "index_price": repr(tk["index_price"]),
                        "mark_price": repr(tk["mark_price"]),
                        "last_price": repr(tk.get("last_price")),
                        "current_funding": repr(tk["current_funding"]),
                        "funding_8h": repr(tk["funding_8h"]),
                        "interest_value": repr(tk.get("interest_value")),
                    }
                )
                if idx_s + 1 < ticker_samples:
                    self.client.sleep(0.25)
            rel = Path(instrument) / "ticker" / f"{tag}.json"
            out = self.root / rel
            out.parent.mkdir(parents=True, exist_ok=True)
            tmp = out.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(samples, indent=2) + "\n", encoding="utf-8")
            os.replace(tmp, out)
            first_ts = samples[0]["timestamp"]
            last_ts = samples[-1]["timestamp"]
            self.manifest.put(
                ticker_key,
                {
                    "instrument": instrument,
                    "dataset": "ticker",
                    "period": tag,
                    "rows": len(samples),
                    "expected_rows": ticker_samples,
                    "fetched_at": dt.datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "file": rel.as_posix(),
                    "bytes": out.stat().st_size,
                    "sha256": sha256_file(out),
                    "first_ts": first_ts,
                    "last_ts": last_ts,
                    "first_utc": _iso(first_ts),
                    "last_utc": _iso(last_ts),
                },
            )
        self.log(f"{instrument} snapshot_24h tag={tag} done")

    def run(
        self,
        instruments: Sequence[str],
        since: dt.datetime,
        until: dt.datetime,
        *,
        include_24h: bool = True,
        snapshot_tag: str | None = None,
        ticker_samples: int = 5,
    ) -> None:
        """Fetch hourly history + hourly candles (and optional 24h 1m snapshot) for all instruments."""
        latest = self.clock() - PUBLISH_LAG
        if until > latest:
            raise ValueError(f"until {until.isoformat()} is later than now - {PUBLISH_LAG} ({latest.isoformat()})")
        days = _day_dates(since, until)
        if not days:
            raise ValueError(f"no whole UTC days in [{since.isoformat()}, {until.isoformat()})")
        tag = snapshot_tag or until.strftime("%Y-%m-%d")

        def one(inst: str) -> None:
            self.fetch_history_days(inst, days)
            self.fetch_candle60_days(inst, days)
            if include_24h:
                self.fetch_snapshot_24h(inst, tag, ticker_samples=ticker_samples)

        t0 = time.monotonic()
        with ThreadPoolExecutor(max(1, len(instruments))) as ex:
            for fut in [ex.submit(one, inst) for inst in instruments]:
                fut.result()
        self.log(
            f"all finished in {time.monotonic() - t0:.1f}s, calls={self.client.calls} retries={self.client.retries}"
        )


def verify_funding(data_dir: Path) -> list[str]:
    """Verify ``data/funding/`` against ``data/FUNDING_MANIFEST.json``; return list of problems."""
    data_dir = Path(data_dir)
    m = FundingManifest(data_dir)
    root = data_dir / "funding"
    if not m.path.exists():
        if root.exists() and any(root.rglob("*")):
            return [f"missing {m.path} while {root} contains files"]
        return []
    problems: list[str] = []
    listed: set[Path] = set()
    headers = {
        "history": HISTORY_HEADER,
        "candles_60": CANDLES_HEADER,
        "chart_24h": CHART_HEADER,
        "candles_1m": CANDLES_HEADER,
    }
    for key, e in m.entries.items():
        if e["file"] is None:
            continue
        p = root / e["file"]
        listed.add(p.resolve())
        if not p.exists():
            problems.append(f"funding {key}: missing {p}")
            continue
        if sha256_file(p) != e["sha256"]:
            problems.append(f"funding {key}: sha256 mismatch")
            continue
        ds = e["dataset"]
        if ds == "ticker":
            obj = json.loads(p.read_text(encoding="utf-8"))
            ts = [int(x["timestamp"]) for x in obj]
        else:
            rows = _read_gz_csv(p, headers[ds])
            ts = [int(r[0]) for r in rows]
        if len(ts) != e["rows"] or (ts and (ts[0] != e["first_ts"] or ts[-1] != e["last_ts"])):
            problems.append(f"funding {key}: rows/timestamps differ from manifest")
    if root.exists():
        for p in list(root.rglob("*.csv.gz")) + list(root.rglob("*.json")):
            if p.resolve() not in listed:
                problems.append(f"unlisted funding file {p}")
    return problems


# --- data loading & residual forensics -------------------------------------------------------------


@dataclass(frozen=True)
class HistoryRow:
    timestamp_ms: int
    index_price_str: str
    prev_index_price_str: str
    interest_1h_str: str
    interest_8h_str: str

    @property
    def index_price(self) -> float:
        return float(self.index_price_str)

    @property
    def prev_index_price(self) -> float:
        return float(self.prev_index_price_str)

    @property
    def interest_1h(self) -> float:
        return float(self.interest_1h_str)

    @property
    def interest_8h(self) -> float:
        return float(self.interest_8h_str)


@dataclass(frozen=True)
class CandleRow:
    timestamp_ms: int
    open_str: str
    high_str: str
    low_str: str
    close_str: str
    volume_str: str
    cost_str: str

    @property
    def open(self) -> float:
        return float(self.open_str)

    @property
    def close(self) -> float:
        return float(self.close_str)


def load_funding_history(data_dir: Path, instrument: str) -> list[HistoryRow]:
    """Load all hourly funding history files for ``instrument`` sorted by ``timestamp_ms``."""
    m = FundingManifest(data_dir)
    root = Path(data_dir) / "funding"
    by_ts: dict[int, HistoryRow] = {}
    for e in m.entries.values():
        if e["instrument"] != instrument or e["dataset"] != "history" or e["file"] is None:
            continue
        for r in _read_gz_csv(root / e["file"], HISTORY_HEADER):
            ts = int(r[0])
            by_ts[ts] = HistoryRow(ts, r[1], r[2], r[3], r[4])
    return [by_ts[ts] for ts in sorted(by_ts)]


def load_candles(
    data_dir: Path, instrument: str, dataset: str = "candles_60", *, period: str | None = None
) -> dict[int, CandleRow]:
    """Load OHLCV candles from ``data/funding/`` keyed by ``timestamp_ms``."""
    m = FundingManifest(data_dir)
    root = Path(data_dir) / "funding"
    out: dict[int, CandleRow] = {}
    for e in m.entries.values():
        if e["instrument"] != instrument or e["dataset"] != dataset or e["file"] is None:
            continue
        if period is not None and e["period"] != period:
            continue
        for r in _read_gz_csv(root / e["file"], CANDLES_HEADER):
            ts = int(r[0])
            out[ts] = CandleRow(ts, r[1], r[2], r[3], r[4], r[5], r[6])
    return out


def load_latest_chart_24h(data_dir: Path, instrument: str) -> tuple[str | None, list[tuple[int, str, str]]]:
    """Load the latest ``chart_24h`` snapshot for ``instrument`` as ``(tag, [(ts, idx_str, rate_str), ...])``."""
    m = FundingManifest(data_dir)
    root = Path(data_dir) / "funding"
    cand = [
        e
        for e in m.entries.values()
        if e["instrument"] == instrument and e["dataset"] == "chart_24h" and e["file"] is not None
    ]
    if not cand:
        return None, []
    latest = max(cand, key=lambda e: e["period"])
    rows = _read_gz_csv(root / latest["file"], CHART_HEADER)
    return latest["period"], [(int(r[0]), r[1], r[2]) for r in rows]


def load_latest_ticker(data_dir: Path, instrument: str) -> tuple[str | None, list[dict[str, Any]]]:
    """Load the latest saved live ``ticker`` probes for ``instrument``."""
    m = FundingManifest(data_dir)
    root = Path(data_dir) / "funding"
    cand = [
        e
        for e in m.entries.values()
        if e["instrument"] == instrument and e["dataset"] == "ticker" and e["file"] is not None
    ]
    if not cand:
        return None, []
    latest = max(cand, key=lambda e: e["period"])
    return latest["period"], json.loads((root / latest["file"]).read_text(encoding="utf-8"))


def _error_summary(preds: Sequence[float], pubs: Sequence[float]) -> dict[str, Any]:
    if not preds:
        return {"n": 0}
    diffs = [p - y for p, y in zip(preds, pubs, strict=True)]
    adiffs = sorted(abs(d) for d in diffs)
    n = len(diffs)
    bias = math.fsum(diffs) / n
    mae = math.fsum(adiffs) / n
    rmse = math.sqrt(math.fsum(d * d for d in diffs) / n)
    p95 = adiffs[min(n - 1, int(0.95 * (n - 1)))]
    med = st.median(adiffs)
    sign_mismatch = sum(1 for p, y in zip(preds, pubs, strict=True) if (p > 0 and y < 0) or (p < 0 and y > 0))
    # Pearson correlation (safe when constant)
    mean_p = math.fsum(preds) / n
    mean_y = math.fsum(pubs) / n
    num = math.fsum((p - mean_p) * (y - mean_y) for p, y in zip(preds, pubs, strict=True))
    den_p = math.fsum((p - mean_p) ** 2 for p in preds)
    den_y = math.fsum((y - mean_y) ** 2 for y in pubs)
    corr = num / math.sqrt(den_p * den_y) if den_p > 0 and den_y > 0 else None
    return {
        "n": n,
        "pub_mean": mean_y,
        "pred_mean": mean_p,
        "bias": bias,
        "mae": mae,
        "rmse": rmse,
        "median_abs": med,
        "p95_abs": p95,
        "max_abs": adiffs[-1],
        "bias_bps": bias * 1e4,
        "mae_bps": mae * 1e4,
        "rmse_bps": rmse * 1e4,
        "p95_bps": p95 * 1e4,
        "max_abs_bps": adiffs[-1] * 1e4,
        "corr": corr,
        "sign_mismatch": sign_mismatch,
        "sign_mismatch_pct": 100.0 * sign_mismatch / n,
    }


def audit_instrument(
    data_dir: Path,
    instrument: str,
    *,
    start_ms: int | None = None,
    end_ms: int | None = None,
    exact_check: bool = True,
    return_series: bool = False,
) -> dict[str, Any]:
    """Run full residual forensics on ``instrument`` from locally fetched ``data/funding/``."""
    cap_frac = instrument_cap(instrument)
    cap_f = float(cap_frac)
    damper_f = float(DAMPER)

    hist_all = load_funding_history(data_dir, instrument)
    hist = [
        r
        for r in hist_all
        if (start_ms is None or r.timestamp_ms >= start_ms) and (end_ms is None or r.timestamp_ms < end_ms)
    ]
    if len(hist) < 9:
        raise FundingError(f"{instrument}: need at least 9 hourly history rows, found {len(hist)}")
    candles = load_candles(data_dir, instrument, "candles_60")

    # 1. Exact inverse-perpetual accumulator conservation law (interest_1h -> interest_8h)
    cons_exact_preds: list[float] = []
    cons_naive_preds: list[float] = []
    cons_pubs: list[float] = []
    cons_ts: list[int] = []
    cons_outliers: list[dict[str, Any]] = []
    cons_exact_float_max_diff = 0.0
    exact_1e15 = 0

    for i in range(7, len(hist)):
        win = hist[i - 7 : i + 1]
        if any(win[k].timestamp_ms - win[k - 1].timestamp_ms != HOUR_MS for k in range(1, 8)):
            continue
        r1_f = [x.interest_1h for x in win]
        p_f = [x.prev_index_price for x in win]
        pred_f = combine_inverse_8h(r1_f, p_f)
        if exact_check:
            r1_q = [Fraction(x.interest_1h_str) for x in win]
            p_q = [Fraction(x.prev_index_price_str) for x in win]
            pred_q = float(combine_inverse_8h(r1_q, p_q))
            cons_exact_float_max_diff = max(cons_exact_float_max_diff, abs(pred_q - pred_f))
            pred_use = pred_q
        else:
            pred_use = pred_f
        naive_f = combine_naive_8h(r1_f)
        pub = hist[i].interest_8h
        diff = pred_use - pub
        if abs(diff) < 1e-15:
            exact_1e15 += 1
        elif abs(diff) > 1e-12:
            cons_outliers.append(
                {
                    "timestamp_ms": hist[i].timestamp_ms,
                    "utc": _iso(hist[i].timestamp_ms),
                    "diff": diff,
                    "diff_bps": diff * 1e4,
                    "interest_8h": pub,
                    "interest_1h": hist[i].interest_1h,
                }
            )
        cons_exact_preds.append(pred_use)
        cons_naive_preds.append(naive_f)
        cons_pubs.append(pub)
        cons_ts.append(hist[i].timestamp_ms)

    cons_outliers.sort(key=lambda x: abs(x["diff"]), reverse=True)

    # 2. From-scratch hourly rebuild (perp hourly close vs index_price -> damper/cap -> 8h & 1h TWAP)
    inst_rate_f: list[float | None] = []
    inst_rate_q: list[Fraction | None] = []
    inst_regime: list[str | None] = []
    inst_parity_max = 0.0

    for r in hist:
        c_row = candles.get(r.timestamp_ms - HOUR_MS)
        if c_row is None:
            inst_rate_f.append(None)
            inst_rate_q.append(None)
            inst_regime.append(None)
            continue
        rf = funding_rate(c_row.close, r.index_price, damper=damper_f, cap=cap_f)
        inst_rate_f.append(rf)
        if exact_check:
            m_q = Fraction(c_row.close_str)
            i_q = Fraction(r.index_price_str)
            prem_q = premium_rate(m_q, i_q)
            rq = funding_rate(m_q, i_q, damper=DAMPER, cap=cap_frac)
            inst_rate_q.append(rq)
            inst_regime.append(classify_regime(prem_q, damper=DAMPER, cap=cap_frac))
            inst_parity_max = max(inst_parity_max, abs(float(rq) - rf))
        else:
            prem_f = premium_rate(c_row.close, r.index_price)
            inst_rate_q.append(None)
            inst_regime.append(classify_regime(prem_f, damper=damper_f, cap=cap_f))

    # 8h and 1h trapezoid TWAP integration
    reb8_preds: list[float] = []
    reb8_pubs: list[float] = []
    reb8_ts: list[int] = []
    reb1_preds: list[float] = []
    reb1_pubs: list[float] = []
    reb8_parity_max = 0.0

    for i in range(8, len(hist)):
        win_ts = [hist[j].timestamp_ms for j in range(i - 8, i + 1)]
        if any(win_ts[k] - win_ts[k - 1] != HOUR_MS for k in range(1, 9)):
            continue
        if any(inst_rate_f[j] is None for j in range(i - 8, i + 1)):
            continue
        win_f = [inst_rate_f[j] for j in range(i - 8, i + 1)]
        p8_f = integrate_twap(win_f, timestamps_ms=win_ts, period_ms=FUNDING_PERIOD_MS, method="trapezoid")
        p1_f = integrate_twap(win_f[-2:], timestamps_ms=win_ts[-2:], period_ms=FUNDING_PERIOD_MS, method="trapezoid")
        if exact_check:
            win_q = [inst_rate_q[j] for j in range(i - 8, i + 1)]
            p8_q = float(integrate_twap(win_q, timestamps_ms=win_ts, period_ms=FUNDING_PERIOD_MS, method="trapezoid"))
            reb8_parity_max = max(reb8_parity_max, abs(p8_q - p8_f))
            p8_use = p8_q
        else:
            p8_use = p8_f
        reb8_preds.append(p8_use)
        reb8_pubs.append(hist[i].interest_8h)
        reb8_ts.append(hist[i].timestamp_ms)
        reb1_preds.append(p1_f)
        reb1_pubs.append(hist[i].interest_1h)

    # Clamp-regime breakdown (both by published 8h/1h regime and instantaneous rebuilt regime)
    def _regime_buckets(preds: Sequence[float], pubs: Sequence[float], cap_val: float) -> dict[str, Any]:
        buckets: dict[str, tuple[list[float], list[float]]] = {
            "deadband_zero": ([], []),
            "positive": ([], []),
            "negative": ([], []),
        }
        cap_hits_pub = 0
        cap_hits_pred = 0
        for p, y in zip(preds, pubs, strict=True):
            if abs(y) >= cap_val - 1e-12:
                cap_hits_pub += 1
            if abs(p) >= cap_val - 1e-12:
                cap_hits_pred += 1
            if y == 0.0:
                buckets["deadband_zero"][0].append(p)
                buckets["deadband_zero"][1].append(y)
            elif y > 0.0:
                buckets["positive"][0].append(p)
                buckets["positive"][1].append(y)
            else:
                buckets["negative"][0].append(p)
                buckets["negative"][1].append(y)
        total = len(pubs)
        out: dict[str, Any] = {"cap_hits_pub": cap_hits_pub, "cap_hits_pred": cap_hits_pred}
        for name, (ps, ys) in buckets.items():
            summary = _error_summary(ps, ys)
            summary["share_pct"] = 100.0 * len(ys) / total if total else 0.0
            if name == "deadband_zero" and ps:
                exact_zero = sum(1 for x in ps if x == 0.0)
                summary["pred_exact_zero"] = exact_zero
                summary["pred_exact_zero_pct"] = 100.0 * exact_zero / len(ps)
            out[name] = summary
        return out

    inst_regime_counts: dict[str, int] = {k: 0 for k in ("deadband", "positive", "negative", "pos_cap", "neg_cap")}
    for rg in inst_regime:
        if rg is not None:
            inst_regime_counts[rg] += 1

    # 3. High-resolution 24h 1-minute audit (if captured)
    chart_tag, chart_pts = load_latest_chart_24h(data_dir, instrument)
    audit_1m: dict[str, Any] | None = None
    series_1m: dict[str, Any] | None = None
    if chart_tag is not None and chart_pts:
        c1m = load_candles(data_dir, instrument, "candles_1m", period=chart_tag)
        ts_1m: list[int] = []
        raw_px_1m: list[float] = []
        idx_1m: list[float] = []
        pub_1m: list[float] = []
        for ts, idx_s, rate_s in chart_pts:
            # Empirically verified alignment: chart row at timestamp T matches 1m candle T's close!
            bar = c1m.get(ts)
            if bar is None:
                continue
            ts_1m.append(ts)
            raw_px_1m.append(bar.close)
            idx_1m.append(float(idx_s))
            pub_1m.append(float(rate_s))
        if ts_1m:
            pred_raw_1m = [
                funding_rate(px, idx, damper=damper_f, cap=cap_f) for px, idx in zip(raw_px_1m, idx_1m, strict=True)
            ]
            ema_marks = basis_ema_mark(raw_px_1m, idx_1m, alpha=0.5)
            pred_ema_1m = [
                funding_rate(mk, idx, damper=damper_f, cap=cap_f) for mk, idx in zip(ema_marks, idx_1m, strict=True)
            ]
            audit_1m = {
                "tag": chart_tag,
                "n": len(ts_1m),
                "first_utc": _iso(ts_1m[0]),
                "last_utc": _iso(ts_1m[-1]),
                "raw_1m_close": _error_summary(pred_raw_1m, pub_1m),
                "ema_alpha_050": _error_summary(pred_ema_1m, pub_1m),
                "regimes_raw": _regime_buckets(pred_raw_1m, pub_1m, cap_f),
                "regimes_ema": _regime_buckets(pred_ema_1m, pub_1m, cap_f),
            }
            if return_series:
                series_1m = {
                    "timestamps_ms": ts_1m,
                    "pub": pub_1m,
                    "pred_raw": pred_raw_1m,
                    "pred_ema": pred_ema_1m,
                }

    # 4. Live ticker exact Fraction verification & rounding-grid forensics (if captured)
    tk_tag, tk_samples = load_latest_ticker(data_dir, instrument)
    audit_ticker: dict[str, Any] | None = None
    if tk_tag is not None and tk_samples:
        tk_diffs: list[float] = []
        tk_nonzero_diffs: list[float] = []
        tk_rows: list[dict[str, Any]] = []
        for s in tk_samples:
            mk_q = Fraction(s["mark_price"])
            idx_q = Fraction(s["index_price"])
            pub_q = Fraction(s["current_funding"])
            prem_q = premium_rate(mk_q, idx_q)
            pred_q = funding_rate(mk_q, idx_q, damper=DAMPER, cap=cap_frac)
            diff_f = float(pred_q - pub_q)
            tk_diffs.append(abs(diff_f))
            if pub_q != 0 or pred_q != 0:
                tk_nonzero_diffs.append(abs(diff_f))
            tk_rows.append(
                {
                    "timestamp_ms": s["timestamp"],
                    "utc": _iso(s["timestamp"]),
                    "premium_bps": float(prem_q) * 1e4,
                    "exact_funding": float(pred_q),
                    "reported_current_funding": float(pub_q),
                    "diff": diff_f,
                    "regime": classify_regime(prem_q, damper=DAMPER, cap=cap_frac),
                }
            )
        audit_ticker = {
            "tag": tk_tag,
            "n": len(tk_samples),
            "max_abs_diff": max(tk_diffs),
            "max_abs_diff_nonzero": max(tk_nonzero_diffs) if tk_nonzero_diffs else 0.0,
            "samples": tk_rows,
        }

    result: dict[str, Any] = {
        "instrument": instrument,
        "damper": str(DAMPER),
        "cap": str(cap_frac),
        "window": {
            "rows": len(hist),
            "days": (hist[-1].timestamp_ms - hist[0].timestamp_ms + HOUR_MS) / DAY_MS,
            "first_ts": hist[0].timestamp_ms,
            "last_ts": hist[-1].timestamp_ms,
            "first_utc": _iso(hist[0].timestamp_ms),
            "last_utc": _iso(hist[-1].timestamp_ms),
        },
        "exact_float_parity": {
            "instantaneous_max_abs": inst_parity_max,
            "twap_8h_max_abs": reb8_parity_max,
            "conservation_8h_max_abs": cons_exact_float_max_diff,
        },
        "conservation_8h": {
            "exact_inverse_weighted": {
                **_error_summary(cons_exact_preds, cons_pubs),
                "exact_lt_1e15": exact_1e15,
                "exact_lt_1e15_pct": 100.0 * exact_1e15 / len(cons_pubs) if cons_pubs else 0.0,
            },
            "naive_unweighted_sum": _error_summary(cons_naive_preds, cons_pubs),
            "top_outliers": cons_outliers[:10],
        },
        "hourly_rebuild_8h": {
            "overall": _error_summary(reb8_preds, reb8_pubs),
            "regimes": _regime_buckets(reb8_preds, reb8_pubs, cap_f),
            "instantaneous_regime_counts": inst_regime_counts,
        },
        "hourly_rebuild_1h": {
            "overall": _error_summary(reb1_preds, reb1_pubs),
            "regimes": _regime_buckets(reb1_preds, reb1_pubs, cap_f / 8.0),
        },
        "snapshot_1m_24h": audit_1m,
        "live_ticker": audit_ticker,
    }
    if return_series:
        result["series"] = {
            "conservation_ts": cons_ts,
            "conservation_exact_err": [abs(p - y) for p, y in zip(cons_exact_preds, cons_pubs, strict=True)],
            "conservation_naive_err": [abs(p - y) for p, y in zip(cons_naive_preds, cons_pubs, strict=True)],
            "rebuild_8h_ts": reb8_ts,
            "rebuild_8h_pub": reb8_pubs,
            "rebuild_8h_pred": reb8_preds,
            "snapshot_1m": series_1m,
        }
    return result

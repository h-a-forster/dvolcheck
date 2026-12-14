"""Live recorder for a DVOL settlement window, over Deribit's public REST API (no key, stdlib only).

Streams, one thread each, polled every `interval` seconds:
- `dvol-<CUR>`: `get_volatility_index_data` at 1 s resolution over the last `lookback` seconds, so a
  missed poll is filled by the overlap of the next one (dedupe on timestamp when reading);
- `options-<CUR>`: `get_book_summary_by_currency(kind=option)`, best bid/ask, mark and mark IV of every
  option expiring within `expiry_days` of the window start (the expiries the DVOL recipe can use).

Each record is one JSON line appended to `<out>/<stream>.ndjson` and flushed as it arrives. A failed
poll or write is logged and retried with exponential backoff; the recorder never stops before `end`. An
option whose name can't be parsed is skipped (logged once). A stream that dies anyway is logged, stops the
others and makes `run` return False, so the process exits non-zero and its service manager can restart it.
"""

from __future__ import annotations

import datetime as dt
import json
import threading
import time
from pathlib import Path

from .deribit_rest import Client

UTC = dt.UTC
OPTION_FIELDS = (
    "instrument_name",
    "bid_price",
    "ask_price",
    "mark_price",
    "mark_iv",
    "underlying_price",
    "underlying_index",
    "interest_rate",
    "creation_timestamp",
)
MONTHS = {
    m: i for i, m in enumerate(["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"], 1)
}


def expiry_of(instrument: str) -> dt.datetime:
    """`BTC-25DEC26-100000-C` -> 2026-12-25 08:00 UTC."""
    d = instrument.split("-")[1]
    day, mon, yy = int(d[:-5]), MONTHS[d[-5:-2]], int(d[-2:])
    return dt.datetime(2000 + yy, mon, day, 8, tzinfo=UTC)


class Recorder:
    def __init__(
        self,
        client: Client,
        out: Path,
        start: dt.datetime,
        end: dt.datetime,
        currencies=("BTC", "ETH"),
        interval: float = 1.0,
        lookback: int = 60,
        expiry_days=(0, 70),
        log_path: Path | None = None,
        clock=time.time,
        backoff_max: float = 30.0,
    ):
        self.client, self.out, self.start, self.end = client, Path(out), start, end
        self.currencies, self.interval, self.lookback = tuple(currencies), interval, lookback
        self.expiry_lo = start + dt.timedelta(days=expiry_days[0])
        self.expiry_hi = start + dt.timedelta(days=expiry_days[1])
        self.log_path = Path(log_path) if log_path else self.out / "record-live.log"
        self.clock, self.backoff_max = clock, backoff_max
        self.counts: dict[str, int] = {}
        self.errors: dict[str, int] = {}
        self.dead: list[str] = []
        self._bad_names: set[str] = set()
        self._lock = threading.Lock()
        self._stop = threading.Event()

    def log(self, msg: str) -> None:
        line = f"{dt.datetime.now(UTC).isoformat(timespec='seconds')} {msg}\n"
        with self._lock:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.log_path, "a", encoding="utf-8") as f:
                f.write(line)

    def _poll_dvol(self, cur: str, now_ms: int) -> dict:
        r = self.client.get(
            "public/get_volatility_index_data",
            {
                "currency": cur,
                "resolution": "1",
                "start_timestamp": now_ms - self.lookback * 1000,
                "end_timestamp": now_ms,
            },
        )
        return {"data": r.get("data", [])}

    def _poll_options(self, cur: str, now_ms: int) -> dict:
        rows = self.client.get("public/get_book_summary_by_currency", {"currency": cur, "kind": "option"})
        keep = []
        for o in rows:
            name = o.get("instrument_name")
            try:
                expiry = expiry_of(name)
            except (AttributeError, IndexError, KeyError, ValueError):
                if name not in self._bad_names:
                    self._bad_names.add(name)
                    self.log(f"options-{cur} skipping unparseable instrument {name!r}")
                continue
            if self.expiry_lo <= expiry <= self.expiry_hi:
                keep.append([o.get(k) for k in OPTION_FIELDS])
        return {"fields": OPTION_FIELDS, "rows": keep}

    def _run_stream(self, name: str, poll, cur: str) -> None:
        try:
            self._stream(name, poll, cur)
        except BaseException as e:  # noqa: BLE001 - a dead stream must be logged and end the run loudly
            with self._lock:
                self.dead.append(name)
            self._stop.set()  # before logging, which can fail on the same disk
            self.log(f"{name} died: {e!r}; stopping all streams")

    def _stream(self, name: str, poll, cur: str) -> None:
        path = self.out / f"{name}.ndjson"
        failures = 0
        end_s = self.end.timestamp()
        with open(path, "a", encoding="utf-8") as f:
            next_t = max(self.clock(), self.start.timestamp())
            while not self._stop.is_set():
                if next_t >= end_s:
                    break
                delay = next_t - self.clock()
                if delay > 0 and self._stop.wait(delay):
                    break
                t0 = self.clock()
                try:
                    payload = poll(cur, int(t0 * 1000))
                    rec = {"t_req_ms": int(t0 * 1000), "t_recv_ms": int(self.clock() * 1000), **payload}
                    f.write(json.dumps(rec, separators=(",", ":")) + "\n")
                    f.flush()
                except Exception as e:  # noqa: BLE001 - a recorder must outlive any single failure
                    failures += 1
                    with self._lock:
                        self.errors[name] = self.errors.get(name, 0) + 1
                    backoff = min(self.backoff_max, self.interval * 2 ** min(failures, 10))
                    self.log(f"{name} error #{failures}: {e!r}; retry in {backoff:.1f}s")
                    next_t = self.clock() + backoff
                    continue
                if failures:
                    self.log(f"{name} recovered after {failures} failure(s)")
                failures = 0
                with self._lock:
                    self.counts[name] = self.counts.get(name, 0) + 1
                next_t += self.interval
                if next_t < self.clock() - self.interval:  # fell behind: skip ahead, don't burst
                    next_t = self.clock()

    def run(self, progress_every: float = 60.0) -> bool:
        """Record until `end` (or `stop`); False if a stream died."""
        self.out.mkdir(parents=True, exist_ok=True)
        self.log(
            f"start window {self.start.isoformat()} .. {self.end.isoformat()} currencies={self.currencies} "
            f"interval={self.interval}s expiries {self.expiry_lo.date()}..{self.expiry_hi.date()} out={self.out}"
        )
        threads = []
        for cur in self.currencies:
            for name, poll in ((f"dvol-{cur}", self._poll_dvol), (f"options-{cur}", self._poll_options)):
                t = threading.Thread(target=self._run_stream, args=(name, poll, cur), name=name, daemon=True)
                t.start()
                threads.append(t)
        try:
            while any(t.is_alive() for t in threads):
                for t in threads:
                    t.join(timeout=progress_every / max(len(threads), 1))
                if any(t.is_alive() for t in threads) and self.clock() >= self.start.timestamp():
                    recs = dict(sorted(self.counts.items()))
                    errs = dict(sorted(self.errors.items()))
                    self.log(f"progress records={recs} errors={errs}")
        except KeyboardInterrupt:
            self._stop.set()
            for t in threads:
                t.join(timeout=5)
            self.log("interrupted")
        dead = f" DEAD={self.dead}" if self.dead else ""
        self.log(f"done records={dict(sorted(self.counts.items()))} errors={dict(sorted(self.errors.items()))}{dead}")
        return not self.dead

    def stop(self) -> None:
        self._stop.set()

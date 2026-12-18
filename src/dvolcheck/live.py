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
import gzip
import json
import os
import threading
import time
import zlib
from collections.abc import Iterator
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


def _matches_keys(obj: object, required_keys: tuple[str, ...]) -> bool:
    return isinstance(obj, dict) and all(k in obj for k in required_keys)


def _decode_sequence(s: str, start: int, decoder: json.JSONDecoder) -> tuple[list[object], int]:
    objs: list[object] = []
    pos = start
    n = len(s)
    while pos < n:
        while pos < n and s[pos].isspace():
            pos += 1
        if pos >= n:
            break
        try:
            obj, end = decoder.raw_decode(s, pos)
        except json.JSONDecodeError:
            break
        objs.append(obj)
        pos = end
    return objs, pos


def _recover_after_torn_prefix(
    s: str,
    start: int,
    decoder: json.JSONDecoder,
    required_keys: tuple[str, ...],
) -> list[dict]:
    n = len(s)
    idx = s.find("{", 1 if start == 0 else start)
    while idx != -1:
        objs, end = _decode_sequence(s, idx, decoder)
        if objs and end == n:
            matched = [o for o in objs if _matches_keys(o, required_keys)]
            if matched:
                return matched
        idx = s.find("{", idx + 1)
    return []


def _recover_ndjson_line(s: str, required_keys: tuple[str, ...] = ()) -> list[dict]:
    """Recover complete JSON object(s) from a malformed or merged NDJSON line."""
    decoder = json.JSONDecoder()
    objs, end = _decode_sequence(s, 0, decoder)
    if objs:
        recovered = [o for o in objs if _matches_keys(o, required_keys)]
        if end < len(s):
            recovered.extend(_recover_after_torn_prefix(s, end, decoder, required_keys))
        return recovered
    return _recover_after_torn_prefix(s, 0, decoder, required_keys)


def iter_ndjson(
    path: Path | str,
    *,
    required_keys: tuple[str, ...] = (),
) -> Iterator[dict]:
    """Yield JSON object records from an NDJSON (or `.ndjson.gz`) file, tolerating torn or merged lines."""
    p = Path(path)
    is_gz = p.suffix == ".gz"
    opener = gzip.open if is_gz else open
    try:
        with opener(p, "rt", encoding="utf-8", errors="replace") as f:
            for line in f:
                s = line.strip()
                if not s:
                    continue
                try:
                    obj = json.loads(s)
                except json.JSONDecodeError:
                    yield from _recover_ndjson_line(s, required_keys)
                else:
                    if _matches_keys(obj, required_keys):
                        yield obj
    except (EOFError, gzip.BadGzipFile, zlib.error):
        if not is_gz:
            raise


def repair_ndjson_tail(
    path: Path | str,
    *,
    required_keys: tuple[str, ...] = (),
) -> str | None:
    """Repair an unterminated or torn trailing line before appending to an NDJSON file.

    Returns a short human-readable description if the file was modified, else None.
    """
    p = Path(path)
    if not p.exists():
        return None
    with open(p, "r+b") as f:
        size = f.seek(0, os.SEEK_END)
        if size == 0:
            return None
        f.seek(size - 1)
        if f.read(1) == b"\n":
            return None
        pos = size
        tail_start = 0
        chunk_size = 65536
        while pos > 0:
            read_size = min(chunk_size, pos)
            pos -= read_size
            f.seek(pos)
            chunk = f.read(read_size)
            nl = chunk.rfind(b"\n")
            if nl != -1:
                tail_start = pos + nl + 1
                break
        f.seek(tail_start)
        tail = f.read(size - tail_start)
        tail_len = len(tail)
        try:
            text = tail.decode("utf-8").strip()
        except UnicodeDecodeError:
            text = ""
        recovered: list[dict] = []
        if text:
            try:
                obj = json.loads(text)
            except json.JSONDecodeError:
                recovered = _recover_ndjson_line(text, required_keys)
            else:
                if _matches_keys(obj, required_keys):
                    f.seek(size)
                    f.write(b"\n")
                    f.flush()
                    return f"added missing newline after {tail_len}-byte trailing record in {p.name}"
        f.seek(tail_start)
        if recovered:
            rebuilt = "".join(json.dumps(o, separators=(",", ":")) + "\n" for o in recovered).encode("utf-8")
            f.write(rebuilt)
            f.truncate()
            f.flush()
            return f"repaired {tail_len}-byte trailing line into {len(recovered)} record(s) in {p.name}"
        f.truncate(tail_start)
        f.flush()
        return f"truncated {tail_len} torn trailing byte(s) in {p.name}"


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
        repaired = repair_ndjson_tail(path, required_keys=("t_req_ms",))
        if repaired:
            self.log(f"{name} {repaired}")
        failures = 0
        dirty_pos: int | None = None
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
                    if dirty_pos is not None:
                        f.seek(dirty_pos)
                        f.truncate(dirty_pos)
                        dirty_pos = None
                    pos = f.tell()
                    try:
                        f.write(json.dumps(rec, separators=(",", ":")) + "\n")
                        f.flush()
                    except Exception:
                        dirty_pos = pos
                        try:
                            f.seek(pos)
                            f.truncate(pos)
                            dirty_pos = None
                        except Exception:
                            pass
                        raise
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

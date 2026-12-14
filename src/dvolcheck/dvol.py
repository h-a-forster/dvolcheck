"""Fetch Deribit's published DVOL history to data/raw/, resumably, and keep data/MANIFEST.json.

Layout: data/raw/<CUR>/r<res>/<period>.csv.gz with columns timestamp_ms,open,high,low,close.
A period is one UTC day (res 1 and 60) or one UTC month (res 3600). Only periods that end at or
before `until` (default: start of today, UTC) and at least PUBLISH_LAG before now are fetched, so
every finished file is as complete as Deribit's history allows and is never refetched. While a period
is in progress its pages are appended to <period>.part.csv and the finished window starts to
<period>.part.done; a rerun skips those windows.
"""

from __future__ import annotations

import csv
import datetime as dt
import gzip
import hashlib
import io
import json
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from .deribit_rest import Client

METHOD = "public/get_volatility_index_data"
MAX_ROWS = 1000
HEADER = ["timestamp_ms", "open", "high", "low", "close"]
UTC = dt.UTC
# Live, the newest 1 s row lags the clock by about 9 s; refetches 1 h after a day returned identical files.
PUBLISH_LAG = dt.timedelta(hours=1)
EDGE_SLACK_MS = 60_000  # missing edge rows tolerated before a period counts as truncated (normal gaps)


def _ms(t: dt.datetime) -> int:
    return int(t.timestamp() * 1000)


def _iso(ms: int) -> str:
    return dt.datetime.fromtimestamp(ms / 1000, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def periods(resolution: int, since: dt.datetime, until: dt.datetime):
    """Yield (name, start_ms, end_ms) for whole periods in [since, until); end exclusive."""
    if resolution == 3600:
        t = since.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        while True:
            nxt = (t.replace(day=28) + dt.timedelta(days=4)).replace(day=1)
            if nxt > until:
                return
            yield t.strftime("%Y-%m"), _ms(t), _ms(nxt)
            t = nxt
    else:
        t = since.replace(hour=0, minute=0, second=0, microsecond=0)
        while t + dt.timedelta(days=1) <= until:
            yield t.strftime("%Y-%m-%d"), _ms(t), _ms(t + dt.timedelta(days=1))
            t += dt.timedelta(days=1)


def period_bounds(resolution: int, name: str) -> tuple[int, int]:
    """(start_ms, end_ms) of the period called `name` ('YYYY-MM' at 3600 s, 'YYYY-MM-DD' otherwise)."""
    if resolution == 3600:
        t = dt.datetime.strptime(name, "%Y-%m").replace(tzinfo=UTC)
        return _ms(t), _ms((t.replace(day=28) + dt.timedelta(days=4)).replace(day=1))
    t = dt.datetime.strptime(name, "%Y-%m-%d").replace(tzinfo=UTC)
    return _ms(t), _ms(t + dt.timedelta(days=1))


def is_truncated(resolution: int, start_ms: int, end_ms: int, first_ts: int | None, last_ts: int | None) -> bool:
    """True if rows are missing at an edge of [start, end): none at all, the first row more than
    EDGE_SLACK after the start (history had expired, or the series begins mid-period) or the last row
    more than EDGE_SLACK before the last slot (fetched before it was published). Gaps inside the period
    are not truncation; they only show as `rows` below `expected_rows`."""
    if first_ts is None or last_ts is None:
        return True
    slack = max(EDGE_SLACK_MS, resolution * 1000)
    return first_ts - start_ms > slack or (end_ms - resolution * 1000) - last_ts > slack


def windows(start_ms: int, end_ms: int, resolution: int):
    """Split [start, end) into request windows of at most MAX_ROWS points: (start, inclusive end)."""
    step = MAX_ROWS * resolution * 1000
    w = start_ms
    while w < end_ms:
        yield w, min(w + step, end_ms) - 1
        w += step


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def read_rows(path: Path):
    with gzip.open(path, "rt", newline="") as f:
        r = csv.reader(f)
        if next(r) != HEADER:
            raise ValueError(f"{path}: bad header")
        yield from r


class Manifest:
    """data/MANIFEST.json: one entry per period key '<CUR>/r<res>/<period>', file null when empty.

    `rows` below `expected_rows` (period length / resolution) marks a short period: missing seconds,
    a publication outage, or rows missing at an edge. `truncated` (see `is_truncated`) marks the last case:
    history that had already expired when it was fetched, a series that starts mid-period, or a period
    fetched before it was fully published. Entries written before these fields existed get them on load.
    """

    def __init__(self, data_dir: Path):
        self.path = data_dir / "MANIFEST.json"
        self.lock = threading.RLock()
        self.entries: dict = {}
        if self.path.exists():
            self.entries = json.loads(self.path.read_text())["entries"]
        for key, e in self.entries.items():
            if "truncated" not in e:
                res = e["resolution"]
                start, end = period_bounds(res, e["period"])
                head = {k: e[k] for k in ("currency", "resolution", "period", "rows")}
                self.entries[key] = {
                    **head,
                    "expected_rows": (end - start) // (res * 1000),
                    "truncated": is_truncated(res, start, end, e.get("first_ts"), e.get("last_ts")),
                    **e,
                }

    def put(self, key: str, entry: dict) -> None:
        with self.lock:
            self.entries[key] = entry
            self.save()

    def save(self) -> None:
        with self.lock:
            doc = {
                "source": f"Deribit {METHOD}",
                "columns": HEADER,
                "entries": dict(sorted(self.entries.items())),
            }
            tmp = self.path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(doc, indent=1) + "\n")
            os.replace(tmp, self.path)


def _trim_to_last_newline(path: Path) -> None:
    """Drop a partial trailing line so appended rows never merge with it."""
    if not path.exists():
        return
    data = path.read_bytes()
    if data and not data.endswith(b"\n"):
        with open(path, "r+b") as f:
            f.truncate(data.rfind(b"\n") + 1)


class Fetcher:
    def __init__(self, client: Client, data_dir: Path, log_path: Path, *, clock=lambda: dt.datetime.now(UTC)):
        self.client = client
        self.clock = clock
        self.data_dir = Path(data_dir)
        self.raw = self.data_dir / "raw"
        self.manifest = Manifest(self.data_dir)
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
        p = self.raw / e["file"]
        if not p.exists() or sha256_file(p) != e["sha256"]:
            # 1 s history expires, so a refetch could silently replace a full file with a shorter one
            raise RuntimeError(f"{p} is missing or differs from the manifest; restore it or delete its entry")
        return True

    def fetch_period(self, currency: str, resolution: int, name: str, start_ms: int, end_ms: int) -> None:
        key = f"{currency}/r{resolution}/{name}"
        if self._done(key):
            return
        d = self.raw / currency / f"r{resolution}"
        d.mkdir(parents=True, exist_ok=True)
        part, done_path = d / f"{name}.part.csv", d / f"{name}.part.done"
        for path in (part, done_path):  # a kill mid-write can leave a torn last line
            _trim_to_last_newline(path)
        done = set()
        if done_path.exists():
            done = {int(x) for x in done_path.read_text().split()}
        calls = 0
        with open(part, "a", encoding="utf-8", newline="") as pf, open(done_path, "a", encoding="utf-8") as df:
            for w0, w1 in windows(start_ms, end_ms, resolution):
                if w0 in done:
                    continue
                end = w1
                while True:  # a window holds <= MAX_ROWS points; follow continuation only on a full page
                    res = self.client.get(
                        METHOD,
                        {"currency": currency, "start_timestamp": w0, "end_timestamp": end, "resolution": resolution},
                    )
                    calls += 1
                    rows = res["data"]
                    pf.write("".join(",".join(map(str, r)) + "\n" for r in rows if w0 <= r[0] <= w1))
                    cont = res.get("continuation")
                    if len(rows) < MAX_ROWS or cont is None or cont <= w0 or cont >= end:
                        break
                    end = cont
                pf.flush()
                os.fsync(pf.fileno())
                df.write(f"{w0}\n")
                df.flush()
                os.fsync(df.fileno())
        self._finalize(key, d, name, part, done_path, currency, resolution, start_ms, end_ms, calls)

    def _finalize(self, key, d, name, part, done_path, currency, resolution, start_ms, end_ms, calls) -> None:
        rows: dict[int, str] = {}
        with open(part, encoding="utf-8") as f:
            for line in f:
                ts = int(line.split(",", 1)[0])
                rows[ts] = line  # a page re-fetched after a crash overwrites its duplicate
        entry = {
            "currency": currency,
            "resolution": resolution,
            "period": name,
            "rows": len(rows),
            "expected_rows": (end_ms - start_ms) // (resolution * 1000),
            "truncated": is_truncated(resolution, start_ms, end_ms, min(rows, default=None), max(rows, default=None)),
            "fetched_at": dt.datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        if rows:
            out = d / f"{name}.csv.gz"
            tmp = d / f"{name}.csv.gz.tmp"
            with open(tmp, "wb") as raw, gzip.GzipFile(fileobj=raw, mode="wb", mtime=0) as gz:
                w = io.TextIOWrapper(gz, encoding="utf-8", newline="")
                w.write(",".join(HEADER) + "\n")
                for ts in sorted(rows):
                    w.write(rows[ts])
                w.flush()
                w.detach()
            os.replace(tmp, out)
            first, last = min(rows), max(rows)
            entry.update(
                file=out.relative_to(self.raw).as_posix(),
                bytes=out.stat().st_size,
                sha256=sha256_file(out),
                first_ts=first,
                last_ts=last,
                first_utc=_iso(first),
                last_utc=_iso(last),
            )
        else:
            entry.update(file=None)
        self.manifest.put(key, entry)
        part.unlink()
        done_path.unlink()
        flag = " TRUNCATED" if entry["truncated"] else ""
        self.log(
            f"{key} rows={len(rows)}{flag} calls={calls} total_calls={self.client.calls} retries={self.client.retries}"
        )

    def run(self, currencies, plan) -> None:
        """plan: list of (resolution, since, until). One thread per currency; the rate limit is shared.
        Refuses an `until` later than now - PUBLISH_LAG: such a period would be frozen before Deribit has
        published all of it."""
        latest = self.clock() - PUBLISH_LAG
        late = [until for _, _, until in plan if until > latest]
        if late:
            raise ValueError(f"until {max(late).isoformat()} is later than now - {PUBLISH_LAG} ({latest.isoformat()})")

        def one(cur):
            for res, since, until in plan:
                for name, s, e in periods(res, since, until):
                    self.fetch_period(cur, res, name, s, e)
            self.log(f"{cur} finished")

        t0 = time.monotonic()
        with ThreadPoolExecutor(len(currencies)) as ex:
            for f in [ex.submit(one, c) for c in currencies]:
                f.result()
        self.log(
            f"all finished in {time.monotonic() - t0:.0f}s, calls={self.client.calls} retries={self.client.retries}"
        )


def verify(data_dir: Path) -> list[str]:
    """Return a list of problems: missing/changed files, wrong row counts, unlisted files."""
    data_dir = Path(data_dir)
    m = Manifest(data_dir)
    raw = data_dir / "raw"
    problems, listed = [], set()
    for key, e in m.entries.items():
        if e["file"] is None:
            continue
        p = raw / e["file"]
        listed.add(p.resolve())
        if not p.exists():
            problems.append(f"{key}: missing {p}")
            continue
        if sha256_file(p) != e["sha256"]:
            problems.append(f"{key}: sha256 mismatch")
            continue
        ts = [int(r[0]) for r in read_rows(p)]
        if len(ts) != e["rows"] or ts[0] != e["first_ts"] or ts[-1] != e["last_ts"]:
            problems.append(f"{key}: rows/timestamps differ from manifest")
    if raw.exists():
        for p in raw.rglob("*.csv.gz"):
            if p.resolve() not in listed:
                problems.append(f"unlisted file {p}")
    return problems

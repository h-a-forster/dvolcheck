"""fetch-dvol against a local stub of get_volatility_index_data (no network)."""

from __future__ import annotations

import datetime as dt
import gzip
import json
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from dvolcheck.__main__ import main
from dvolcheck.deribit_rest import Client, DeribitError
from dvolcheck.dvol import Fetcher, Manifest, read_rows, verify

UTC = dt.UTC
DAY0 = dt.datetime(2026, 10, 1, tzinfo=UTC)
DAY0_MS = int(DAY0.timestamp() * 1000)
FIRST_MS = DAY0_MS + 3600_000  # the stub has no data before 01:00 on day 0


def value(ts: int) -> float:
    return round(40 + (ts // 1000 % 997) / 100, 2)


def stub_rows(start: int, end: int, res: int):
    step = res * 1000
    t = max(start, FIRST_MS)
    t += -(t - DAY0_MS) % step
    out = []
    while t <= end:
        if (t // step) % 7 != 3:  # gaps, as in the real series
            v = value(t)
            out.append([t, v, v, v, v])
        t += step
    return out[-1000:], (out[0][0] - 1 if len(out) > 1000 else None)


class Stub:
    """Serves the endpoint; `script` is a list of status codes to return before normal answers."""

    def __init__(self):
        self.calls = []
        self.script: list[int] = []
        self.fail_after: int | None = None
        stub = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(self.path).query))
                stub.calls.append(q)
                if stub.script:
                    code = stub.script.pop(0)
                    self.send_response(code)
                    self.send_header("Retry-After", "0")
                    self.end_headers()
                    return
                if stub.fail_after is not None and len(stub.calls) > stub.fail_after:
                    self.send_response(500)
                    self.end_headers()
                    return
                data, cont = stub_rows(int(q["start_timestamp"]), int(q["end_timestamp"]), int(q["resolution"]))
                body = json.dumps({"jsonrpc": "2.0", "result": {"data": data, "continuation": cont}}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.server.server_port}/api/v2"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()


@pytest.fixture
def stub():
    s = Stub()
    yield s
    s.server.shutdown()


def client(stub, **kw):
    return Client(stub.url, rate=1000, backoff_base=0, sleep=lambda s: None, **kw)


PLAN = [(1, DAY0, DAY0 + dt.timedelta(days=2)), (3600, DAY0, DAY0 + dt.timedelta(days=31))]


def test_fetch_paginates_and_writes_manifest(stub, tmp_path):
    Fetcher(client(stub), tmp_path, tmp_path / "log.txt").run(["BTC"], PLAN)
    assert len(stub.calls) == 2 * 87 + 1
    ent = json.loads((tmp_path / "MANIFEST.json").read_text())["entries"]
    d0 = ent["BTC/r1/2026-10-01"]
    rows = list(read_rows(tmp_path / "raw" / d0["file"]))
    full = [t for t in range(FIRST_MS, DAY0_MS + 86400_000, 1000) if (t // 1000) % 7 != 3]
    assert [int(r[0]) for r in rows] == full
    assert float(rows[5][4]) == value(int(rows[5][0]))
    assert d0["rows"] == len(full) and d0["first_ts"] == full[0] and d0["last_ts"] == full[-1]
    assert d0["expected_rows"] == 86400 and ent["BTC/r1/2026-10-02"]["expected_rows"] == 86400
    # day 0 lacks its first hour (as a retention cut looks); day 1 only has inner gaps
    assert d0["truncated"] and not ent["BTC/r1/2026-10-02"]["truncated"]
    assert 0 < ent["BTC/r3600/2026-10"]["rows"] < ent["BTC/r3600/2026-10"]["expected_rows"] == 31 * 24
    assert verify(tmp_path) == []
    # a finished run is not fetched again
    n = len(stub.calls)
    Fetcher(client(stub), tmp_path, tmp_path / "log.txt").run(["BTC"], PLAN)
    assert len(stub.calls) == n


def test_resume_after_crash_skips_finished_pages(stub, tmp_path):
    plan = [(1, DAY0, DAY0 + dt.timedelta(days=1))]
    stub.fail_after = 30
    with pytest.raises(DeribitError):
        Fetcher(client(stub, max_attempts=2), tmp_path, tmp_path / "log.txt").run(["BTC"], plan)
    done = (tmp_path / "raw/BTC/r1/2026-10-01.part.done").read_text().split()
    assert len(done) == 30
    # a kill mid-page: half a row in the part file and half a window start in the done file
    with open(tmp_path / "raw/BTC/r1/2026-10-01.part.csv", "a", encoding="utf-8") as f:
        f.write("17593")
    with open(tmp_path / "raw/BTC/r1/2026-10-01.part.done", "a", encoding="utf-8") as f:
        f.write("1759")
    stub.fail_after = None
    before = len(stub.calls)
    Fetcher(client(stub), tmp_path, tmp_path / "log.txt").run(["BTC"], plan)
    assert len(stub.calls) - before == 87 - 30
    starts = {int(c["start_timestamp"]) for c in stub.calls[before:]}
    assert not starts & {int(x) for x in done}
    full = [t for t in range(FIRST_MS, DAY0_MS + 86400_000, 1000) if (t // 1000) % 7 != 3]
    assert [int(r[0]) for r in read_rows(tmp_path / "raw/BTC/r1/2026-10-01.csv.gz")] == full
    assert not (tmp_path / "raw/BTC/r1/2026-10-01.part.csv").exists()


def test_backoff_on_429_then_success(stub, tmp_path):
    stub.script = [429, 503]
    Fetcher(client(stub), tmp_path, tmp_path / "log.txt").run(["ETH"], [(3600, DAY0, DAY0 + dt.timedelta(days=31))])
    assert len(stub.calls) == 3
    assert verify(tmp_path) == []


def test_client_error_is_loud(stub, tmp_path):
    stub.script = [400]
    with pytest.raises(DeribitError, match="HTTP 400"):
        Fetcher(client(stub), tmp_path, tmp_path / "log.txt").run(["ETH"], [(3600, DAY0, DAY0 + dt.timedelta(days=31))])


def test_verify_fails_on_changed_file(stub, tmp_path, capsys):
    Fetcher(client(stub), tmp_path, tmp_path / "log.txt").run(["BTC"], [(3600, DAY0, DAY0 + dt.timedelta(days=31))])
    assert main(["verify", "--data-dir", str(tmp_path)]) == 0
    p = tmp_path / "raw/BTC/r3600/2026-10.csv.gz"
    text = gzip.decompress(p.read_bytes()).decode()
    lines = text.splitlines()
    lines[3] = lines[3].replace(",", ",1", 1)
    p.write_bytes(gzip.compress(("\n".join(lines) + "\n").encode()))
    assert main(["verify", "--data-dir", str(tmp_path)]) == 1
    assert "sha256 mismatch" in capsys.readouterr().out
    with pytest.raises(RuntimeError, match="differs from the manifest"):  # never overwritten by a refetch
        Fetcher(client(stub), tmp_path, tmp_path / "log.txt").run(["BTC"], [(3600, DAY0, DAY0 + dt.timedelta(days=31))])


def test_refuses_periods_not_yet_published(stub, tmp_path):
    plan = [(1, DAY0, DAY0 + dt.timedelta(days=1))]
    early = Fetcher(client(stub), tmp_path, tmp_path / "log.txt", clock=lambda: DAY0 + dt.timedelta(days=1, minutes=30))
    with pytest.raises(ValueError, match="later than now"):
        early.run(["BTC"], plan)
    assert stub.calls == [] and not (tmp_path / "MANIFEST.json").exists()
    Fetcher(client(stub), tmp_path, tmp_path / "log.txt", clock=lambda: DAY0 + dt.timedelta(days=1, hours=1)).run(
        ["BTC"], plan
    )
    assert verify(tmp_path) == []
    tomorrow = (dt.datetime.now(UTC) + dt.timedelta(days=1)).date().isoformat()
    with pytest.raises(SystemExit):
        main(["fetch-dvol", "--until", tomorrow, "--data-dir", str(tmp_path), "--base-url", stub.url])


def test_manifest_backfills_short_period_fields(tmp_path):
    old = {
        "currency": "BTC",
        "resolution": 1,
        "rows": 78602,
        "fetched_at": "2026-11-21T03:06:25Z",
        "first_ts": 1792548513000,
        "last_ts": 1792627199000,
    }  # 2026-10-21 02:08:33 .. 23:59:59
    entries = {
        "BTC/r1/2026-10-21": {**old, "period": "2026-10-21"},
        "BTC/r1/2026-10-22": {**old, "period": "2026-10-22", "first_ts": 1792627200000, "last_ts": 1792713599000},
        "BTC/r60/2026-03-01": {
            "currency": "BTC",
            "resolution": 60,
            "period": "2026-03-01",
            "rows": 0,
            "fetched_at": "2026-11-21T03:06:25Z",
            "file": None,
        },
        "BTC/r3600/2026-02": {
            **old,
            "resolution": 3600,
            "period": "2026-02",
            "first_ts": 1769904000000,
            "last_ts": 1772319600000,
        },
    }  # 2026-02-01 00:00 .. 02-28 23:00
    (tmp_path / "MANIFEST.json").write_text(json.dumps({"entries": entries}))
    m = Manifest(tmp_path)
    got = {k: (e["expected_rows"], e["truncated"]) for k, e in m.entries.items()}
    assert got == {
        "BTC/r1/2026-10-21": (86400, True),
        "BTC/r1/2026-10-22": (86400, False),
        "BTC/r60/2026-03-01": (1440, True),
        "BTC/r3600/2026-02": (28 * 24, False),
    }

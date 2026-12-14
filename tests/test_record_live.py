"""record-live against a local stub of the two public endpoints it polls (no network)."""

from __future__ import annotations

import datetime as dt
import errno
import json
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from dvolcheck import live
from dvolcheck.__main__ import main

UTC = dt.UTC


def expiry_code(days: int) -> str:
    return (dt.datetime.now(UTC) + dt.timedelta(days=days)).strftime("%d%b%y").upper()


def serve(state):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            u = urllib.parse.urlsplit(self.path)
            q = dict(urllib.parse.parse_qsl(u.query))
            state["calls"] += 1
            if state["down_until"] > time.time():  # outage: drop the connection without answering
                self.close_connection = True
                self.wfile.flush()
                self.connection.shutdown(2)
                return
            if u.path.endswith("get_volatility_index_data"):
                end = int(q["end_timestamp"]) // 1000 * 1000
                result = {"data": [[t, 50.0, 50.0, 50.0, 50.0] for t in range(end - 3000, end + 1, 1000)]}
            else:
                result = [
                    {
                        "instrument_name": f"{q['currency']}-{d}-100000-C",
                        "bid_price": 0.01,
                        "ask_price": 0.02,
                        "mark_price": 0.015,
                        "mark_iv": 50.0,
                        "underlying_price": 1.0,
                        "creation_timestamp": 1,
                    }
                    for d in (expiry_code(10), expiry_code(400))
                ]
                result.append({**result[0], "instrument_name": f"{q['currency']}-PERPETUAL"})  # unparseable: skipped
            body = json.dumps({"jsonrpc": "2.0", "result": result}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def test_record_live_survives_outage_and_appends(tmp_path):
    state = {"calls": 0, "down_until": time.time() + 0.7}  # server is unreachable for the first 0.7 s
    srv = serve(state)
    try:
        start = dt.datetime.now(UTC)
        end = start + dt.timedelta(seconds=3)
        out = tmp_path / "live"
        args = [
            "record-live",
            "--start",
            start.isoformat(),
            "--end",
            end.isoformat(),
            "--interval",
            "0.2",
            "--currencies",
            "BTC",
            "--out",
            str(out),
            "--rate",
            "10",
            "--base-url",
            f"http://127.0.0.1:{srv.server_address[1]}/api/v2",
        ]
        t0 = time.time()
        assert main(args) == 0
        assert time.time() - t0 < 6  # stops at --end
        dvol = [json.loads(x) for x in (out / "dvol-BTC.ndjson").read_text().splitlines()]
        opts = [json.loads(x) for x in (out / "options-BTC.ndjson").read_text().splitlines()]
        assert len(dvol) >= 5 and len(opts) >= 5
        assert all(r["t_req_ms"] < end.timestamp() * 1000 for r in dvol)
        names = {row[0] for r in opts for row in r["rows"]}
        assert names == {f"BTC-{expiry_code(10)}-100000-C"}  # the 400-day expiry is outside --expiry-days 0,70
        log = (out / "record-live.log").read_text()
        assert "error #1" in log and "recovered" in log and "done records=" in log
        assert log.count("skipping unparseable instrument 'BTC-PERPETUAL'") == 1
        # rerun appends instead of overwriting
        n_before = len(dvol)
        start2 = dt.datetime.now(UTC)
        args[2], args[4] = start2.isoformat(), (start2 + dt.timedelta(seconds=1)).isoformat()
        assert main(args) == 0
        assert len((out / "dvol-BTC.ndjson").read_text().splitlines()) > n_before
    finally:
        srv.shutdown()


def record(srv, out, seconds=1.5):
    start = dt.datetime.now(UTC)
    return main(
        [
            "record-live",
            "--start",
            start.isoformat(),
            "--end",
            (start + dt.timedelta(seconds=seconds)).isoformat(),
            "--interval",
            "0.2",
            "--currencies",
            "BTC",
            "--out",
            str(out),
            "--rate",
            "10",
            "--base-url",
            f"http://127.0.0.1:{srv.server_address[1]}/api/v2",
        ]
    )


def test_record_live_write_error_is_logged_and_retried(tmp_path, monkeypatch):
    failures = {"left": 2}

    class DiskFull:
        def __init__(self, f):
            self.f = f

        def write(self, s):
            if self.f.name.endswith("dvol-BTC.ndjson") and failures["left"]:
                failures["left"] -= 1
                raise OSError(errno.ENOSPC, "No space left on device")
            return self.f.write(s)

        def __getattr__(self, k):
            return getattr(self.f, k)

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return self.f.__exit__(*a)

    monkeypatch.setattr(live, "open", lambda *a, **k: DiskFull(open(*a, **k)), raising=False)  # noqa: SIM115
    srv = serve({"calls": 0, "down_until": 0})
    try:
        out = tmp_path / "live"
        assert record(srv, out) == 0
        log = (out / "record-live.log").read_text()
        assert "dvol-BTC error #2" in log and "No space left" in log and "dvol-BTC recovered" in log
        assert (out / "dvol-BTC.ndjson").read_text().splitlines()
    finally:
        srv.shutdown()


def test_record_live_dead_stream_fails_the_process(tmp_path):
    srv = serve({"calls": 0, "down_until": 0})
    try:
        out = tmp_path / "live"
        (out / "dvol-BTC.ndjson").mkdir(parents=True)  # the stream can't open its file
        t0 = time.time()
        assert record(srv, out, seconds=30) == 1
        assert time.time() - t0 < 10  # the other streams stop too
        assert "dvol-BTC died:" in (out / "record-live.log").read_text()
    finally:
        srv.shutdown()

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


def test_repair_ndjson_tail_and_iter_ndjson_cases(tmp_path):
    # Clean file ending in newline is untouched
    clean = tmp_path / "clean.ndjson"
    clean.write_text('{"t_req_ms":1,"data":[]}\n', encoding="utf-8")
    assert live.repair_ndjson_tail(clean) is None

    # Torn trailing line in a >64 KiB file (exercises chunked reverse scan)
    big = tmp_path / "big.ndjson"
    pad = "x" * 70000
    good_line = json.dumps({"t_req_ms": 1, "pad": pad}, separators=(",", ":"))
    big.write_text(good_line + '\n{"t_req_ms":2,"data":[[100', encoding="utf-8")
    msg = live.repair_ndjson_tail(big)
    assert msg is not None and "truncated" in msg
    assert big.read_text(encoding="utf-8") == good_line + "\n"

    # Complete trailing JSON missing newline is preserved with newline appended
    no_nl = tmp_path / "nonl.ndjson"
    no_nl.write_text('{"t_req_ms":1,"data":[]}\n{"t_req_ms":2,"data":[]}', encoding="utf-8")
    msg = live.repair_ndjson_tail(no_nl)
    assert msg is not None and "missing newline" in msg
    assert [json.loads(x)["t_req_ms"] for x in no_nl.read_text(encoding="utf-8").splitlines()] == [1, 2]

    # Merged / torn-prefix trailing line without newline is split & recovered
    merged_tail = tmp_path / "merged_tail.ndjson"
    merged_tail.write_text(
        '{"t_req_ms":1,"data":[[100{"t_req_ms":2,"data":[]}{"t_req_ms":3,"data":[]}',
        encoding="utf-8",
    )
    msg = live.repair_ndjson_tail(merged_tail)
    assert msg is not None and "2 record(s)" in msg
    assert [json.loads(x)["t_req_ms"] for x in merged_tail.read_text(encoding="utf-8").splitlines()] == [2, 3]

    # Invalid UTF-8 bytes in torn tail are truncated cleanly
    bad_utf8 = tmp_path / "bad_utf8.ndjson"
    bad_utf8.write_bytes(b'{"t_req_ms":1,"data":[]}\n{"t_req_ms":2,"bad":"\xe2\x82')
    msg = live.repair_ndjson_tail(bad_utf8, required_keys=("t_req_ms",))
    assert msg is not None and "truncated" in msg
    assert bad_utf8.read_bytes() == b'{"t_req_ms":1,"data":[]}\n'

    # Torn tail ending on a nested dict is truncated (not mistaken for a top-level record)
    nested_tail = tmp_path / "nested_tail.ndjson"
    nested_tail.write_text('{"t_req_ms":1,"data":[]}\n{"t_req_ms":2,"meta":{"nested":1}', encoding="utf-8")
    msg = live.repair_ndjson_tail(nested_tail, required_keys=("t_req_ms",))
    assert msg is not None and "truncated" in msg
    assert nested_tail.read_text(encoding="utf-8") == '{"t_req_ms":1,"data":[]}\n'

    # iter_ndjson recovers merged valid lines, torn+valid, valid+torn, and skips pure torn/nested-dict/blank/bad-utf8
    mixed = tmp_path / "mixed.ndjson"
    mixed.write_bytes(
        b"\n"
        b'{"t_req_ms":1,"data":[]}\n'
        b'{"t_req_ms":2,"data":[]}{"t_req_ms":3,"data":[]}\n'
        b'{"t_req_ms":4,"data":[[100{"t_req_ms":5,"data":[]}\n'
        b'{"t_req_ms":6,"data":[]}{"t_req_ms":7,"da\n'
        b'{"t_req_ms":8,"meta":{"nested":1}\n'
        b'{"t_req_ms":9,"bad":"\xe2\x82\n'
        b'{"t_req_ms":10,"data":[[100'
    )
    recs = list(live.iter_ndjson(mixed, required_keys=("t_req_ms", "data")))
    assert [r["t_req_ms"] for r in recs] == [1, 2, 3, 5, 6]


def test_record_live_reopen_repairs_torn_and_unterminated_tails(tmp_path):
    srv = serve({"calls": 0, "down_until": 0})
    try:
        out = tmp_path / "live"
        out.mkdir()
        dvol_path = out / "dvol-BTC.ndjson"
        opts_path = out / "options-BTC.ndjson"
        # Pre-seed dvol with a torn trailing line and options with an unterminated complete line
        dvol_path.write_text('{"t_req_ms":1,"t_recv_ms":2,"data":[]}\n{"t_req_ms":3,"data":[[100', encoding="utf-8")
        opts_path.write_text('{"t_req_ms":1,"t_recv_ms":2,"fields":[],"rows":[]}', encoding="utf-8")
        assert record(srv, out, seconds=1.0) == 0
        # Every line in both files must be valid JSON (no merged lines)
        dvol_lines = [json.loads(x) for x in dvol_path.read_text(encoding="utf-8").splitlines()]
        opts_lines = [json.loads(x) for x in opts_path.read_text(encoding="utf-8").splitlines()]
        assert dvol_lines[0]["t_req_ms"] == 1 and len(dvol_lines) >= 2
        assert opts_lines[0]["t_req_ms"] == 1 and len(opts_lines) >= 2
        log = (out / "record-live.log").read_text(encoding="utf-8")
        assert "dvol-BTC truncated" in log
        assert "options-BTC added missing newline" in log
    finally:
        srv.shutdown()


def test_record_live_partial_write_rolled_back_on_error(tmp_path, monkeypatch):
    failures = {"left": 1}

    class PartialDiskFull:
        def __init__(self, f):
            self.f = f

        def write(self, s):
            if self.f.name.endswith("dvol-BTC.ndjson") and failures["left"]:
                failures["left"] -= 1
                self.f.write(s[:15])  # leave a torn prefix before raising ENOSPC
                self.f.flush()
                raise OSError(errno.ENOSPC, "No space left on device")
            return self.f.write(s)

        def __getattr__(self, k):
            return getattr(self.f, k)

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return self.f.__exit__(*a)

    monkeypatch.setattr(live, "open", lambda *a, **k: PartialDiskFull(open(*a, **k)), raising=False)  # noqa: SIM115
    srv = serve({"calls": 0, "down_until": 0})
    try:
        out = tmp_path / "live"
        assert record(srv, out, seconds=1.5) == 0
        lines = (out / "dvol-BTC.ndjson").read_text(encoding="utf-8").splitlines()
        assert lines
        parsed = [json.loads(x) for x in lines]
        assert all("t_req_ms" in r and "data" in r for r in parsed)
    finally:
        srv.shutdown()

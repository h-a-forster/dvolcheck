"""l2.py: stdlib RFC 6455 WebSocket client, hardened NDJSON recorder, and L1-vs-L2 A2 audit (no network)."""

from __future__ import annotations

import base64
import contextlib
import datetime as dt
import errno
import hashlib
import json
import socket
import struct
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from dvolcheck import black, l2, live
from dvolcheck.__main__ import main

UTC = dt.UTC
CONFIG = Path(__file__).resolve().parents[1] / "configs" / "recipe_v2023.toml"
_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


def _ws_server_send(conn: socket.socket, opcode: int, payload: bytes, *, fin: bool = True) -> None:
    head = bytearray([(0x80 if fin else 0x00) | (opcode & 0x0F)])
    n = len(payload)
    if n < 126:
        head.append(n)
    elif n < 65536:
        head.append(126)
        head.extend(struct.pack("!H", n))
    else:
        head.append(127)
        head.extend(struct.pack("!Q", n))
    conn.sendall(bytes(head) + payload)


def _ws_server_recv(conn: socket.socket) -> tuple[int, bytes] | None:
    def _exact(k: int) -> bytes | None:
        buf = bytearray()
        while len(buf) < k:
            chunk = conn.recv(k - len(buf))
            if not chunk:
                return None
            buf.extend(chunk)
        return bytes(buf)

    hdr = _exact(2)
    if hdr is None:
        return None
    opcode = hdr[0] & 0x0F
    masked = bool(hdr[1] & 0x80)
    length = hdr[1] & 0x7F
    if length == 126:
        b = _exact(2)
        if b is None:
            return None
        length = struct.unpack("!H", b)[0]
    elif length == 127:
        b = _exact(8)
        if b is None:
            return None
        length = struct.unpack("!Q", b)[0]
    mask = _exact(4) if masked else b""
    if masked and mask is None:
        return None
    payload = _exact(length) if length else b""
    if payload is None:
        return None
    if masked:
        payload = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
    return opcode, payload


class _StubWSServer:
    """Minimal loopback RFC 6455 WebSocket server for deterministic unit testing."""

    def __init__(self, handler):
        self._handler = handler
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self.port = self._sock.getsockname()[1]
        self._sock.listen(5)
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._accept_loop, daemon=True)
        self._thread.start()

    def _accept_loop(self) -> None:
        self._sock.settimeout(0.2)
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            threading.Thread(target=self._serve_conn, args=(conn,), daemon=True).start()

    def _serve_conn(self, conn: socket.socket) -> None:
        try:
            conn.settimeout(5.0)
            req = bytearray()
            while b"\r\n\r\n" not in req:
                chunk = conn.recv(4096)
                if not chunk:
                    return
                req.extend(chunk)
            headers: dict[str, str] = {}
            for line in bytes(req).decode("iso-8859-1").split("\r\n")[1:]:
                if ":" in line:
                    k, v = line.split(":", 1)
                    headers[k.strip().lower()] = v.strip()
            key = headers["sec-websocket-key"]
            accept = base64.b64encode(hashlib.sha1((key + _WS_GUID).encode("ascii")).digest()).decode("ascii")
            resp = (
                "HTTP/1.1 101 Switching Protocols\r\n"
                "Upgrade: websocket\r\n"
                "Connection: Upgrade\r\n"
                f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
            ).encode("ascii")
            conn.sendall(resp)
            self._handler(conn)
        except OSError:
            pass
        finally:
            conn.close()

    def close(self) -> None:
        self._stop.set()
        self._sock.close()


def test_websocket_client_handshake_ping_pong_and_fragmentation():
    pongs: list[bytes] = []

    def handler(conn: socket.socket) -> None:
        op, data = _ws_server_recv(conn)
        assert op == 0x1 and json.loads(data.decode("utf-8")) == {"hello": "world"}
        # Send Ping first, then a fragmented UTF-8 text reply
        _ws_server_send(conn, 0x9, b"ping-payload")
        op_p, pong_data = _ws_server_recv(conn)
        assert op_p == 0xA
        pongs.append(pong_data)
        _ws_server_send(conn, 0x1, b'{"part":', fin=False)
        _ws_server_send(conn, 0x0, b'"reassembled"}', fin=True)
        _ws_server_send(conn, 0x8, struct.pack("!H", 1000))

    srv = _StubWSServer(handler)
    try:
        ws = l2.WebSocketClient(f"ws://127.0.0.1:{srv.port}/ws/api/v2", timeout=3.0)
        ws.connect()
        ws.send_json({"hello": "world"})
        msg = ws.recv_text(timeout=3.0)
        assert msg == '{"part":"reassembled"}'
        assert pongs == [b"ping-payload"]
        ws.close()
    finally:
        srv.close()


def test_orderbook_state_snapshot_and_incremental():
    st_snap = l2.OrderBookState(max_levels=3)
    b, a, ch = st_snap.apply({"bids": [[0.01, 5.0], [0.0095, 10.0]], "asks": [[0.011, 4.0]], "change_id": 1})
    assert ch is True
    assert b == [[0.01, 5.0], [0.0095, 10.0]]
    assert a == [[0.011, 4.0]]
    # Identical update reports changed=False
    _, _, ch2 = st_snap.apply({"bids": [[0.01, 5.0], [0.0095, 10.0]], "asks": [[0.011, 4.0]], "change_id": 2})
    assert ch2 is False

    # Incremental snapshot + change + delete
    st_inc = l2.OrderBookState(max_levels=5)
    b, a, ch = st_inc.apply(
        {"type": "snapshot", "bids": [["new", 0.02, 1.0], ["new", 0.0195, 3.0]], "asks": [["new", 0.021, 2.0]]}
    )
    assert ch is True and b[0] == [0.02, 1.0]
    b, a, ch = st_inc.apply(
        {"type": "change", "bids": [["delete", 0.02, 0.0], ["change", 0.0195, 4.5]], "asks": [["new", 0.0205, 1.5]]}
    )
    assert ch is True
    assert b == [[0.0195, 4.5]]
    assert a == [[0.0205, 1.5], [0.021, 2.0]]


def test_hardened_ndjson_writer_repairs_tail_and_rolls_back_partial_write(tmp_path, monkeypatch):
    path = tmp_path / "l2-book-BTC.ndjson"
    path.write_text('{"t_recv_ms":1,"i":"X","b":[],"a":[]}\n{"t_recv_ms":2,"i":"TORN', encoding="utf-8")

    w = l2.HardenedNdjsonWriter(path, required_keys=("t_recv_ms", "i", "b", "a"))
    rep = w.open()
    assert rep is not None and "truncated" in rep

    # Inject a partial write failure followed by a clean write
    orig_f = w._f
    failed_once = {"done": False}

    class PartialFail:
        def write(self, s):
            if not failed_once["done"]:
                failed_once["done"] = True
                orig_f.write(s[:12])
                orig_f.flush()
                raise OSError(errno.ENOSPC, "No space left on device")
            return orig_f.write(s)

        def __getattr__(self, k):
            return getattr(orig_f, k)

    w._f = PartialFail()
    try:
        with contextlib.suppress(OSError):
            w.write({"t_recv_ms": 3, "i": "BTC-TEST", "b": [[0.01, 1.0]], "a": [[0.011, 1.0]]})
        w.write({"t_recv_ms": 4, "i": "BTC-TEST", "b": [[0.01, 2.0]], "a": [[0.011, 2.0]]})
    finally:
        w.close()

    recs = list(live.iter_ndjson(path, required_keys=("t_recv_ms", "i", "b", "a")))
    assert [r["t_recv_ms"] for r in recs] == [1, 4]

    # Transparent .ndjson.gz reading preserves identical records
    import gzip

    gz_path = tmp_path / "l2-book-BTC.ndjson.gz"
    with gzip.open(gz_path, "wb") as gz:
        gz.write(path.read_bytes())
    gz_recs = list(live.iter_ndjson(gz_path, required_keys=("t_recv_ms", "i", "b", "a")))
    assert gz_recs == recs


def test_record_l2_and_audit_l2_end_to_end_stub(tmp_path, capsys):
    now_s = int(dt.datetime.now(UTC).timestamp())
    exp1_dt = dt.datetime.fromtimestamp(now_s, UTC).replace(hour=8, minute=0, second=0, microsecond=0) + dt.timedelta(
        days=14
    )
    exp2_dt = exp1_dt + dt.timedelta(days=28)
    exps = [
        (int(exp1_dt.timestamp()), exp1_dt.strftime("%d%b%y").upper()),
        (int(exp2_dt.timestamp()), exp2_dt.strftime("%d%b%y").upper()),
    ]
    fwd = 50000.0
    sigma = 0.54
    strikes = list(range(36000, 68001, 4000))

    summaries: list[dict] = []
    l2_seed: dict[str, tuple[list[list[float]], list[list[float]]]] = {}
    for exp_s, code in exps:
        t_yr = (exp_s - now_s) / (365.0 * 86400.0)
        for k in strikes:
            for kind in ("C", "P"):
                name = f"BTC-{code}-{k}-{kind}"
                p = black.price(fwd, float(k), sigma, t_yr, kind)
                tick = 0.0001 if p < 0.005 else 0.0005
                b1 = round(max(tick, round(p / tick) * tick - tick), 4)
                a1 = round(b1 + 2 * tick, 4)
                summaries.append(
                    {
                        "instrument_name": name,
                        "bid_price": b1,
                        "ask_price": a1,
                        "mark_price": round(p, 6),
                        "mark_iv": round(sigma * 100.0, 2),
                        "underlying_price": fwd,
                        "underlying_index": f"BTC-{code}",
                        "interest_rate": 0.0,
                        "creation_timestamp": now_s * 1000,
                    }
                )
                # Make OTM put wings thin on top-of-book (0.4 BTC < 2 BTC) with deeper size 2 ticks back
                if kind == "P" and k <= 40000:
                    bids = [
                        [b1, 0.4],
                        [round(max(0.0001, b1 - tick), 4), 0.6],
                        [round(max(0.0001, b1 - 2 * tick), 4), 5.0],
                    ]
                    asks = [[a1, 0.5], [round(a1 + tick, 4), 5.0]]
                else:
                    bids = [[b1, 10.0], [round(max(0.0001, b1 - tick), 4), 10.0]]
                    asks = [[a1, 10.0], [round(a1 + tick, 4), 10.0]]
                l2_seed[name] = (bids, asks)

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            u = urllib.parse.urlsplit(self.path)
            cur_s = int(dt.datetime.now(UTC).timestamp())
            if u.path.endswith("get_volatility_index_data"):
                result = {"data": [[(cur_s - i) * 1000, 54.0, 54.0, 54.0, 54.0] for i in range(5, -1, -1)]}
            else:
                result = [{**r, "creation_timestamp": cur_s * 1000} for r in summaries]
            body = json.dumps({"jsonrpc": "2.0", "result": result}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    rest_srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=rest_srv.serve_forever, daemon=True).start()

    def ws_handler(conn: socket.socket) -> None:
        while True:
            got = _ws_server_recv(conn)
            if got is None:
                return
            op, data = got
            if op == 0x8:
                return
            if op != 0x1:
                continue
            req = json.loads(data.decode("utf-8"))
            method = req.get("method")
            if method == "public/subscribe":
                channels = req["params"]["channels"]
                _ws_server_send(conn, 0x1, json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": channels}).encode())
                ts_ms = int(dt.datetime.now(UTC).timestamp() * 1000)
                for ch in channels:
                    if ch.startswith("book."):
                        inst = ch.split(".")[1]
                        if inst in l2_seed:
                            b, a = l2_seed[inst]
                            notif = {
                                "jsonrpc": "2.0",
                                "method": "subscription",
                                "params": {
                                    "channel": ch,
                                    "data": {
                                        "instrument_name": inst,
                                        "timestamp": ts_ms,
                                        "change_id": 1,
                                        "bids": b,
                                        "asks": a,
                                    },
                                },
                            }
                            _ws_server_send(conn, 0x1, json.dumps(notif).encode())
                    elif ch.startswith("trades.option.BTC"):
                        inst = next(iter(l2_seed))
                        notif = {
                            "jsonrpc": "2.0",
                            "method": "subscription",
                            "params": {
                                "channel": ch,
                                "data": [
                                    {
                                        "instrument_name": inst,
                                        "timestamp": ts_ms,
                                        "price": 0.01,
                                        "amount": 1.5,
                                        "direction": "buy",
                                        "iv": 54.0,
                                    }
                                ],
                            },
                        }
                        _ws_server_send(conn, 0x1, json.dumps(notif).encode())
                    elif ch.startswith("deribit_volatility_index."):
                        notif = {
                            "jsonrpc": "2.0",
                            "method": "subscription",
                            "params": {
                                "channel": ch,
                                "data": {"index_name": "btc_usd", "timestamp": ts_ms, "volatility": 54.0},
                            },
                        }
                        _ws_server_send(conn, 0x1, json.dumps(notif).encode())
            else:
                _ws_server_send(conn, 0x1, json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": "ok"}).encode())

    ws_srv = _StubWSServer(ws_handler)
    try:
        cap_dir = tmp_path / "l2_cap"
        rc = main(
            [
                "record-l2",
                "--duration",
                "2.5",
                "--currencies",
                "BTC",
                "--out",
                str(cap_dir),
                "--rest-interval",
                "0.4",
                "--rest-rate",
                "10",
                "--ws-url",
                f"ws://127.0.0.1:{ws_srv.port}/ws/api/v2",
                "--base-url",
                f"http://127.0.0.1:{rest_srv.server_address[1]}/api/v2",
            ]
        )
        assert rc == 0
        meta = json.loads((cap_dir / "l2-meta.json").read_text(encoding="utf-8"))
        assert meta["ws_counts"]["book-BTC"] > 0
        assert meta["ws_counts"]["trades-BTC"] == 1
        assert meta["ws_counts"]["ws-dvol-BTC"] == 1

        out_json = tmp_path / "l2_audit.json"
        rc2 = main(
            [
                "audit-l2",
                "--capture-dir",
                str(cap_dir),
                "--currencies",
                "BTC",
                "--config",
                str(CONFIG),
                "--warmup",
                "0",
                "--out-json",
                str(out_json),
            ]
        )
        assert rc2 == 0
        stdout = capsys.readouterr().out
        assert "[l2 BTC" in stdout
        doc = json.loads(out_json.read_text(encoding="utf-8"))
        btc = doc["currencies"]["BTC"]
        assert btc["l2_kept_strike_coverage_pct"] == 100.0
        # Thin put wing (< 2 BTC at L1) must register non-zero thin_either_pct and L2-vs-L1 basis
        assert btc["delta_buckets"]["P_wing_05_15"]["thin_either_pct"] > 0.0
        assert btc["basis_raw_volpt"]["l2_steps_minus_l1"]["max_abs"] > 0.0
        # Exact Fraction vs float parity on real L2 books <= 1e-10
        assert btc["exact_vs_float_checks"]
        for chk in btc["exact_vs_float_checks"]:
            assert chk["l2_fixed_abs_diff"] < 1e-10
            assert chk["l2_steps_abs_diff"] < 1e-10
    finally:
        ws_srv.close()
        rest_srv.shutdown()

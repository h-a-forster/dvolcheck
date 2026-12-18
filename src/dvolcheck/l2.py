"""Stdlib-only Deribit public WebSocket L2 orderbook + trade tape recorder and L1-vs-L2 wing audit.

Zero third-party dependencies: implements a minimal RFC 6455 WebSocket client over `socket` + `ssl`
supporting both `wss://` (live Deribit) and `ws://` (local loopback stubs in tests).

Every NDJSON output stream reuses `live.repair_ndjson_tail` on open, rolls back partial writes on I/O
errors, and is read back via `live.iter_ndjson` so torn or merged lines never corrupt an audit.
"""

from __future__ import annotations

import base64
import contextlib
import datetime as dt
import hashlib
import json
import math
import os
import socket
import ssl
import statistics as st
import struct
import threading
import time
import urllib.parse
from collections import Counter, deque
from collections.abc import Mapping, Sequence
from fractions import Fraction
from pathlib import Path
from typing import Any

from . import black, book, live, recipe, replay
from .deribit_rest import BASE_URL, USER_AGENT, Client

UTC = dt.UTC
WS_URL = "wss://www.deribit.com/ws/api/v2"
_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"

# Deribit DVOL documented DepthVolume defaults per currency (BTC: 2 BTC, ETH: 25 ETH)
DEFAULT_DEPTH_VOLUME: dict[str, Fraction] = {
    "BTC": Fraction(2),
    "ETH": Fraction(25),
}


class WebSocketError(RuntimeError):
    """Protocol or transport error on the WebSocket connection."""


class WebSocketClosed(WebSocketError):
    """Remote peer closed the WebSocket connection."""

    def __init__(self, message: str, *, code: int | None = None):
        super().__init__(message)
        self.code = code


class SequenceGapError(WebSocketError):
    """Incremental L2 orderbook message arrived before snapshot or skipped a change_id."""


class WebSocketClient:
    """Minimal RFC 6455 WebSocket client (stdlib only, supports wss:// and ws://)."""

    def __init__(
        self,
        url: str,
        *,
        timeout: float = 15.0,
        user_agent: str = USER_AGENT,
        max_frame_bytes: int = 16 * 1024 * 1024,
    ):
        self.url = url
        self.timeout = timeout
        self.user_agent = user_agent
        self.max_frame_bytes = max_frame_bytes
        self._sock: socket.socket | None = None
        self._buf = bytearray()
        self._fragments: list[bytes] = []
        self._msg_opcode: int | None = None
        self._closed = False
        self._send_lock = threading.Lock()

    def connect(self) -> None:
        u = urllib.parse.urlsplit(self.url)
        if u.scheme not in ("ws", "wss"):
            raise WebSocketError(f"unsupported WebSocket scheme {u.scheme!r}")
        host = u.hostname
        if not host:
            raise WebSocketError(f"missing host in {self.url!r}")
        port = u.port or (443 if u.scheme == "wss" else 80)
        path = u.path or "/"
        if u.query:
            path = f"{path}?{u.query}"

        raw = socket.create_connection((host, port), timeout=self.timeout)
        sock: socket.socket = raw
        try:
            if u.scheme == "wss":
                ctx = ssl.create_default_context()
                sock = ctx.wrap_socket(raw, server_hostname=host)
            sock.settimeout(self.timeout)
            key = base64.b64encode(os.urandom(16)).decode("ascii")
            host_hdr = host if (u.port is None) else f"{host}:{port}"
            req = (
                f"GET {path} HTTP/1.1\r\n"
                f"Host: {host_hdr}\r\n"
                f"Upgrade: websocket\r\n"
                f"Connection: Upgrade\r\n"
                f"Sec-WebSocket-Key: {key}\r\n"
                f"Sec-WebSocket-Version: 13\r\n"
                f"User-Agent: {self.user_agent}\r\n"
                f"\r\n"
            ).encode("ascii")
            sock.sendall(req)

            buf = bytearray()
            while b"\r\n\r\n" not in buf:
                chunk = sock.recv(4096)
                if not chunk:
                    raise WebSocketError("EOF during WebSocket handshake")
                buf.extend(chunk)
                if len(buf) > 65536:
                    raise WebSocketError("WebSocket handshake header too large")

            hdr_end = buf.index(b"\r\n\r\n")
            header_text = bytes(buf[:hdr_end]).decode("iso-8859-1")
            leftover = buf[hdr_end + 4 :]
            lines = header_text.split("\r\n")
            status_parts = lines[0].split(" ", 2) if lines else []
            if len(status_parts) < 2 or not status_parts[0].startswith("HTTP/") or status_parts[1] != "101":
                raise WebSocketError(f"WebSocket handshake failed: {lines[0] if lines else 'empty'}")
            headers: dict[str, str] = {}
            for line in lines[1:]:
                if ":" in line:
                    k, v = line.split(":", 1)
                    headers[k.strip().lower()] = v.strip()
            if headers.get("upgrade", "").lower() != "websocket":
                raise WebSocketError(f"invalid Upgrade header: {headers.get('upgrade')!r}")
            conn_tokens = {tok.strip().lower() for tok in headers.get("connection", "").split(",")}
            if "upgrade" not in conn_tokens:
                raise WebSocketError(f"invalid Connection header: {headers.get('connection')!r}")
            expected_accept = base64.b64encode(hashlib.sha1((key + _WS_GUID).encode("ascii")).digest()).decode("ascii")
            if headers.get("sec-websocket-accept") != expected_accept:
                raise WebSocketError("invalid Sec-WebSocket-Accept header")

            self._sock = sock
            self._buf = bytearray(leftover)
            self._fragments = []
            self._msg_opcode = None
            self._closed = False
        except Exception:
            with contextlib.suppress(OSError):
                sock.close()
            if sock is not raw:
                with contextlib.suppress(OSError):
                    raw.close()
            raise

    def _ensure_buffered(self, n: int) -> None:
        """Read into `self._buf` until at least `n` bytes are buffered without consuming on TimeoutError."""
        assert self._sock is not None
        while len(self._buf) < n:
            chunk = self._sock.recv(max(4096, n - len(self._buf)))
            if not chunk:
                raise WebSocketClosed("EOF while reading WebSocket frame")
            self._buf.extend(chunk)

    def _read_frame(self) -> tuple[bool, int, bytes]:
        """Read one RFC 6455 frame atomically from `self._buf` (non-destructive on TimeoutError)."""
        self._ensure_buffered(2)
        b0, b1 = self._buf[0], self._buf[1]
        if b0 & 0x70:
            raise WebSocketError(f"non-zero RSV bits ({b0 & 0x70:#x}) without negotiated extensions")
        fin = bool(b0 & 0x80)
        opcode = b0 & 0x0F
        masked = bool(b1 & 0x80)
        len7 = b1 & 0x7F

        hdr_len = 2
        if len7 == 126:
            hdr_len += 2
        elif len7 == 127:
            hdr_len += 8
        if masked:
            hdr_len += 4
        self._ensure_buffered(hdr_len)

        pos = 2
        if len7 == 126:
            length = struct.unpack("!H", self._buf[pos : pos + 2])[0]
            pos += 2
        elif len7 == 127:
            length = struct.unpack("!Q", self._buf[pos : pos + 8])[0]
            if length >= (1 << 63):
                raise WebSocketError("invalid 64-bit WebSocket payload length with MSB set")
            pos += 8
        else:
            length = len7

        if opcode >= 0x8:
            if not fin:
                raise WebSocketError(f"fragmented control frame (opcode {opcode:#x}) violates RFC 6455")
            if length > 125:
                raise WebSocketError(f"control frame payload length {length} exceeds 125 bytes")
        if length > self.max_frame_bytes:
            raise WebSocketError(f"frame length {length} exceeds max_frame_bytes {self.max_frame_bytes}")

        frame_end = hdr_len + length
        self._ensure_buffered(frame_end)
        mask_key = bytes(self._buf[pos : pos + 4]) if masked else b""
        payload = bytes(self._buf[hdr_len:frame_end])
        del self._buf[:frame_end]
        if masked:
            payload = bytes(b ^ mask_key[i & 3] for i, b in enumerate(payload))
        return fin, opcode, payload

    def _send_frame(self, opcode: int, payload: bytes) -> None:
        if self._sock is None or self._closed:
            raise WebSocketClosed("WebSocket is closed")
        if opcode >= 0x8 and len(payload) > 125:
            raise WebSocketError(f"control frame payload length {len(payload)} exceeds 125 bytes")
        mask_key = os.urandom(4)
        length = len(payload)
        head = bytearray([0x80 | (opcode & 0x0F)])
        if length < 126:
            head.append(0x80 | length)
        elif length < 65536:
            head.append(0x80 | 126)
            head.extend(struct.pack("!H", length))
        else:
            head.append(0x80 | 127)
            head.extend(struct.pack("!Q", length))
        head.extend(mask_key)
        masked = bytes(b ^ mask_key[i & 3] for i, b in enumerate(payload))
        with self._send_lock:
            self._sock.sendall(bytes(head) + masked)

    def send_text(self, text: str) -> None:
        self._send_frame(0x1, text.encode("utf-8"))

    def send_json(self, obj: Any) -> None:
        self.send_text(json.dumps(obj, separators=(",", ":")))

    def send_pong(self, payload: bytes = b"") -> None:
        self._send_frame(0xA, payload)

    def send_close(self, code: int = 1000) -> None:
        if self._sock is not None and not self._closed:
            reply_code = code if (1000 <= code <= 4999 and code not in (1005, 1006, 1015)) else 1000
            with contextlib.suppress(OSError):
                self._send_frame(0x8, struct.pack("!H", reply_code))
            self._closed = True

    def recv_text(self, *, timeout: float | None = None) -> str | None:
        """Receive one complete UTF-8 text message; returns None on socket timeout."""
        if self._sock is None or self._closed:
            raise WebSocketClosed("WebSocket is closed")
        if timeout is not None:
            self._sock.settimeout(timeout)

        while True:
            try:
                fin, opcode, payload = self._read_frame()
            except TimeoutError:
                return None

            if opcode == 0x9:  # Ping (may be interleaved mid-fragment)
                self.send_pong(payload)
                continue
            if opcode == 0xA:  # Pong (may be interleaved mid-fragment)
                continue
            if opcode == 0x8:  # Close
                if len(payload) == 1:
                    self.send_close(1002)
                    raise WebSocketError("invalid 1-byte Close frame payload")
                code = struct.unpack("!H", payload[:2])[0] if len(payload) >= 2 else 1000
                self.send_close(code)
                raise WebSocketClosed(f"remote sent Close frame (code={code})", code=code)

            if opcode == 0x1:
                if self._msg_opcode is not None:
                    raise WebSocketError("unexpected new data frame while fragmented message is in progress")
                self._msg_opcode = opcode
                self._fragments = [payload]
            elif opcode == 0x2:
                raise WebSocketError("unexpected binary frame (0x2) on text WebSocket stream")
            elif opcode == 0x0:
                if self._msg_opcode is None:
                    raise WebSocketError("unexpected continuation frame")
                if sum(len(f) for f in self._fragments) + len(payload) > self.max_frame_bytes:
                    self._fragments = []
                    self._msg_opcode = None
                    raise WebSocketError(f"reassembled message exceeds max_frame_bytes {self.max_frame_bytes}")
                self._fragments.append(payload)
            else:
                raise WebSocketError(f"unsupported opcode {opcode:#x}")

            if fin:
                data = b"".join(self._fragments)
                self._fragments = []
                self._msg_opcode = None
                try:
                    return data.decode("utf-8")
                except UnicodeDecodeError as e:
                    raise WebSocketError(f"invalid UTF-8 in WebSocket text frame: {e}") from None

    def close(self) -> None:
        self._closed = True
        self._fragments = []
        self._msg_opcode = None
        if self._sock is not None:
            with contextlib.suppress(OSError):
                self._sock.close()
            self._sock = None


# --- hardened NDJSON writer & orderbook state ------------------------------------------------------


class HardenedNdjsonWriter:
    """Append-only NDJSON writer reusing `live.repair_ndjson_tail` and partial-write rollback."""

    def __init__(self, path: Path, *, required_keys: tuple[str, ...] = (), flush_every: int = 1):
        self.path = Path(path)
        self.required_keys = required_keys
        self.flush_every = max(1, flush_every)
        self.repair_msg: str | None = None
        self.bytes_written = 0
        self.records = 0
        self._pending_flush = 0
        self._dirty_pos: int | None = None
        self._f = None

    def open(self) -> str | None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.repair_msg = live.repair_ndjson_tail(self.path, required_keys=self.required_keys)
        self._f = open(self.path, "a", encoding="utf-8")  # noqa: SIM115
        self.bytes_written = self.path.stat().st_size if self.path.exists() else 0
        return self.repair_msg

    def write(self, rec: Mapping[str, Any]) -> int:
        assert self._f is not None
        line = json.dumps(rec, separators=(",", ":")) + "\n"
        if self._dirty_pos is not None:
            self._f.seek(self._dirty_pos)
            self._f.truncate(self._dirty_pos)
            self._dirty_pos = None
        pos = self._f.tell()
        try:
            self._f.write(line)
            self._pending_flush += 1
            if self._pending_flush >= self.flush_every:
                self._f.flush()
                self._pending_flush = 0
        except Exception:
            self._dirty_pos = pos
            try:
                self._f.seek(pos)
                self._f.truncate(pos)
                self._dirty_pos = None
            except Exception:
                pass
            raise
        n_bytes = len(line.encode("utf-8"))
        self.bytes_written += n_bytes
        self.records += 1
        return n_bytes

    def flush(self) -> None:
        if self._f is not None:
            self._f.flush()
            self._pending_flush = 0

    def close(self) -> None:
        if self._f is not None:
            try:
                self._f.flush()
            finally:
                self._f.close()
                self._f = None


class OrderBookState:
    """Tracks one instrument's L2 book from Deribit snapshot (`none.10.100ms`) or incremental (`100ms`) feeds."""

    def __init__(self, max_levels: int = 10):
        self.max_levels = max_levels
        self.bids: dict[float, float] = {}
        self.asks: dict[float, float] = {}
        self.last_change_id: int | None = None
        self._initialized = False
        self.stale_count = 0
        self.crossed_count = 0
        self._last_top: tuple[tuple[tuple[float, float], ...], tuple[tuple[float, float], ...]] | None = None

    def _current_top(self) -> tuple[list[list[float]], list[list[float]]]:
        top_b = sorted(self.bids.items(), key=lambda kv: kv[0], reverse=True)[: self.max_levels]
        top_a = sorted(self.asks.items(), key=lambda kv: kv[0])[: self.max_levels]
        return [[p, s] for p, s in top_b], [[p, s] for p, s in top_a]

    def apply(self, data: Mapping[str, Any]) -> tuple[list[list[float]], list[list[float]], bool]:
        """Apply a Deribit `book.*` notification; returns `(top_bids, top_asks, changed)`.

        Raises `SequenceGapError` if an incremental `change` arrives before an initial snapshot
        or if `prev_change_id` does not match `last_change_id`.
        """
        msg_type = data.get("type")
        cid_raw = data.get("change_id")
        cid = int(cid_raw) if cid_raw is not None else None
        prev_raw = data.get("prev_change_id")
        prev_cid = int(prev_raw) if prev_raw is not None else None

        if msg_type == "change":
            if not self._initialized:
                raise SequenceGapError("incremental book change received before initial snapshot")
            if cid is not None and self.last_change_id is not None and cid <= self.last_change_id:
                self.stale_count += 1
                top_b, top_a = self._current_top()
                return top_b, top_a, False
            if prev_cid is not None and self.last_change_id is not None and prev_cid != self.last_change_id:
                raise SequenceGapError(
                    f"book change_id gap: prev_change_id={prev_cid} != last_change_id={self.last_change_id}"
                )
            for side_map, updates in ((self.bids, data.get("bids", ())), (self.asks, data.get("asks", ()))):
                for action, price, amount in updates:
                    p = float(price)
                    if action == "delete" or float(amount) <= 0:
                        side_map.pop(p, None)
                    else:
                        side_map[p] = float(amount)
        else:
            # Snapshot format: either [[p, s], ...] (book.*.none.N.100ms) or [["new", p, s], ...] (book.*.100ms)
            if cid is not None and self.last_change_id is not None and cid < self.last_change_id:
                self.stale_count += 1
                top_b, top_a = self._current_top()
                return top_b, top_a, False
            self.bids.clear()
            self.asks.clear()
            for side_map, levels in ((self.bids, data.get("bids", ())), (self.asks, data.get("asks", ()))):
                for item in levels:
                    if len(item) == 3:
                        action, price, amount = item
                        if action != "delete" and float(amount) > 0:
                            side_map[float(price)] = float(amount)
                    elif len(item) == 2:
                        price, amount = item
                        if float(amount) > 0:
                            side_map[float(price)] = float(amount)
            self._initialized = True

        if cid is not None:
            self.last_change_id = cid

        top_b_t = tuple(sorted(self.bids.items(), key=lambda kv: kv[0], reverse=True)[: self.max_levels])
        top_a_t = tuple(sorted(self.asks.items(), key=lambda kv: kv[0])[: self.max_levels])
        if top_b_t and top_a_t and top_b_t[0][0] > top_a_t[0][0]:
            self.crossed_count += 1
        sig = (top_b_t, top_a_t)
        changed = sig != self._last_top
        self._last_top = sig
        return [[p, s] for p, s in top_b_t], [[p, s] for p, s in top_a_t], changed


# --- instrument selection & live L2 recorder -------------------------------------------------------


def select_active_dvol_options(
    client: Client,
    currencies: Sequence[str],
    *,
    now_s: int | None = None,
    min_delta: float = 0.01,
) -> dict[str, dict[str, Any]]:
    """Discover near+far DVOL expiries and active option instruments (`|delta_b76| >= min_delta`)."""
    now_s = int(dt.datetime.now(UTC).timestamp()) if now_s is None else now_s
    selected: dict[str, dict[str, Any]] = {}
    for cur in currencies:
        rows = client.get("public/get_book_summary_by_currency", {"currency": cur, "kind": "option"})
        by_exp: dict[int, list[dict[str, Any]]] = {}
        for r in rows:
            name = r.get("instrument_name", "")
            try:
                _, exp_s, _, _ = replay.parse_instrument(name)
            except (ValueError, KeyError, IndexError):
                continue
            by_exp.setdefault(exp_s, []).append(r)

        near, far = recipe.select_expiries(now_s, by_exp)
        if near is None or far is None:
            raise WebSocketError(f"{cur}: cannot select near/far expiries from {len(by_exp)} expiries")

        insts: list[str] = []
        for exp_s in (near, far):
            t_yr = (exp_s - now_s) / (365.0 * 86400.0)
            for r in sorted(
                by_exp[exp_s], key=lambda x: (int(x["instrument_name"].split("-")[2]), x["instrument_name"])
            ):
                name = r["instrument_name"]
                _, _, strike_i, kind = replay.parse_instrument(name)
                up = r.get("underlying_price")
                iv = r.get("mark_iv")
                if up is None or iv is None or float(up) <= 0 or float(iv) <= 0:
                    continue
                d = black.delta(float(up), float(strike_i), float(iv) / 100.0, t_yr, kind)
                if abs(d) >= min_delta:
                    insts.append(name)

        selected[cur] = {
            "near_expiry_s": near,
            "far_expiry_s": far,
            "near_expiry_utc": dt.datetime.fromtimestamp(near, UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "far_expiry_utc": dt.datetime.fromtimestamp(far, UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "instruments": insts,
        }
    return selected


class L2Recorder:
    """Bounded live WebSocket L2 depth + trade tape + companion 1 Hz REST quote/DVOL recorder."""

    def __init__(
        self,
        out: Path,
        duration_s: float,
        *,
        currencies: Sequence[str] = ("BTC", "ETH"),
        ws_url: str = WS_URL,
        rest_base_url: str = BASE_URL,
        rest_rate: float = 5.0,
        rest_interval: float = 1.0,
        min_delta: float = 0.01,
        depth_levels: int = 10,
        channel_mode: str = "snapshot10",
        max_bytes: int = 24 * 1024 * 1024,
        heartbeat_s: int = 15,
        with_rest: bool = True,
        log_path: Path | None = None,
        clock=time.time,
    ):
        if channel_mode not in ("snapshot10", "incremental"):
            raise ValueError(f"channel_mode must be 'snapshot10' or 'incremental', not {channel_mode!r}")
        self.out = Path(out)
        self.duration_s = float(duration_s)
        self.currencies = tuple(currencies)
        self.ws_url = ws_url
        self.rest_base_url = rest_base_url
        self.rest_rate = rest_rate
        self.rest_interval = rest_interval
        self.min_delta = min_delta
        self.depth_levels = depth_levels
        self.channel_mode = channel_mode
        self.max_bytes = max_bytes
        self.heartbeat_s = heartbeat_s
        self.with_rest = with_rest
        self.log_path = Path(log_path) if log_path else self.out / "record-l2.log"
        self.clock = clock

        self._stop = threading.Event()
        self._lock = threading.Lock()
        self.counts: Counter[str] = Counter()
        self.reconnects = 0
        self.cap_hit = False
        self.selected: dict[str, dict[str, Any]] = {}
        self._rest_rec: live.Recorder | None = None

    def log(self, msg: str) -> None:
        line = f"{dt.datetime.now(UTC).isoformat(timespec='seconds')} {msg}\n"
        with self._lock:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.log_path, "a", encoding="utf-8") as f:
                f.write(line)

    def stop(self) -> None:
        self._stop.set()
        if self._rest_rec is not None:
            self._rest_rec.stop()

    def _book_channel(self, inst: str) -> str:
        if self.channel_mode == "snapshot10":
            return f"book.{inst}.none.{self.depth_levels}.100ms"
        return f"book.{inst}.100ms"

    def _build_channels(self) -> list[str]:
        ch: list[str] = []
        for cur in self.currencies:
            ch.append(f"trades.option.{cur}.100ms")
            ch.append(f"deribit_volatility_index.{cur.lower()}_usd")
            for inst in self.selected[cur]["instruments"]:
                ch.append(self._book_channel(inst))
        return ch

    def run(self) -> dict[str, Any]:
        self.out.mkdir(parents=True, exist_ok=True)
        client = Client(self.rest_base_url, rate=self.rest_rate, timeout=15.0)
        start_s = self.clock()
        end_s = start_s + self.duration_s
        start_dt = dt.datetime.fromtimestamp(start_s, UTC)
        end_dt = dt.datetime.fromtimestamp(end_s, UTC)

        self.selected = select_active_dvol_options(
            client, self.currencies, now_s=int(start_s), min_delta=self.min_delta
        )
        channels = self._build_channels()
        self.log(
            f"start duration={self.duration_s:.1f}s currencies={self.currencies} "
            f"channels={len(channels)} mode={self.channel_mode} max_bytes={self.max_bytes}"
        )

        # Open hardened NDJSON writers per currency
        book_writers: dict[str, HardenedNdjsonWriter] = {}
        trade_writers: dict[str, HardenedNdjsonWriter] = {}
        dvol_writers: dict[str, HardenedNdjsonWriter] = {}
        for cur in self.currencies:
            bw = HardenedNdjsonWriter(self.out / f"l2-book-{cur}.ndjson", required_keys=("t_recv_ms", "i", "b", "a"))
            tw = HardenedNdjsonWriter(self.out / f"l2-trades-{cur}.ndjson", required_keys=("t_recv_ms", "i", "p", "a"))
            dw = HardenedNdjsonWriter(self.out / f"l2-dvol-{cur}.ndjson", required_keys=("t_recv_ms", "ts", "v"))
            for name, w in ((f"l2-book-{cur}", bw), (f"l2-trades-{cur}", tw), (f"l2-dvol-{cur}", dw)):
                rep = w.open()
                if rep:
                    self.log(f"{name} {rep}")
            book_writers[cur], trade_writers[cur], dvol_writers[cur] = bw, tw, dw

        rest_thread: threading.Thread | None = None
        if self.with_rest:
            self._rest_rec = live.Recorder(
                Client(self.rest_base_url, rate=self.rest_rate, max_attempts=1, timeout=10.0),
                self.out,
                start_dt,
                end_dt,
                currencies=self.currencies,
                interval=self.rest_interval,
                expiry_days=(0, 70),
                log_path=self.out / "record-live.log",
                clock=self.clock,
            )
            rest_thread = threading.Thread(
                target=self._rest_rec.run, kwargs={"progress_every": 60.0}, name="rest-companion", daemon=True
            )
            rest_thread.start()

        books: dict[str, OrderBookState] = {}
        total_bytes = sum(
            w.bytes_written for w in (*book_writers.values(), *trade_writers.values(), *dvol_writers.values())
        )
        next_log = start_s + 60.0
        failures = 0

        try:
            while not self._stop.is_set() and self.clock() < end_s:
                ws = WebSocketClient(self.ws_url, timeout=15.0)
                try:
                    ws.connect()
                    books.clear()  # fresh session: drop stale book levels & last_change_id
                    last_ws_msg_s = self.clock()
                    stale_timeout = max(30.0, 3.0 * self.heartbeat_s)
                    req_id = 1
                    ws.send_json(
                        {
                            "jsonrpc": "2.0",
                            "id": req_id,
                            "method": "public/set_heartbeat",
                            "params": {"interval": self.heartbeat_s},
                        }
                    )
                    req_id += 1
                    for i in range(0, len(channels), 40):
                        ws.send_json(
                            {
                                "jsonrpc": "2.0",
                                "id": req_id,
                                "method": "public/subscribe",
                                "params": {"channels": channels[i : i + 40]},
                            }
                        )
                        req_id += 1
                    if failures:
                        self.log(f"ws reconnected after {failures} failure(s)")
                        self.reconnects += 1
                    failures = 0

                    while not self._stop.is_set() and self.clock() < end_s:
                        rem = end_s - self.clock()
                        if rem <= 0:
                            break
                        raw = ws.recv_text(timeout=min(1.0, rem))
                        now_s = self.clock()
                        if now_s >= next_log:
                            self.log(
                                f"progress counts={dict(sorted(self.counts.items()))} ws_mb={total_bytes / 1e6:.2f}"
                            )
                            next_log = now_s + 60.0
                        if raw is None:
                            if now_s - last_ws_msg_s > stale_timeout:
                                raise WebSocketError(f"no WebSocket frame for {stale_timeout:.0f}s")
                            continue
                        last_ws_msg_s = now_s
                        msg = json.loads(raw)
                        method = msg.get("method")
                        if method == "heartbeat":
                            if msg.get("params", {}).get("type") == "test_request":
                                ws.send_json({"jsonrpc": "2.0", "id": req_id, "method": "public/test", "params": {}})
                                req_id += 1
                            continue
                        if method != "subscription":
                            continue

                        params = msg.get("params", {})
                        channel = params.get("channel", "")
                        data = params.get("data")
                        t_recv_ms = int(self.clock() * 1000)

                        if channel.startswith("book.") and isinstance(data, dict):
                            inst = data.get("instrument_name", "")
                            cur = inst.split("-")[0]
                            if cur not in book_writers:
                                continue
                            state = books.setdefault(inst, OrderBookState(max_levels=self.depth_levels))
                            try:
                                top_b, top_a, changed = state.apply(data)
                            except SequenceGapError as gap_err:
                                self.counts["seq-gaps"] += 1
                                self.log(f"book resync {inst}: {gap_err}")
                                books.pop(inst, None)
                                ws.send_json(
                                    {
                                        "jsonrpc": "2.0",
                                        "id": req_id,
                                        "method": "public/unsubscribe",
                                        "params": {"channels": [channel]},
                                    }
                                )
                                req_id += 1
                                ws.send_json(
                                    {
                                        "jsonrpc": "2.0",
                                        "id": req_id,
                                        "method": "public/subscribe",
                                        "params": {"channels": [channel]},
                                    }
                                )
                                req_id += 1
                                continue
                            if top_b and top_a and top_b[0][0] > top_a[0][0]:
                                self.counts["crossed-books"] += 1
                                if self.counts["crossed-books"] <= 5:
                                    self.log(f"skipping crossed book {inst}: bid={top_b[0][0]} > ask={top_a[0][0]}")
                                continue
                            if changed:
                                rec = {
                                    "t_recv_ms": t_recv_ms,
                                    "ts": int(data.get("timestamp", t_recv_ms)),
                                    "i": inst,
                                    "cid": data.get("change_id"),
                                    "b": top_b,
                                    "a": top_a,
                                }
                                total_bytes += book_writers[cur].write(rec)
                                self.counts[f"book-{cur}"] += 1
                        elif channel.startswith("trades.option.") and isinstance(data, list):
                            parts = channel.split(".")
                            cur = parts[2] if len(parts) > 2 else ""
                            if cur not in trade_writers:
                                continue
                            for tr in data:
                                rec = {
                                    "t_recv_ms": t_recv_ms,
                                    "ts": int(tr.get("timestamp", t_recv_ms)),
                                    "i": tr.get("instrument_name"),
                                    "p": float(tr["price"]),
                                    "a": float(tr["amount"]),
                                    "d": tr.get("direction"),
                                    "iv": tr.get("iv"),
                                }
                                total_bytes += trade_writers[cur].write(rec)
                                self.counts[f"trades-{cur}"] += 1
                        elif channel.startswith("deribit_volatility_index.") and isinstance(data, dict):
                            idx_name = str(data.get("index_name", "")).upper()
                            cur = idx_name.split("_")[0]
                            if cur in dvol_writers and data.get("volatility") is not None:
                                rec = {
                                    "t_recv_ms": t_recv_ms,
                                    "ts": int(data.get("timestamp", t_recv_ms)),
                                    "v": float(data["volatility"]),
                                }
                                total_bytes += dvol_writers[cur].write(rec)
                                self.counts[f"ws-dvol-{cur}"] += 1

                        if total_bytes >= self.max_bytes:
                            self.cap_hit = True
                            self.log(f"max_bytes cap hit ({total_bytes} >= {self.max_bytes}); stopping cleanly")
                            self.stop()
                            break
                except Exception as e:  # noqa: BLE001
                    failures += 1
                    backoff = min(15.0, 0.5 * 2 ** min(failures, 6))
                    self.log(f"ws error #{failures}: {e!r}; reconnect in {backoff:.1f}s")
                    if self._stop.wait(min(backoff, max(0.0, end_s - self.clock()))):
                        break
                finally:
                    ws.close()
        except KeyboardInterrupt:
            self.stop()
            self.log("interrupted")
        finally:
            if self._rest_rec is not None:
                self._rest_rec.stop()
            if rest_thread is not None:
                rest_thread.join(timeout=15.0)
            for w in (*book_writers.values(), *trade_writers.values(), *dvol_writers.values()):
                w.close()

        meta = {
            "start_utc": start_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "end_utc": dt.datetime.fromtimestamp(self.clock(), UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "planned_duration_s": self.duration_s,
            "currencies": list(self.currencies),
            "channel_mode": self.channel_mode,
            "depth_levels": self.depth_levels,
            "min_delta": self.min_delta,
            "selected": self.selected,
            "ws_counts": dict(sorted(self.counts.items())),
            "ws_bytes": total_bytes,
            "reconnects": self.reconnects,
            "cap_hit": self.cap_hit,
            "rest_counts": dict(sorted(self._rest_rec.counts.items())) if self._rest_rec else {},
            "rest_errors": dict(sorted(self._rest_rec.errors.items())) if self._rest_rec else {},
        }
        (self.out / "l2-meta.json").write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
        self.log(f"done ws_counts={meta['ws_counts']} ws_mb={total_bytes / 1e6:.2f} reconnects={self.reconnects}")
        return meta


# --- L1-vs-L2 thin-book wing & A2 tick-mode audit --------------------------------------------------


def _cfg_with(base: book.Config, overrides: Mapping[tuple[str, str], Any]) -> book.Config:
    sections = {sec: dict(vals) for sec, vals in base.s.items()}
    for (sec, key), val in overrides.items():
        sections[sec][key] = val
    return book.Config(base.name, base.num, sections)


def _delta_bucket(kind: str, abs_delta: float) -> str:
    if abs_delta < 0.15:
        return f"{kind}_wing_05_15"
    if abs_delta < 0.35:
        return f"{kind}_shoulder_15_35"
    return "ATM_35_65"


def _load_ws_dvol(path: Path) -> dict[int, float]:
    out: dict[int, float] = {}
    if not path.exists():
        return out
    for obj in live.iter_ndjson(path, required_keys=("ts", "v")):
        out[int(obj["ts"]) // 1000] = float(obj["v"])
    return out


def _eval_l2_snapshot(
    snap: replay.Snapshot,
    l2_books: Mapping[str, tuple[list[tuple[float, float]], list[tuple[float, float]]]],
    trades_by_inst: Mapping[str, Sequence[tuple[int, float, float]]],
    cfg: book.Config,
    *,
    mode: str,
    use_server_time: bool = True,
):
    """Evaluate one snapshot through `book.dvol_raw` under L1 or L2 book construction."""
    num = cfg.num
    now_s = snap.t_server_s if use_server_time else snap.t_req_s
    ex = cfg.s["expiries"]
    near, far = recipe.select_expiries(
        now_s,
        snap.chains,
        horizon=ex["horizon_days"] * 86400,
        min_age=ex["min_listed_seconds"],
        near_inclusive=ex["near_inclusive"],
    )
    if near is None or far is None:
        raise recipe.RecipeError(f"need near and far expiry, got {near}, {far}")

    vol = cfg.s["depth"]["volume"]
    ip = cfg.s["instrument_price"]
    day_count = cfg.s["time"]["day_count"]

    def _nv(x: float | int):
        return Fraction(str(x)) if num is Fraction else float(x)

    chains_q: dict[int, list[book.Quote]] = {}
    fallbacks = {e: _nv(snap.underlyings[e]) for e in (near, far)}

    for exp in (near, far):
        t_yr = num(recipe.year_fraction(exp - now_s, day_count=day_count))
        qs: list[book.Quote] = []
        for r in snap.chains[exp]:
            k = Fraction(r.strike) if num is Fraction else float(r.strike)
            up = _nv(r.underlying_price)
            iv = _nv(r.mark_iv)
            mk = _nv(r.mark)
            d = black.delta(up, k, iv, t_yr, r.kind)
            marks = ((now_s - ip["mark_delay_seconds"][0], _nv(r.past_mark)),) if r.past_mark is not None else ()
            if mode == "mark_only":
                bids: Sequence | Mapping = {}
                asks: Sequence | Mapping = {}
                trs: Sequence = ()
                marks = ()
            elif mode == "l1":
                bids = {_nv(r.bid): vol} if r.bid is not None else {}
                asks = {_nv(r.ask): vol} if r.ask is not None else {}
                trs = ()
            elif mode == "l2":
                l2 = l2_books.get(r.name)
                if l2 is not None:
                    bids = [(_nv(p), _nv(s)) for p, s in l2[0]]
                    asks = [(_nv(p), _nv(s)) for p, s in l2[1]]
                else:
                    bids = {_nv(r.bid): vol} if r.bid is not None else {}
                    asks = {_nv(r.ask): vol} if r.ask is not None else {}
                raw_tr = trades_by_inst.get(r.name, ())
                trs = [(ts, _nv(p), _nv(a)) for ts, p, a in raw_tr] if num is Fraction else raw_tr
            else:
                raise ValueError(f"unknown mode {mode!r}")
            qs.append(book.Quote(k, r.kind, bids, asks, d, mk, trs, marks))
        chains_q[exp] = qs

    return book.dvol_raw(now_s, chains_q, cfg, fallbacks=fallbacks)


def _resolve_ndjson(folder: Path, stem: str) -> Path:
    """Return `<folder>/<stem>.ndjson` if present, else `<folder>/<stem>.ndjson.gz`."""
    raw = folder / f"{stem}.ndjson"
    if raw.exists():
        return raw
    gz = folder / f"{stem}.ndjson.gz"
    if gz.exists():
        return gz
    return raw


def audit_l2_capture(
    capture_dir: Path,
    cfg_path: Path,
    *,
    currencies: Sequence[str] = ("BTC", "ETH"),
    depth_volumes: Mapping[str, Fraction] | None = None,
    warmup_s: int = 10,
    exact_sample: int = 5,
    return_series: bool = False,
) -> dict[str, Any]:
    """Audit L1 top-of-book vs L2 depth VWAP (A2 fixed tick vs tick_steps) and thin-book put wings."""
    capture_dir = Path(capture_dir)
    base_f = book.load_config(cfg_path, num=float)
    base_e = book.load_config(cfg_path, num=Fraction)
    dvols = {**DEFAULT_DEPTH_VOLUME, **(depth_volumes or {})}

    out: dict[str, Any] = {"capture_dir": capture_dir.as_posix(), "currencies": {}}

    for cur in currencies:
        opt_path = _resolve_ndjson(capture_dir, f"options-{cur}")
        book_path = _resolve_ndjson(capture_dir, f"l2-book-{cur}")
        trade_path = _resolve_ndjson(capture_dir, f"l2-trades-{cur}")
        dvol_rest_path = _resolve_ndjson(capture_dir, f"dvol-{cur}")
        dvol_ws_path = _resolve_ndjson(capture_dir, f"l2-dvol-{cur}")

        pub: dict[int, float] = {}
        if dvol_rest_path.exists():
            pub.update(replay.load_published_ndjson(dvol_rest_path))
        ws_pub = _load_ws_dvol(dvol_ws_path)
        for k, v in ws_pub.items():
            pub.setdefault(k, v)

        snaps = list(replay.iter_snapshots(opt_path, mark_delay=base_f.s["instrument_price"]["mark_delay_seconds"]))
        if not snaps:
            raise ValueError(f"no option snapshots in {opt_path}")

        # Load L2 book events and trades sorted by timestamp (tie-broken by change_id)
        book_events = sorted(
            live.iter_ndjson(book_path, required_keys=("ts", "i", "b", "a")),
            key=lambda x: (int(x["ts"]), int(x["cid"]) if x.get("cid") is not None else -1),
        )
        trade_events = (
            sorted(live.iter_ndjson(trade_path, required_keys=("ts", "i", "p", "a")), key=lambda x: int(x["ts"]))
            if trade_path.exists()
            else []
        )

        dv_frac = dvols.get(cur, Fraction(2))
        dv_float = float(dv_frac)
        cfg_l1 = _cfg_with(base_f, {("depth", "volume"): dv_float, ("depth", "tick_mode"): "fixed"})
        cfg_l2_fixed = _cfg_with(base_f, {("depth", "volume"): dv_float, ("depth", "tick_mode"): "fixed"})
        cfg_l2_steps = _cfg_with(base_f, {("depth", "volume"): dv_float, ("depth", "tick_mode"): "steps"})
        cfg_l2_fixed_ex = _cfg_with(base_e, {("depth", "volume"): dv_frac, ("depth", "tick_mode"): "fixed"})
        cfg_l2_steps_ex = _cfg_with(base_e, {("depth", "volume"): dv_frac, ("depth", "tick_mode"): "steps"})

        # Also sweep alternative DepthVolume values on ETH/BTC to identify Deribit's exact DepthVolume
        sweep_vols = (
            (Fraction(2), Fraction(10), Fraction(20), Fraction(25), Fraction(30), Fraction(50))
            if cur == "ETH"
            else (Fraction(1), Fraction(2), Fraction(5))
        )
        sweep_cfgs = {
            str(v): _cfg_with(base_f, {("depth", "volume"): float(v), ("depth", "tick_mode"): "steps"})
            for v in sweep_vols
        }

        cur_books: dict[str, tuple[list[tuple[float, float]], list[tuple[float, float]]]] = {}
        cur_ws_l1: dict[str, tuple[list[tuple[float, float]], list[tuple[float, float]]]] = {}
        cur_cids: dict[str, int] = {}
        out_of_order_skipped = 0
        active_trades: dict[str, deque[tuple[int, float, float]]] = {}
        bi = 0
        ti = 0
        n_be = len(book_events)
        n_te = len(trade_events)

        times_s: list[int] = []
        raw_l1: list[float] = []
        raw_l1_ws: list[float] = []
        raw_l2_fixed: list[float] = []
        raw_l2_steps: list[float] = []
        raw_mark: list[float] = []
        raw_sweep: dict[str, list[float]] = {k: [] for k in sweep_cfgs}
        src_l1: Counter[str] = Counter()
        src_l1_ws: Counter[str] = Counter()
        src_l2_fixed: Counter[str] = Counter()
        src_l2_steps: Counter[str] = Counter()
        l2_coverage_ratios: list[float] = []

        # Microstructure accumulators (per delta bucket and per strike)
        bucket_stats: dict[str, dict[str, Any]] = {}
        strike_impacts: dict[str, list[float]] = {}
        strike_meta: dict[str, dict[str, Any]] = {}
        exact_checks: list[dict[str, Any]] = []

        dk_fixed = cfg_l2_fixed.depth_kwargs()
        dk_steps = cfg_l2_steps.depth_kwargs()
        sp_cfg = cfg_l2_fixed.s["spread"]
        st_cfg = cfg_l2_fixed.s["strikes"]
        t_target = float(cfg_l2_steps.s["expiries"]["target_days"]) / 365.0
        trade_win = cfg_l2_fixed.s["instrument_price"]["trade_window_seconds"]
        t_start_s = snaps[0].t_server_s

        # Precompute evenly spaced exact-check positions over post-warmup snapshots
        n_post = sum(1 for s in snaps if s.t_server_s - t_start_s >= warmup_s)
        sample_eval_indices: set[int] = set()
        if exact_sample > 0 and n_post > 0:
            step = max(1, n_post // exact_sample)
            sample_eval_indices = set(range(0, n_post, step)[:exact_sample])
        eval_idx = 0

        for snap in snaps:
            now_s = snap.t_server_s
            cutoff_ms = now_s * 1000 + 500  # align within current second
            while bi < n_be and int(book_events[bi]["ts"]) <= cutoff_ms:
                ev = book_events[bi]
                bi += 1
                inst = ev["i"]
                cid_raw = ev.get("cid")
                if cid_raw is not None:
                    cid = int(cid_raw)
                    if inst in cur_cids and cid < cur_cids[inst]:
                        out_of_order_skipped += 1
                        continue
                    cur_cids[inst] = cid
                b_lvls = [(float(p), float(s)) for p, s in ev["b"]]
                a_lvls = [(float(p), float(s)) for p, s in ev["a"]]
                cur_books[inst] = (b_lvls, a_lvls)
                cur_ws_l1[inst] = (
                    [(b_lvls[0][0], dv_float)] if b_lvls else [],
                    [(a_lvls[0][0], dv_float)] if a_lvls else [],
                )
            while ti < n_te and int(trade_events[ti]["ts"]) <= cutoff_ms:
                tr = trade_events[ti]
                dq = active_trades.setdefault(tr["i"], deque())
                dq.append((int(tr["ts"]) // 1000, float(tr["p"]), float(tr["a"])))
                ti += 1
            for dq in active_trades.values():
                while dq and now_s - dq[0][0] > trade_win + 5:
                    dq.popleft()

            if now_s - t_start_s < warmup_s or not cur_books:
                continue

            v_l1, r1_l1, r2_l1 = _eval_l2_snapshot(snap, cur_books, active_trades, cfg_l1, mode="l1")
            v_l1_ws, r1_l1_ws, r2_l1_ws = _eval_l2_snapshot(snap, cur_ws_l1, active_trades, cfg_l1, mode="l2")
            v_f, r1_f, r2_f = _eval_l2_snapshot(snap, cur_books, active_trades, cfg_l2_fixed, mode="l2")
            v_st, r1_st, r2_st = _eval_l2_snapshot(snap, cur_books, active_trades, cfg_l2_steps, mode="l2")
            v_mk, _, _ = _eval_l2_snapshot(snap, cur_books, active_trades, cfg_l1, mode="mark_only")

            times_s.append(now_s)
            raw_l1.append(float(v_l1))
            raw_l1_ws.append(float(v_l1_ws))
            raw_l2_fixed.append(float(v_f))
            raw_l2_steps.append(float(v_st))
            raw_mark.append(float(v_mk))
            for sv_k, scfg in sweep_cfgs.items():
                vs, _, _ = _eval_l2_snapshot(snap, cur_books, active_trades, scfg, mode="l2")
                raw_sweep[sv_k].append(float(vs))

            for r in (r1_l1, r2_l1):
                src_l1.update(r.sources)
            for r in (r1_l1_ws, r2_l1_ws):
                src_l1_ws.update(r.sources)
            for r in (r1_f, r2_f):
                src_l2_fixed.update(r.sources)
            for r in (r1_st, r2_st):
                src_l2_steps.update(r.sources)

            # Exact Fraction vs float parity check on sampled live L2 snapshots
            if eval_idx in sample_eval_indices:
                ve_f, _, _ = _eval_l2_snapshot(snap, cur_books, active_trades, cfg_l2_fixed_ex, mode="l2")
                ve_st, _, _ = _eval_l2_snapshot(snap, cur_books, active_trades, cfg_l2_steps_ex, mode="l2")
                exact_checks.append(
                    {
                        "utc": dt.datetime.fromtimestamp(now_s, UTC).strftime("%H:%M:%S"),
                        "l2_fixed_abs_diff": abs(float(ve_f) - float(v_f)),
                        "l2_steps_abs_diff": abs(float(ve_st) - float(v_st)),
                    }
                )
            eval_idx += 1

            # Per-strike microstructure & L1-vs-L2 wing basis on kept DVOL strikes
            total_kept = 0
            covered_kept = 0
            t1, t2 = float(r1_st.t), float(r2_st.t)
            w_exp = {
                r1_st.expiry: (t1 * (t2 - t_target)) / ((t2 - t1) * t_target) / t1,
                r2_st.expiry: (t2 * (t_target - t1)) / ((t2 - t1) * t_target) / t2,
            }
            v30_ref = (float(v_st) / 100.0) ** 2
            dvol_per_var = 50.0 / max(math.sqrt(v30_ref), 1e-6)  # d(100*sqrt(V))/dV = 50/sqrt(V)

            for er in (r1_st, r2_st):
                ks = [k for k, _ in er.prices]
                ws = recipe.widths(ks)
                width_map = dict(zip(ks, ws, strict=True))
                kept_set = set(ks)
                t_yr = float(er.t)
                fwd_v = float(er.forward)
                cutoff_v = float(er.cutoff)
                for r in snap.chains[er.expiry]:
                    kf = float(r.strike)
                    if kf not in kept_set:
                        continue
                    if (r.kind == "P" and kf > cutoff_v) or (r.kind == "C" and kf < cutoff_v):
                        continue
                    d_val = black.delta(r.underlying_price, kf, r.mark_iv, t_yr, r.kind)
                    if recipe.delta_discarded(
                        d_val,
                        cutoff=st_cfg["delta_cutoff"],
                        inclusive=st_cfg["delta_inclusive"],
                        absolute=st_cfg["abs_put_delta"] or r.kind == "C",
                    ):
                        continue
                    total_kept += 1
                    l2 = cur_books.get(r.name)
                    if l2 is None:
                        continue
                    covered_kept += 1
                    bids_l2, asks_l2 = l2
                    b1_sz = bids_l2[0][1] if bids_l2 else 0.0
                    a1_sz = asks_l2[0][1] if asks_l2 else 0.0
                    thin_b = b1_sz < dv_float
                    thin_a = a1_sz < dv_float

                    l1_b = bids_l2[0][0] if bids_l2 else None
                    l1_a = asks_l2[0][0] if asks_l2 else None
                    l1_mid = (
                        None
                        if (l1_b is None or l1_a is None or l1_b > l1_a or recipe.is_wide(l1_b, l1_a, **sp_cfg))
                        else (l1_b + l1_a) / 2.0
                    )
                    l2_mid_f = recipe.mid_depth_price(bids_l2, asks_l2, **dk_fixed)
                    l2_mid_s = recipe.mid_depth_price(bids_l2, asks_l2, **dk_steps)

                    bkt = _delta_bucket(r.kind, abs(d_val))
                    bs = bucket_stats.setdefault(
                        bkt,
                        {
                            "obs": 0,
                            "thin_bid": 0,
                            "thin_ask": 0,
                            "thin_either": 0,
                            "l1_wide": 0,
                            "l2_fixed_wide": 0,
                            "l2_steps_wide": 0,
                            "diff_steps_vs_l1": [],
                            "diff_fixed_vs_l1": [],
                            "diff_steps_vs_fixed": [],
                            "volpt_shift_steps_vs_l1": [],
                        },
                    )
                    bs["obs"] += 1
                    bs["thin_bid"] += int(thin_b)
                    bs["thin_ask"] += int(thin_a)
                    bs["thin_either"] += int(thin_b or thin_a)
                    bs["l1_wide"] += int(l1_mid is None)
                    bs["l2_fixed_wide"] += int(l2_mid_f is None)
                    bs["l2_steps_wide"] += int(l2_mid_s is None)

                    p_l1 = l1_mid if l1_mid is not None else r.mark
                    p_l2f = l2_mid_f if l2_mid_f is not None else r.mark
                    p_l2s = l2_mid_s if l2_mid_s is not None else r.mark
                    d_sl1 = p_l2s - p_l1
                    d_fl1 = p_l2f - p_l1
                    d_sf = p_l2s - p_l2f
                    bs["diff_steps_vs_l1"].append(d_sl1)
                    bs["diff_fixed_vs_l1"].append(d_fl1)
                    bs["diff_steps_vs_fixed"].append(d_sf)

                    atm_wt = 0.5 if kf == cutoff_v else 1.0
                    d_var = 2.0 * atm_wt * d_sl1 * width_map[kf] / (kf * kf) * fwd_v * w_exp[er.expiry]
                    d_volpt = d_var * dvol_per_var
                    bs["volpt_shift_steps_vs_l1"].append(d_volpt)
                    strike_impacts.setdefault(r.name, []).append(d_volpt)
                    strike_meta[r.name] = {
                        "strike": r.strike,
                        "kind": r.kind,
                        "width": width_map[kf],
                        "abs_delta": round(abs(d_val), 4),
                        "expiry_s": er.expiry,
                    }

            if total_kept > 0:
                l2_coverage_ratios.append(covered_kept / total_kept)

        if not times_s:
            raise ValueError(f"{cur}: no L2-aligned snapshots after warmup={warmup_s}s")

        # Compare Raw and EMA(240, seeded from published at t0) against published 1s DVOL
        t_eval0, t_eval1 = times_s[0], times_s[-1] + 1
        seed0 = pub.get(times_s[0])

        def _series_metrics(
            raw_vals: Sequence[float],
            *,
            _times=times_s,
            _pub=pub,
            _t0=t_eval0,
            _t1=t_eval1,
            _seed=seed0,
        ) -> dict[str, Any]:
            em = recipe.ema(raw_vals, period=240, form="a", seed=_seed)
            out_m: dict[str, Any] = {
                "raw_mean": round(st.fmean(raw_vals), 6),
                "ema_mean": round(st.fmean(em), 6),
            }
            if any(t in _pub for t in _times):
                st_raw = replay.tracking_stats(_times, raw_vals, _pub, _t0, _t1)
                st_ema = replay.tracking_stats(_times, em, _pub, _t0, _t1)
                out_m["raw_vs_pub"] = {
                    "n": st_raw.n,
                    "bias": round(st_raw.bias, 6),
                    "mae": round(st_raw.mae, 6),
                    "rmse": round(st_raw.rmse, 6),
                    "max_abs": round(st_raw.max_abs, 6),
                }
                out_m["ema_vs_pub"] = {
                    "n": st_ema.n,
                    "pub_mean": round(st_ema.pub_mean, 6),
                    "pred_mean": round(st_ema.pred_mean, 6),
                    "bias": round(st_ema.bias, 6),
                    "sd": round(st_ema.sd, 6),
                    "mae": round(st_ema.mae, 6),
                    "rmse": round(st_ema.rmse, 6),
                    "p95": round(st_ema.p95, 6),
                    "max_abs": round(st_ema.max_abs, 6),
                    "within_01": round(st_ema.within_01, 4),
                    "within_02": round(st_ema.within_02, 4),
                }
            return out_m

        def _pair_diff(a: Sequence[float], b: Sequence[float]) -> dict[str, float]:
            ds = [x - y for x, y in zip(a, b, strict=True)]
            abs_d = sorted(abs(d) for d in ds)
            n = len(ds)
            return {
                "mean": round(st.fmean(ds), 6),
                "mae": round(st.fmean(abs_d), 6),
                "p95_abs": round(abs_d[int(0.95 * (n - 1))], 6),
                "max_abs": round(abs_d[-1], 6),
            }

        # Summarize delta buckets
        bucket_summary: dict[str, Any] = {}
        for bkt, bs in sorted(bucket_stats.items()):
            n = bs["obs"]
            d_sl1 = bs["diff_steps_vs_l1"]
            d_sf = bs["diff_steps_vs_fixed"]
            vp = bs["volpt_shift_steps_vs_l1"]
            abs_sl1 = sorted(abs(x) for x in d_sl1)
            abs_vp = sorted(abs(x) for x in vp)
            bucket_summary[bkt] = {
                "obs": n,
                "thin_bid_pct": round(100.0 * bs["thin_bid"] / n, 2),
                "thin_ask_pct": round(100.0 * bs["thin_ask"] / n, 2),
                "thin_either_pct": round(100.0 * bs["thin_either"] / n, 2),
                "l1_wide_pct": round(100.0 * bs["l1_wide"] / n, 2),
                "l2_fixed_wide_pct": round(100.0 * bs["l2_fixed_wide"] / n, 2),
                "l2_steps_wide_pct": round(100.0 * bs["l2_steps_wide"] / n, 2),
                "l2_steps_minus_l1_coin_mean": round(st.fmean(d_sl1), 7),
                "l2_steps_minus_l1_coin_mae": round(st.fmean(abs_sl1), 7),
                "l2_steps_minus_l1_coin_p95": round(abs_sl1[int(0.95 * (n - 1))], 7),
                "l2_steps_minus_fixed_coin_mae": round(st.fmean(abs(x) for x in d_sf), 7),
                "dvol_shift_mean_volpt": round(st.fmean(vp), 6),
                "dvol_shift_mae_volpt": round(st.fmean(abs_vp), 6),
                "dvol_shift_max_volpt": round(abs_vp[-1], 6),
            }

        # Top 10 individual strikes by mean absolute L1-vs-L2 vol-point shift
        top_strikes = []
        for inst, vals in strike_impacts.items():
            abs_v = sorted(abs(x) for x in vals)
            top_strikes.append(
                {
                    "instrument": inst,
                    **strike_meta[inst],
                    "obs": len(vals),
                    "mean_volpt": round(st.fmean(vals), 6),
                    "mae_volpt": round(st.fmean(abs_v), 6),
                    "max_abs_volpt": round(abs_v[-1], 6),
                }
            )
        top_strikes.sort(key=lambda x: x["mae_volpt"], reverse=True)

        cur_doc: dict[str, Any] = {
            "depth_volume": str(dv_frac),
            "n_snapshots_evaluated": len(times_s),
            "start_utc": dt.datetime.fromtimestamp(times_s[0], UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "end_utc": dt.datetime.fromtimestamp(times_s[-1], UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "book_events": n_be,
            "out_of_order_book_events_skipped": out_of_order_skipped,
            "trade_events": n_te,
            "l2_kept_strike_coverage_pct": round(100.0 * st.fmean(l2_coverage_ratios), 2)
            if l2_coverage_ratios
            else 0.0,
            "variants": {
                "l1_tob": _series_metrics(raw_l1),
                "l1_ws": _series_metrics(raw_l1_ws),
                "l2_fixed": _series_metrics(raw_l2_fixed),
                "l2_steps": _series_metrics(raw_l2_steps),
                "mark_only": _series_metrics(raw_mark),
            },
            "depth_volume_sweep_l2_steps": {k: _series_metrics(v) for k, v in raw_sweep.items()},
            "basis_raw_volpt": {
                "l2_fixed_minus_l1": _pair_diff(raw_l2_fixed, raw_l1),
                "l2_steps_minus_l1": _pair_diff(raw_l2_steps, raw_l1),
                "l2_fixed_minus_l1_ws": _pair_diff(raw_l2_fixed, raw_l1_ws),
                "l2_steps_minus_l1_ws": _pair_diff(raw_l2_steps, raw_l1_ws),
                "l2_steps_minus_l2_fixed_A2": _pair_diff(raw_l2_steps, raw_l2_fixed),
            },
            "sources": {
                "l1_tob": dict(src_l1),
                "l1_ws": dict(src_l1_ws),
                "l2_fixed": dict(src_l2_fixed),
                "l2_steps": dict(src_l2_steps),
            },
            "delta_buckets": bucket_summary,
            "top_wing_strikes": top_strikes[:10],
            "exact_vs_float_checks": exact_checks,
        }
        if return_series:
            cur_doc["series"] = {
                "times": times_s,
                "pub": [pub.get(t) for t in times_s],
                "raw_l1": [round(x, 6) for x in raw_l1],
                "raw_l1_ws": [round(x, 6) for x in raw_l1_ws],
                "raw_l2_fixed": [round(x, 6) for x in raw_l2_fixed],
                "raw_l2_steps": [round(x, 6) for x in raw_l2_steps],
                "ema_l1": [round(x, 6) for x in recipe.ema(raw_l1, period=240, form="a", seed=seed0)],
                "ema_l1_ws": [round(x, 6) for x in recipe.ema(raw_l1_ws, period=240, form="a", seed=seed0)],
                "ema_l2_fixed": [round(x, 6) for x in recipe.ema(raw_l2_fixed, period=240, form="a", seed=seed0)],
                "ema_l2_steps": [round(x, 6) for x in recipe.ema(raw_l2_steps, period=240, form="a", seed=seed0)],
            }
        out["currencies"][cur] = cur_doc

    return out

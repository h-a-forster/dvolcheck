"""Command line: `dvolcheck fetch-dvol`, `dvolcheck verify`, `dvolcheck record-live` and `dvolcheck replay`."""

from __future__ import annotations

import argparse
import datetime as dt
import signal
import sys
from pathlib import Path

from . import book, recipe, replay
from .deribit_rest import BASE_URL, Client
from .dvol import PUBLISH_LAG, Fetcher, verify
from .live import Recorder

UTC = dt.UTC


def _date(s: str) -> dt.datetime:
    return dt.datetime.fromisoformat(s).replace(tzinfo=UTC)


def _instant(s: str) -> dt.datetime:
    t = dt.datetime.fromisoformat(s)
    return t.replace(tzinfo=UTC) if t.tzinfo is None else t.astimezone(UTC)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="dvolcheck")
    sub = ap.add_subparsers(dest="cmd", required=True)
    f = sub.add_parser("fetch-dvol", help="fetch published DVOL history (resumable)")
    f.add_argument("--currencies", default="BTC,ETH")
    f.add_argument("--resolutions", default="1,60,3600")
    f.add_argument(
        "--until",
        type=_date,
        help="UTC date, exclusive, at least 1 h ago (default: start of today UTC, "
        "or of yesterday in the first hour of the day)",
    )
    f.add_argument("--since-1", type=_date, help="first day at 1 s (default: until - 32 days)")
    f.add_argument("--since-60", type=_date, default=_date("2026-03-01"))
    f.add_argument("--since-3600", type=_date, default=_date("2021-03-01"))
    f.add_argument("--rate", type=float, default=8.0, help="requests per second, all threads (max 10)")
    f.add_argument("--data-dir", type=Path, default=Path("data"))
    f.add_argument("--log", type=Path, default=Path("tmp/fetch-dvol.log"))
    f.add_argument("--base-url", default=BASE_URL)
    v = sub.add_parser("verify", help="check data/raw against data/MANIFEST.json")
    v.add_argument("--data-dir", type=Path, default=Path("data"))
    r = sub.add_parser("record-live", help="record live DVOL and option quotes over a window (public REST)")
    r.add_argument("--start", type=_instant, required=True, help="UTC instant, e.g. 2026-11-25T06:58")
    r.add_argument("--end", type=_instant, required=True, help="UTC instant, exclusive")
    r.add_argument("--currencies", default="BTC,ETH")
    r.add_argument("--interval", type=float, default=1.0, help="seconds between polls per stream")
    r.add_argument("--expiry-days", default="0,70", help="record options expiring within lo,hi days of --start")
    r.add_argument("--out", type=Path, required=True, help="output folder (appended to, never overwritten)")
    r.add_argument("--log", type=Path, help="progress log (default <out>/record-live.log)")
    r.add_argument("--rate", type=float, default=8.0, help="requests per second, all streams (max 10)")
    r.add_argument("--base-url", default=BASE_URL)
    rp = sub.add_parser("replay", help="replay DVOL recipe on a live capture and report tracking error")
    rp.add_argument("--options", type=Path, required=True, help="options-<CUR>.ndjson from record-live")
    rp.add_argument("--published", type=Path, required=True, help="published 1 s DVOL (.csv.gz or dvol-<CUR>.ndjson)")
    rp.add_argument("--config", type=Path, default=Path("configs/recipe_v2023.toml"))
    rp.add_argument("--start", type=_instant, required=True, help="evaluation window start UTC, inclusive")
    rp.add_argument("--end", type=_instant, required=True, help="evaluation window end UTC, exclusive")
    rp.add_argument("--server-time", action="store_true", help="align snapshots by Deribit creation_timestamp")
    rp.add_argument("--seed-from-published", action="store_true", help="seed recursive EMA from published DVOL at t0")
    a = ap.parse_args(argv)

    if a.cmd == "replay":
        cfg = book.load_config(a.config, num=float)
        pub = (
            replay.load_published_csv(a.published)
            if a.published.name.endswith(".gz")
            else replay.load_published_ndjson(a.published)
        )
        times: list[int] = []
        raws: list[float] = []
        for snap in replay.iter_snapshots(a.options, mark_delay=cfg.s["instrument_price"]["mark_delay_seconds"]):
            val, _, _, _ = replay.snapshot_dvol_raw(snap, cfg, use_server_time=a.server_time)
            times.append(snap.t_server_s if a.server_time else snap.t_req_s)
            raws.append(val)
        seed = pub.get(times[0]) if (a.seed_from_published and times) else None
        em = recipe.ema(raws, **cfg.ema_kwargs(), seed=seed)
        st_eval = replay.tracking_stats(times, em, pub, int(a.start.timestamp()), int(a.end.timestamp()))
        print(
            f"n={st_eval.n} pub_mean={st_eval.pub_mean:.6f} pred_mean={st_eval.pred_mean:.6f} "
            f"bias={st_eval.bias:+.6f} mae={st_eval.mae:.6f} rmse={st_eval.rmse:.6f} "
            f"p95={st_eval.p95:.4f} max={st_eval.max_abs:.4f} within_0.01={100 * st_eval.within_01:.1f}%"
        )
        return 0

    if a.cmd == "record-live":
        lo, hi = (float(x) for x in a.expiry_days.split(","))
        if not a.start < a.end:
            ap.error("--start must be before --end")
        if not 0 < a.rate <= 10:
            ap.error("--rate must be in (0, 10]")
        if a.interval <= 0:
            ap.error("--interval must be > 0")
        rec = Recorder(
            Client(a.base_url, rate=a.rate, max_attempts=1, timeout=10.0),
            a.out,
            a.start,
            a.end,
            currencies=a.currencies.split(","),
            interval=a.interval,
            expiry_days=(lo, hi),
            log_path=a.log,
        )
        signal.signal(signal.SIGTERM, lambda *_: rec.stop())
        return 0 if rec.run() else 1

    if a.cmd == "verify":
        problems = verify(a.data_dir)
        for p in problems:
            print(p)
        print("verify: OK" if not problems else f"verify: {len(problems)} problem(s)")
        return 1 if problems else 0

    if not 0 < a.rate <= 10:
        ap.error("--rate must be in (0, 10]")
    latest = dt.datetime.now(UTC) - PUBLISH_LAG
    until = a.until or latest.replace(hour=0, minute=0, second=0, microsecond=0)
    if until > latest:
        ap.error(f"--until {until.date()} is not yet fully published (must be <= now - {PUBLISH_LAG})")
    since = {1: a.since_1 or until - dt.timedelta(days=32), 60: a.since_60, 3600: a.since_3600}
    resolutions = [int(r) for r in a.resolutions.split(",")]
    bad = [r for r in resolutions if r not in since]
    if bad:
        ap.error(f"unsupported resolution(s) {bad}; use 1, 60, 3600")
    plan = [(r, since[r], until) for r in resolutions]
    fetcher = Fetcher(Client(a.base_url, rate=a.rate), a.data_dir, a.log)
    fetcher.log(
        f"start currencies={a.currencies} plan={[(r, s.date().isoformat(), u.date().isoformat()) for r, s, u in plan]}"
    )
    fetcher.run(a.currencies.split(","), plan)
    return 0


if __name__ == "__main__":
    sys.exit(main())

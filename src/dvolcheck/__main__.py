"""Command line: `dvolcheck fetch-dvol` and `dvolcheck verify`."""

from __future__ import annotations

import argparse
import datetime as dt
import sys
from pathlib import Path

from .deribit_rest import BASE_URL, Client
from .dvol import Fetcher, verify

UTC = dt.timezone.utc


def _date(s: str) -> dt.datetime:
    return dt.datetime.fromisoformat(s).replace(tzinfo=UTC)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="dvolcheck")
    sub = ap.add_subparsers(dest="cmd", required=True)
    f = sub.add_parser("fetch-dvol", help="fetch published DVOL history (resumable)")
    f.add_argument("--currencies", default="BTC,ETH")
    f.add_argument("--resolutions", default="1,60,3600")
    f.add_argument("--until", type=_date, help="UTC date, exclusive (default: start of today UTC)")
    f.add_argument("--since-1", type=_date, help="first day at 1 s (default: until - 32 days)")
    f.add_argument("--since-60", type=_date, default=_date("2026-03-01"))
    f.add_argument("--since-3600", type=_date, default=_date("2021-03-01"))
    f.add_argument("--rate", type=float, default=8.0, help="requests per second, all threads (max 10)")
    f.add_argument("--data-dir", type=Path, default=Path("data"))
    f.add_argument("--log", type=Path, default=Path("tmp/fetch-dvol.log"))
    f.add_argument("--base-url", default=BASE_URL)
    v = sub.add_parser("verify", help="check data/raw against data/MANIFEST.json")
    v.add_argument("--data-dir", type=Path, default=Path("data"))
    a = ap.parse_args(argv)

    if a.cmd == "verify":
        problems = verify(a.data_dir)
        for p in problems:
            print(p)
        print("verify: OK" if not problems else f"verify: {len(problems)} problem(s)")
        return 1 if problems else 0

    if not 0 < a.rate <= 10:
        ap.error("--rate must be in (0, 10]")
    until = a.until or dt.datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    since = {1: a.since_1 or until - dt.timedelta(days=32), 60: a.since_60, 3600: a.since_3600}
    resolutions = [int(r) for r in a.resolutions.split(",")]
    bad = [r for r in resolutions if r not in since]
    if bad:
        ap.error(f"unsupported resolution(s) {bad}; use 1, 60, 3600")
    plan = [(r, since[r], until) for r in resolutions]
    fetcher = Fetcher(Client(a.base_url, rate=a.rate), a.data_dir, a.log)
    fetcher.log(f"start currencies={a.currencies} plan={[(r, s.date().isoformat(), u.date().isoformat()) for r, s, u in plan]}")
    fetcher.run(a.currencies.split(","), plan)
    return 0


if __name__ == "__main__":
    sys.exit(main())

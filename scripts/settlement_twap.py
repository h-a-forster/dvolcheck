"""TWAPs of published 1 s BTC DVOL over the 2026-10-28 settlement hour (results/settlement-2026-10-28.md).

Run from the repo root: python scripts/settlement_twap.py (needs data/raw/BTC/r1/2026-10-28.csv.gz).
"""

import csv
import datetime as dt
import gzip
import statistics as st

UTC = dt.timezone.utc
DELIVERY = 37.297
rows = {}
with gzip.open("data/raw/BTC/r1/2026-10-28.csv.gz", "rt") as f:
    for x in csv.reader(f):
        if x[0].isdigit():
            rows[int(x[0])] = float(x[4])  # close (open = close at 1 s)
t0 = int(dt.datetime(2026, 10, 28, 7, tzinfo=UTC).timestamp() * 1000)
t1 = t0 + 3600_000


def skip_missing(start, stop, step):
    vals = [rows[t] for t in range(start, stop, step * 1000) if t in rows]
    return st.fmean(vals), len(vals)


def forward_filled(start, stop):
    last = rows[max(k for k in rows if k < start)]
    vals = []
    for t in range(start, stop, 1000):
        last = rows.get(t, last)
        vals.append(last)
    return st.fmean(vals), len(vals)


rules = {
    "1 s, [07:00:00, 08:00:00), skip missing": skip_missing(t0, t1, 1),
    "1 s, [07:00:00, 08:00:00), forward-fill missing": forward_filled(t0, t1),
    "1 s, (07:00:00, 08:00:00], skip missing": skip_missing(t0 + 1000, t1 + 1000, 1),
    "4 s from 07:00:00, [07:00, 08:00), skip missing": skip_missing(t0, t1, 4),
    "4 s from 07:00:04, (07:00, 08:00], skip missing": skip_missing(t0 + 4000, t1 + 1000, 4),
}
missing = [dt.datetime.fromtimestamp(t / 1000, UTC).strftime("%H:%M:%S") for t in range(t0, t1, 1000) if t not in rows]
print("missing in [07:00, 08:00):", missing)
for name, (m, n) in rules.items():
    print(f"| {name} | {n} | {m:.6f} | {m - DELIVERY:+.6f} |")

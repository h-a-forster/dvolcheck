# dvolcheck

An independent, tested re-implementation of Deribit's published DVOL recipe, to measure how far it is
from the published index, including the 07:00-08:00 UTC window that DVOL futures settle on.
Status: work in progress. Written so far: the published-DVOL fetch (`fetch-dvol`, `verify`), a live
recorder for settlement windows (`record-live`), the recipe as exact pure functions
(`src/dvolcheck/recipe.py`, tested against the methodology page's worked example), Black-76 prices and deltas
(`black.py`), DVOL.Raw from a snapshot of option books under a config file (`book.py`,
[configs/recipe_v2023.toml](configs/recipe_v2023.toml)) and one settlement check
([results/settlement-2026-10-28.md](results/settlement-2026-10-28.md)). Not written yet: replaying the recipe
on recorded quotes and the tracking-error report.

## Run

Python 3.13 via [uv](https://docs.astral.sh/uv/).

```bash
uv run --python 3.13 pytest -q                 # tests (no network)
uv run --python 3.13 dvolcheck fetch-dvol       # published DVOL, BTC+ETH, 1 s / 60 s / 3600 s
uv run --python 3.13 dvolcheck verify           # data/raw against data/MANIFEST.json
```

`fetch-dvol` uses Deribit's public `get_volatility_index_data` (no key), at most 10 requests/s,
and is resumable: rerun the same command after an interruption. Files land in
`data/raw/<CUR>/r<res>/<period>.csv.gz` (not committed); `data/MANIFEST.json` (committed) lists
each file's SHA-256, row count, expected row count, first/last timestamp and fetch time; `rows` below
`expected_rows` marks a short period (missing seconds, a publication outage, or history that had already
expired), and `truncated: true` marks one with rows missing at its start or end (expired history, or the
series beginning mid-period). Periods that ended less than an hour ago are refused, so a period is never
frozen before Deribit has published all of it. Deribit keeps 1 s DVOL for only about 30 days, so rerun
`fetch-dvol` every few weeks to extend the 1 s record. Progress log: `tmp/fetch-dvol.log`. See `dvolcheck fetch-dvol --help` for the date range options.

`dvolcheck record-live --start 2026-11-25T06:55 --end 2026-11-25T08:05 --out data/live/2026-11-25` records,
once a second per stream, the published 1 s DVOL (BTC, ETH) and the best bid/ask, mark and mark IV of every
option expiring within 70 days (public REST, no key). Each poll is one JSON line appended to
`<out>/<stream>.ndjson`; failed polls back off and retry; progress goes to `<out>/record-live.log`.
It exits non-zero if a stream dies. A restart is safe (it appends and resumes at the current time), so run
it under a supervisor that restarts it on failure, e.g. a systemd service with `Restart=on-failure`.

## License

MIT

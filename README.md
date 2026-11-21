# dvolcheck

An independent, tested re-implementation of Deribit's published DVOL recipe, to measure how far it is
from the published index, including the 07:00-08:00 UTC window that DVOL futures settle on.
Design brief: `proj_ideas/research/dvolcheck-brief.md` in the owner's projects folder.

Status: project skeleton plus the published-DVOL fetch. The recipe, replay and report are not written yet.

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
each file's SHA-256, row count, first/last timestamp and fetch time. Progress log: `tmp/fetch-dvol.log`.
See `dvolcheck fetch-dvol --help` for the date range options.

`dvolcheck record-live --start 2026-11-25T06:55 --end 2026-11-25T08:05 --out data/live/2026-11-25` records,
once a second per stream, the published 1 s DVOL (BTC, ETH) and the best bid/ask, mark and mark IV of every
option expiring within 70 days (public REST, no key). Each poll is one JSON line appended to
`<out>/<stream>.ndjson`; failed polls back off and retry; progress goes to `<out>/record-live.log`.

## License

MIT

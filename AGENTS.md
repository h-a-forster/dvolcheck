# AGENTS.md

## Verify
- `uv run --python 3.13 pytest -q` (stub HTTP server, never the network).
- `uv run --python 3.13 dvolcheck verify` exits non-zero if any file in `data/raw/` differs from `data/MANIFEST.json` (or `data/funding/` differs from `data/FUNDING_MANIFEST.json`).
- `uvx ruff check src tests scripts` and `uvx ruff format --check src tests scripts`.

## Invariants
- `data/MANIFEST.json` is the fetch state: a period listed there is done (file null = Deribit had no rows). Only whole
  periods ending before `--until` (default start of today UTC) and at least `PUBLISH_LAG` (1 h) ago are fetched, so
  finished files never change. `truncated` marks rows missing at a period edge; such a period stays done (expired history cannot be refetched).
- Never commit market data (`data/raw/`, `data/funding/`, `data/live/`, `cache/`); commit only metadata such as `data/MANIFEST.json` and `data/FUNDING_MANIFEST.json`. Tardis data is for internal research only.
- Deribit politeness: at most 10 requests/s in total, generic User-Agent `dvolcheck/0.1`, backoff on 429/5xx, other 4xx fail loudly.
  The limiter is per process: `fetch-dvol` and `record-live` running at once from one IP must split the 10/s via `--rate`.
- `recipe.py`, `black.py`, `book.py`, and `funding.py` are number-generic: Fractions in give the exact reference path, so keep floats (and `int / int`) out of it; int strikes are coerced to Fraction in `widths`, and int prices/rates are coerced to Fraction in `funding.py`. Tick sizes stay exact on the float path too, and config decimals are TOML strings. `tests/test_book.py` checks the float path against the exact one to 1e-10, and `tests/test_funding.py` checks exact/float parity to 1e-12+.

## Traps
- Deribit keeps 1 s DVOL for only about 30 days and 60 s for about 185 days (measured 2026-11-21: oldest 1 s row 2026-10-21 02:08:33 UTC, oldest 60 s row 2026-05-19 03:09 UTC; 3600 s goes back to launch, 2021-03-24).
  Lost days cannot be refetched; rerun `fetch-dvol` at least every few weeks to keep extending the 1 s record.
- `get_volatility_index_data` returns at most 1000 rows, the latest ones before `end_timestamp`, and pages backwards via
  `continuation`. The fetcher asks for windows of <= 1000 points so one call per window suffices.
- The series has gaps (missing seconds); do not assume 86400 rows a day. Compare `rows` with `expected_rows` in the manifest.
  Known outages: 2026-11-27 lacks ~28 min from 09:01 UTC, 2026-11-20 ~100 min from 19:28 UTC, 2026-11-10 ~32 min from 09:01 (BTC and ETH); refetches 1 h and
  11 days after the day returned identical files, so gaps are treated as final and 1 s days are fetched the next day.
- Live, the newest 1 s row lags the clock by about 9 s (measured 2026-11-21), so `record-live` re-asks for the last 60 s each poll.
- Published DVOL is rounded to 0.01 since 2025: a quantisation floor of ±0.005 vol points.
- 2026-10-28 (delivery 37.297) and 2026-11-25 (delivery 53.7496) are DVOL futures settlement days; 1 s data is in `data/raw/BTC/r1/{2026-10-28,2026-11-25}.csv.gz` and the 2026-11-25 live REST capture is in `data/live/2026-11-25/`.
- `public/get_funding_rate_history` returns at most 744 hourly rows (31 days) per request; `fetch-funding` batches in <= 30-day chunks and stores immutable daily gzipped CSVs under `data/funding/` tracked by `data/FUNDING_MANIFEST.json`.
- Perpetual `public/ticker.current_funding` is quantized asymmetrically: `1e-8` (0.0001 bps) on `BTC-PERPETUAL` vs. `1e-6` (0.01 bps) on `ETH-PERPETUAL`.

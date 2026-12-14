# dvolcheck

**Independent, exact-arithmetic re-implementation and empirical audit of Deribit's DVOL index — tracking published 1 s ETH DVOL to 0.0029 vol pts MAE (99.7% within ±0.01) and BTC DVOL to 0.0080 MAE across the 2026-11-25 futures settlement window.**

Zero runtime dependencies (Python 3.13 stdlib only). Core pricing, index, and perpetual funding steps (`recipe.py`, `black.py`, `book.py`, `funding.py`) are number-generic: `fractions.Fraction` runs the exact reference path (agreeing with the fast `float` path to ≤ 1.4 × 10⁻¹⁴ vol points on live DVOL chains and ≤ 1.9 × 10⁻¹⁶ on perpetual funding rates).

## Headline Empirical Results (2026-11-25 Settlement Window, 07:00–08:00 UTC)

Full analysis, tables, microstructure forensics, and 53-day 1 s feed diagnostics are in **[REPORT.md](REPORT.md)** (machine-readable summary in [`results/nov25_summary.json`](results/nov25_summary.json)).

| Asset | Recipe Variant | $n$ | Published Mean | Reconstructed Mean | Bias | MAE | RMSE | Max \|Err\| | Within ±0.01 |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|
| **ETH** | `v2023` + server time (`EMA(a, 240)`) | 3,598 | 66.6868 | 66.6880 | +0.0012 | **0.0029** | **0.0035** | 0.0143 | **99.7%** |
| **BTC** | `v2023` + server time (`EMA(a, 240)`) | 3,594 | 53.7507 | 53.7494 | −0.0014 | **0.0080** | **0.0113** | 0.0342 | **71.6%** |
| *BTC* | *Quiet windows (`07:00–07:20`, `07:50–08:00`)* | 1,798 | — | — | −0.0003 | *0.0034* | *0.0042* | *0.0143* | *98.6%* |
| *BTC* | *Un-smoothed `DVOL.Raw` (no EMA)* | 3,594 | 53.7502 | 53.7842 | +0.0340 | 0.0493 | 0.0748 | 0.3928 | 18.3% |
| *BTC* | *Mark-price only `EMA(240)`* | 3,594 | 53.7502 | 53.7140 | −0.0363 | 0.0492 | 0.0572 | 0.1312 | 9.2% |
| *ETH* | *Mark-price only `EMA(240)`* | 3,596 | 66.6866 | 66.7778 | +0.0912 | 0.0912 | 0.0944 | 0.1361 | 1.5% |

- **Settlement delivery check:** On 2026-11-25 (official BTC futures delivery **53.7496**), reconstructed `EMA(a, 240)` TWAP lands at **53.7494** (−0.0002 vs. delivery) and published 1 s TWAP at **53.7502** (+0.0006), whereas unsmoothed `DVOL.Raw` sits +0.0346 too high — confirming futures settle on the EMA-smoothed index. See also [`results/settlement-2026-10-28.md`](results/settlement-2026-10-28.md) and [`results/settlement-2026-11-25.md`](results/settlement-2026-11-25.md).
- **Methodology switches resolved:** Recursive EMA with $\alpha = 2 / (240 + 1)$ at 1 s cadence (`form="a"`) produces a sharp RMSE minimum at `N = 240`, ruling out 240-point finite windows (`form="b"`, 1.8–6× worse) and $\alpha = 1/240$ (`form="c"`, 4.4–14.5× worse). Standard Black-76 forward delta at $|\Delta| \ge 0.05$ and Step 5 put-call parity forward both beat alternatives.
- **53-day 1 s feed audit (9.1M rows, 2026-10-21 to 2026-12-12):** 100% of values lie on the 0.01 grid; normal days drop a median of 97–98 single seconds (~1 every 15.5 min); three synchronized BTC+ETH outages lasted 27.8–100.0 min; 08:00 UTC expiry rolls never jumped by more than ±0.01 vol points.

![Settlement-Window Rebuild (BTC & ETH)](results/figures/fig1_settlement_window_rebuild.png)

![EMA Identification and Ablations](results/figures/fig2_ema_and_ablation.png)

## B6 Perpetual Funding-Rate Audit (60-Day BTC-PERPETUAL & ETH-PERPETUAL)

Full tables, inverse-perpetual conservation proof, and 1-minute smoothing diagnostics are in **[REPORT.md §7](REPORT.md#7-b6-perpetual-funding-rate-rebuild--residual-forensics-60-day-btc--eth-audit)** ([`results/funding_audit_summary.json`](results/funding_audit_summary.json)):

| Instrument (60d, $n = 1{,}432$–$1{,}433$ h) | Exact Inverse 8h Conservation MAE | Exact (< 10⁻¹⁵) | Naive Sum MAE | Hourly 8h Rebuild MAE | 1h Deadband Recall | 24h 1m Basis-EMA MAE | Live Ticker Grid |
|---|---:|---:|---:|---:|---:|---:|---|
| **BTC-PERPETUAL** (cap ±50 bps) | **6.06 × 10⁻⁹** (193× vs naive) | **80.8%** | 1.17 × 10⁻⁶ | **0.273 bps** ($r=0.880$) | **93.6%** (337/360) | **0.216 bps** (−45%) | `1e-8` (max 4.0e-9) |
| **ETH-PERPETUAL** (cap ±100 bps) | **6.72 × 10⁻⁹** (62× vs naive) | **81.5%** | 4.17 × 10⁻⁷ | **0.345 bps** ($r=0.486$) | **87.7%** (371/423) | **0.139 bps** (−45%) | `1e-6` (max 2.3e-7) |

- **Exact inverse-perpetual conservation law:** Rebuilding `interest_8h` via $I_{i-8}\sum_{k=i-7}^{i} \text{interest\_1h}_k / I_{k-1}$ matches Deribit to `< 10⁻¹⁵` on 81% of hours (193×/62× better than naive summation), and its single largest residual on both assets (`2026-11-21T05:00Z`) echoes the `2026-11-20` 100-minute platform outage seen in the DVOL 1 s feed.
- **Undocumented asymmetric quantization:** Live `public/ticker.current_funding` rounds to `1e-8` (0.0001 bps) on `BTC-PERPETUAL` vs. `1e-6` (0.01 bps) on `ETH-PERPETUAL`.

![Perpetual Funding Rate Rebuild & Residual Forensics](results/figures/funding_rebuild_audit.png)

## Honest Caveats

- **Top-of-book L1 proxy vs. L2 depth:** `record-live` polls `get_book_summary_by_currency` (best bid/ask, mark, mark IV, forward; no resting sizes or trade tape). While ETH tracked at the 0.01 rounding floor all hour, a 30-minute BTC episode (07:20–07:50 UTC, max residual ±0.034) traces to thin (< 2 BTC) top-of-book orders on wide-spaced put wings (`45000 P`, `50000 P`, $\Delta K = 3{,}500\text{--}5{,}000$) where top-of-book mid temporarily deviated from Deribit's 2-BTC depth VWAP.
- **Single live settlement day:** Live option quotes cover one 70-minute settlement window (2026-11-25); stressed markets exercising `is_wide` and trade-VWAP fallbacks are not yet tested.
- **Quantization floor on delivery TWAP:** Published 1 s DVOL is rounded to 0.01 (±0.005), so sub-0.001 delivery gaps cannot separate 1 s from 4 s settlement sampling.

## Quick Start

Python 3.13 via [uv](https://docs.astral.sh/uv/):

```bash
uv run --python 3.13 pytest -q                                       # unit & exact-path tests (no network)
uv run --python 3.13 dvolcheck verify                                # verify DVOL & funding manifests
uv run --python 3.13 dvolcheck fetch-dvol                            # fetch published DVOL (BTC+ETH, 1s/60s/3600s)
uv run --python 3.13 dvolcheck fetch-funding --days 60               # fetch 60d BTC/ETH perpetual funding & candles
uv run --python 3.13 dvolcheck audit-funding --out-json results/funding_audit_summary.json
uv run --python 3.13 dvolcheck replay \
  --options data/live/2026-11-25/options-BTC.ndjson \
  --published data/raw/BTC/r1/2026-11-25.csv.gz \
  --start 2026-11-25T07:00 --end 2026-11-25T08:00 \
  --server-time --seed-from-published
```

Reproduce the full report tables and figures from captured data:

```bash
uv run --python 3.13 python scripts/analyze_settlement_2026_11_25.py
uv run --python 3.13 --no-build --with matplotlib python scripts/make_figures.py
uv run --python 3.13 --no-build --with matplotlib python scripts/make_funding_figure.py
```

### Data collection notes

- `fetch-dvol` uses Deribit's public `get_volatility_index_data` (no key, ≤ 10 req/s, resumable). Files land in `data/raw/<CUR>/r<res>/<period>.csv.gz` (gitignored); `data/MANIFEST.json` (committed) tracks SHA-256, `rows`, `expected_rows`, timestamps, and `truncated` flags. Deribit retains 1 s DVOL for only ~30 days, so rerun `fetch-dvol` every few weeks.
- `record-live` appends 1 Hz public REST polls (`dvol-<CUR>.ndjson`, `options-<CUR>.ndjson`) with backoff and recovery; safe to run under a supervisor (`Restart=on-failure`).

## Repository Layout

- `src/dvolcheck/recipe.py` — Pure, number-generic DVOL steps 1–10 with `A1`–`A5` switches
- `src/dvolcheck/black.py` — Number-generic Black-76 prices and deltas (exact inverse put-call parity on `Fraction`)
- `src/dvolcheck/book.py` — Snapshot assembly under `configs/recipe_v2023.toml`
- `src/dvolcheck/replay.py` — Live NDJSON replay, exact/float verification, tracking-error and settlement-TWAP stats
- `src/dvolcheck/funding.py` — Number-generic Deribit perpetual funding formula, inverse-accumulator conservation, resumable fetcher, and residual forensics
- `src/dvolcheck/dvol.py`, `live.py`, `deribit_rest.py` — Resumable history fetcher, manifest verifier, live recorder
- `REPORT.md`, `results/nov25_summary.json`, `results/funding_audit_summary.json`, `results/figures/` — Empirical findings, derived tables, and figures

## License

MIT

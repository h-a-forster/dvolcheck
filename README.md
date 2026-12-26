# dvolcheck

**In plain English:** Deribit (the largest crypto options exchange) publishes a live "fear gauge" called **DVOL** — similar to Wall Street's VIX — along with perpetual futures funding rates and option risk sensitivities (Greeks). Those official numbers settle real futures contracts and determine what traders pay every hour, yet small ambiguities in exchange docs (exact smoothing weights, how deep into the order book prices are sampled, or which option-delta formula filters strikes) can shift the result.

`dvolcheck` rebuilds Deribit's official DVOL index, funding rates, and option Greeks from scratch from raw public order books using exact rational arithmetic and zero external dependencies:
- **Reproduces live DVOL to 2 decimal places:** Tracks 1-second ETH DVOL to **0.0029 points** (99.7% within ±0.01) and BTC futures settlement delivery within **0.0002 points** (`53.7494` vs. `53.7496`).
- **Verifies funding & catches hidden quirks:** Proves an exact inverse-perpetual funding conservation law to 15+ decimal places across 60 days and uncovers undocumented 100× rounding differences between BTC and ETH tickers.
- **Resolves delta & order-book depth rules:** Proves all 294 live option Greeks match standard Black-76 (showing the coin-margined alternative shifts ETH DVOL by **+1.40 points**), and shows that sampling 2-BTC order-book depth cuts live BTC reconstruction error in half (**−52.2%**).

<details>
<summary>Key terms (plain English)</summary>

- **DVOL:** Deribit's 30-day implied volatility index for Bitcoin and Ethereum — a crypto equivalent of the S&P 500 VIX ("fear gauge").
- **Implied volatility (IV):** How much future price movement is baked into current option prices, expressed as an annualized percentage.
- **Option Delta (Δ) & Greeks:** Sensitivities measuring how an option's price reacts to underlying price moves (Delta/Gamma), volatility changes (Vega), or time decay (Theta).
- **Coin-margined (inverse) option:** A crypto option quoted and settled in BTC or ETH rather than USD, which changes the effective hedge ratio ("premium-adjusted delta").
- **Perpetual funding rate:** Periodic payments between long and short perpetual-futures traders that keep the futures price anchored to spot.
- **L1 vs. L2 order book:** L1 shows only the single best buy and sell price; L2 shows multiple price levels and how much size is resting at each level.
- **EMA / TWAP:** Exponential Moving Average (gives more weight to recent seconds) and Time-Weighted Average Price (the average over a settlement window).

</details>

---

## Technical Overview

**Independent, exact-arithmetic re-implementation and empirical audit of Deribit's DVOL index — tracking published 1 s ETH DVOL to 0.0029 vol pts MAE (99.7% within ±0.01) and BTC DVOL to 0.0080 MAE across the 2026-11-25 futures settlement window.**

Zero runtime dependencies (Python 3.13 stdlib only, including a zero-dependency RFC 6455 WebSocket client). Core pricing, index, perpetual funding, and option Greeks steps (`recipe.py`, `black.py`, `book.py`, `funding.py`, `greeks.py`) are number-generic: `fractions.Fraction` runs the exact reference path (agreeing with the fast `float` path to ≤ 1.4 × 10⁻¹⁴ vol points on live L1/L2 DVOL chains, ≤ 1.9 × 10⁻¹⁶ on perpetual funding rates, and ≤ 2.2 × 10⁻¹⁶ on option deltas).

## Headline Empirical Results (2026-11-25 Settlement Window, 07:00–08:00 UTC)

Full analysis, tables, microstructure forensics, and 65-day 1 s feed diagnostics are in **[REPORT.md](REPORT.md)** and **[results/REPORT.md](results/REPORT.md)** (machine-readable summary in [`results/nov25_summary.json`](results/nov25_summary.json)).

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
- **65-day 1 s feed audit (11.18M rows, 2026-10-21 to 2026-12-24):** 100% of values lie on the 0.01 grid; normal days drop a median of 96–97 single seconds (~1 every 15.5 min); four synchronized BTC+ETH outages lasted 27.8–100.0 min (including a recurring `09:01 UTC` maintenance window on Nov 10, Nov 27, and Dec 15); 08:00 UTC expiry rolls never jumped by more than ±0.01 vol points.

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

## Coin-Margined Greeks & WebSocket L2 Depth Audits (2026-12-18)

Full tables, proofs, and microstructure diagnostics are in **[REPORT.md §8–§9](REPORT.md#8-coin-margined-greeks--delta-ge-005-dvol-cutoff-audit)** ([`results/greeks_audit_summary.json`](results/greeks_audit_summary.json), [`results/l2_audit_summary.json`](results/l2_audit_summary.json)):

- **Coin-margined Greeks vs. Deribit `public/ticker.greeks` (`n = 294` live BTC/ETH options):** **294/294 (100%)** match undiscounted Black-76 (`365.0` d/yr, beating `365.25` by 8–17×) within the 0.01% `mark_iv` rounding floor (`delta` MAE `5.8–6.2 × 10⁻⁶`, `gamma` `2.7 × 10⁻⁹`–`2.0 × 10⁻⁸`, `vega` `3.2 × 10⁻⁵`–`1.1 × 10⁻³`, `theta` `6.5 × 10⁻⁵`–`1.7 × 10⁻³`), and `greeks.rho` is spot Black-Scholes ($r=0$) `rho` (70,000× closer than Black-76 `rho`). True coin-margined delta ($\Delta_{\text{PA}} = \Delta_{\text{B76}} - V_{\text{coin}} = \pm\frac{K}{F}N(\pm d_2)$) shrinks call $|\Delta|$ but **expands** put $|\Delta|$: applying it to the $|\Delta| \ge 0.05$ cutoff inflates live ETH DVOL by **+1.396 vol points** (adding `far: 850-P`) and degrades 2026-11-25 BTC RMSE **4.8×** (`0.0537` vs. `0.0113`), proving DVOL uses Black-76 forward delta.
- **Live WebSocket L2 orderbook depth & thin-book wing audit (6-min capture, 274 channels, 70,181 book snapshots, 249 trades, 0 reconnects, 100% kept-strike coverage):** Replacing L1 top-of-book with live 2-BTC L2 depth VWAP cuts BTC `EMA(a, 240)` RMSE by **54.4%** vs. REST L1 (`0.00648 → 0.00296`; **52.2%** vs. clock-matched WS L1 `0.00619 → 0.00296`, `MAE = 0.00249` right at the `0.00250` / `0.00289` 0.01-rounding floor, **100.0% within ±0.01**), shrinks bias **15–16×** (`−0.00515` / `−0.00551 → −0.00034`), and confirms Deribit's documented `DepthVolume = 2 BTC` sharply against `1` and `5 BTC`. Single wide-spaced BTC put wings (`33000-P` $\Delta K = 2{,}500$) generated `|L2 − L1|` spikes up to `0.01015` vol points; `A2` (`tick` vs. `tick_steps`) separated on 4 deep-OTM ETH quotes `< 0.005` coin while coinciding (`0.00000` diff) on kept strikes at 67–74% IV.

![Coin-Margined Greeks & Delta-Cutoff Audit](results/figures/fig5_greeks_and_delta_cutoff.png)

![Live WebSocket L2 Depth & Thin-Book Wing Audit](results/figures/fig6_l2_depth_and_wing_audit.png)

## Honest Caveats

- **`A2` (`tick` vs. `tick_steps`) on kept strikes:** Live L2 depth eliminated BTC's L1 thin-book bias (`RMSE 0.00648 → 0.00296`), and `A2` differed on 4 deep-OTM ETH quotes `< 0.005` coin, but elevated 67–74% IV on 2026-12-18 kept all $|\Delta| \ge 0.05$ strikes above `0.005` coin; testing `A2` on kept strikes requires a lower-IV (< 45%) or short near-expiry (< 10 d) L2 capture.
- **Stressed-market fallbacks:** Both live captures occurred in orderly markets where kept strikes rarely triggered `is_wide`; stressed markets exercising trade-VWAP and `past_mark` fallbacks on liquid strikes remain open.
- **Quantization floor on delivery TWAP:** Published 1 s DVOL is rounded to 0.01 (±0.005), so sub-0.001 delivery gaps cannot separate 1 s from 4 s settlement sampling.

## Quick Start

Python 3.13 via [uv](https://docs.astral.sh/uv/):

```bash
uv run --python 3.13 pytest -q                                       # unit & exact-path tests (no network)
uv run --python 3.13 dvolcheck verify                                # verify DVOL & funding manifests
uv run --python 3.13 dvolcheck fetch-dvol                            # fetch published DVOL (BTC+ETH, 1s/60s/3600s)
uv run --python 3.13 dvolcheck fetch-funding --days 60               # fetch 60d BTC/ETH perpetual funding & candles
uv run --python 3.13 dvolcheck audit-funding --out-json results/funding_audit_summary.json
uv run --python 3.13 dvolcheck audit-greeks --save-snapshot data/live/2026-12-18/greeks-snapshot.json \
  --out-json results/greeks_audit_summary.json
uv run --python 3.13 dvolcheck record-l2 --duration 360 --out data/live/2026-12-18-l2
uv run --python 3.13 dvolcheck audit-l2 --capture-dir data/live/2026-12-18-l2 --out-json results/l2_audit_summary.json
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
uv run --python 3.13 --no-build --with matplotlib python scripts/make_greeks_figure.py
uv run --python 3.13 --no-build --with matplotlib python scripts/make_l2_figure.py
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
- `src/dvolcheck/greeks.py` — Number-generic Black-76 & coin-margined Greeks, live `public/ticker.greeks` verifier, and $|\Delta| \ge 0.05$ cutoff auditor
- `src/dvolcheck/l2.py` — Zero-dependency RFC 6455 WebSocket L2 orderbook/trade recorder (with `live.py` NDJSON hardening & `.ndjson.gz` support) and L1-vs-L2 wing auditor
- `src/dvolcheck/dvol.py`, `live.py`, `deribit_rest.py` — Resumable history fetcher, manifest verifier, live REST recorder
- `REPORT.md`, `results/REPORT.md`, `results/*_summary.json`, `results/figures/` — Empirical findings, Milestone 1 tracking-error report, derived tables, and 300 DPI figures

## License

MIT

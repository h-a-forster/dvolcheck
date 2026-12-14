# Empirical Audit & Settlement-Window Rebuild of Deribit DVOL

**Date of live capture:** 2026-11-25, 06:55:00–08:05:00 UTC (BTC DVOL futures settlement window: 07:00:00–08:00:00 UTC; official BTC delivery price: **53.7496**).  
**Historical 1 s record:** 2026-10-21 to 2026-12-12 (53 days, 9,113,140 rows across BTC and ETH; includes both 2026-10-28 and 2026-11-25 settlements).  
**Config & code:** [`configs/recipe_v2023.toml`](configs/recipe_v2023.toml), [`src/dvolcheck/recipe.py`](src/dvolcheck/recipe.py), [`src/dvolcheck/book.py`](src/dvolcheck/book.py), [`src/dvolcheck/replay.py`](src/dvolcheck/replay.py).  
**Machine-readable tables:** [`results/nov25_summary.json`](results/nov25_summary.json).

---

## Executive Summary

An independent, stdlib-only re-implementation of Deribit's published DVOL recipe tracks Deribit's published 1 s index across the entire 2026-11-25 07:00–08:00 UTC settlement window to within **0.0029 vol points MAE on ETH** (0.0035 RMSE; **99.7% of seconds within ±0.01 vol points**) and **0.0080 vol points MAE on BTC** (0.0113 RMSE; **71.6% within ±0.01 vol points**, and **0.0027–0.0039 MAE** outside a 30-minute thin-book episode). On BTC, the reconstructed settlement-hour TWAP is **53.7494** (server-time aligned) vs. **53.7502** published 1 s TWAP and **53.7496** official Deribit futures delivery price (**−0.0002 vol points** from delivery).

Because Deribit rounds published DVOL to **0.01 vol points** (an irreducible quantization floor of ±0.005, theoretical MAE 0.0025 and RMSE 0.00289), the non-quantization residual on ETH is approximately $\sqrt{0.00352^2 - 0.00289^2} \approx 0.0020$ vol points — **3 parts in 100,000** of the ~66.69 index.

| Asset | Alignment | $n$ | Published Mean | Reconstructed Mean | Bias | SD | MAE | RMSE | P95 | Max \|Err\| | Within ±0.01 | Within ±0.02 |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| **ETH** | `t_server` (`creation_timestamp`) | 3,598 | 66.6868 | 66.6880 | +0.0012 | 0.0033 | **0.0029** | **0.0035** | 0.0066 | 0.0143 | **99.7%** | **100.0%** |
| **ETH** | `t_req` (client poll time) | 3,596 | 66.6866 | 66.6877 | +0.0010 | 0.0037 | 0.0031 | 0.0038 | 0.0073 | 0.0143 | 98.7% | 100.0% |
| **BTC** | `t_server` (`creation_timestamp`) | 3,594 | 53.7507 | 53.7494 | −0.0014 | 0.0112 | **0.0080** | **0.0113** | 0.0255 | 0.0342 | **71.6%** | **88.9%** |
| **BTC** | `t_req` (client poll time) | 3,594 | 53.7502 | 53.7485 | −0.0018 | 0.0115 | 0.0082 | 0.0116 | 0.0265 | 0.0342 | 70.9% | 87.8% |
| *BTC* | *Un-smoothed `DVOL.Raw` (`t_req`)* | 3,594 | 53.7502 | 53.7842 | +0.0340 | 0.0667 | 0.0493 | 0.0748 | 0.1430 | 0.3928 | 18.3% | 32.6% |
| *BTC* | *Mark-price only EMA(240)* | 3,594 | 53.7502 | 53.7140 | −0.0363 | 0.0442 | 0.0492 | 0.0572 | 0.1091 | 0.1312 | 9.2% | 18.1% |
| *ETH* | *Mark-price only EMA(240)* | 3,596 | 66.6866 | 66.7778 | +0.0912 | 0.0243 | 0.0912 | 0.0944 | 0.1258 | 0.1361 | 1.5% | 2.2% |

![Reconstructed vs Published 1 s DVOL over the 2026-11-25 Settlement Window](results/figures/fig1_settlement_window_rebuild.png)

---

## 1. Live Capture & Exact Reference Cross-Check

### Capture completeness
On 2026-11-25, `dvolcheck record-live` polled Deribit's public REST API at 1 Hz from 06:55:00 to 08:05:00 UTC (70 minutes, 4,200 option polls per currency, zero poll errors):
- **Options stream (`public/get_book_summary_by_currency`):** top-of-book `bid_price`, `ask_price`, `mark_price`, `mark_iv`, `underlying_price`, and server `creation_timestamp` for all options expiring within 70 days.
- **Published 1 s DVOL (`public/get_volatility_index_data`):** 3,594 rows for BTC and 3,596 rows for ETH inside `[07:00:00, 08:00:00)` UTC, with **0 value differences** against the settled historical files (`data/raw/{BTC,ETH}/r1/2026-11-25.csv.gz`).
- **REST cache latency:** `t_req_ms - median(creation_timestamp)` has a median of **+1.43 s** on BTC and **+1.41 s** on ETH (`min ~0 s, max ~2.45 s`). Aligning snapshots by Deribit's own `creation_timestamp` (`t_server`) removes this ~1.4 s polling lag with zero free parameters and lowers RMSE on both assets (ETH: 0.00381 → 0.00352; BTC: 0.01159 → 0.01127).
- **Expiry geometry:** During 06:55–08:00 UTC, the near expiry is `11DEC26` (16 days) and the far expiry is `25DEC26` (30 days + 0–65 minutes). As `25DEC26` approaches 30.000 days at 08:00:00 UTC, its variance-interpolation weight approaches 100%. At **08:00:00 UTC**, `25DEC26` crosses the 30-day boundary and rolls to near, while `29JAN27` (65 days) enters as far.

### Exact `Fraction` vs. `float` arithmetic verification
To confirm that numerical floating-point error is negligible on real market snapshots (not only synthetic chains), five live snapshots per currency (07:00, 07:15, 07:30, 07:45, 08:00 UTC) were replayed through both the exact `fractions.Fraction` path and the fast `float` path in `dvolcheck.replay.snapshot_dvol_raw`:

| Asset | Snapshots Tested | Cutoff Match | Max \|Exact − Float\| (vol pts) | Near Strikes | Far Strikes |
|---|---:|:---:|---:|---:|---:|
| BTC | 5 (07:00–08:00 UTC, incl. 08:00 roll) | 5 / 5 | **7.11 × 10⁻¹⁵** | 18–19 | 19 (40 at 08:00) |
| ETH | 5 (07:00–08:00 UTC, incl. 08:00 roll) | 5 / 5 | **1.42 × 10⁻¹⁴** | 14–15 | 15 (28 at 08:00) |

---

## 2. Empirical Identification of Recipe Switches (A1–A5)

Deribit's 2023-03-20 methodology page leaves five implementation choices underspecified (`A1`–`A5` in `configs/recipe_v2023.toml`). Replaying the 2026-11-25 capture resolves them empirically as follows:

![EMA Identification and Recipe-Switch Ablations](results/figures/fig2_ema_and_ablation.png)

### A1: EMA form and period — decisively `form="a"`, `period=240` at 1 s cadence
Both BTC and ETH exhibit a sharp V-shaped RMSE minimum at **recursive EMA with $\alpha = 2 / (240 + 1)$ at 1-second updates** (`form="a", period=240`). On server-time-aligned ETH, the global minimum lands directly on `N = 240` (`RMSE = 0.00352`). Both alternative EMA definitions are decisively ruled out:

| EMA Specification | BTC Bias (`t_srv`) | BTC RMSE (`t_srv`) | BTC Max | ETH Bias (`t_srv`) | ETH RMSE (`t_srv`) | ETH Max |
|---|---:|---:|---:|---:|---:|---:|
| `form="a", N=180` ($\alpha = 2/181$) | +0.0074 | 0.0170 | 0.0503 | +0.0065 | 0.0175 | 0.0861 |
| `form="a", N=210` ($\alpha = 2/211$) | +0.0030 | 0.0124 | 0.0366 | +0.0039 | 0.0088 | 0.0429 |
| `form="a", N=235` ($\alpha = 2/236$) | −0.0007 | 0.0112 | 0.0335 | +0.0016 | 0.0037 | 0.0114 |
| **`form="a", N=240` ($\alpha = 2/241$)** | **−0.0014** | **0.0113** | **0.0342** | **+0.0012** | **0.0035** | **0.0143** |
| `form="a", N=245` ($\alpha = 2/246$) | −0.0021 | 0.0115 | 0.0352 | +0.0007 | 0.0039 | 0.0173 |
| `form="a", N=270` ($\alpha = 2/271$) | −0.0057 | 0.0140 | 0.0513 | −0.0015 | 0.0088 | 0.0412 |
| `form="a", N=300` ($\alpha = 2/301$) | −0.0100 | 0.0186 | 0.0681 | −0.0043 | 0.0156 | 0.0712 |
| `form="b", N=240` (240-pt finite window) | +0.0094 | 0.0207 | 0.0647 | +0.0081 | 0.0214 | 0.0946 |
| `form="c", N=240` ($\alpha = 1/240$) | −0.0348 | 0.0497 | 0.1559 | −0.0211 | 0.0511 | 0.1973 |
| `form="c", N=120` ($\alpha = 1/120 \approx 2/241$) | −0.0012 | 0.0112 | 0.0340 | +0.0013 | 0.0035 | 0.0137 |

*Note:* Applying `EMA(a, 240)` to variance before taking the square root yields nearly identical tracking (`RMSE = 0.01157` vs `0.01159` on BTC; `0.00378` vs `0.00381` on ETH) and cannot be separated from EMA on `DVOL.Raw` within 0.01 rounding. Seeding at 06:55:00 UTC with published DVOL vs. unseeded `DVOL.Raw[0]` changes 07:00–08:00 RMSE by `< 0.0001` vol points because $(239/241)^{300} = 0.082$ decays rapidly during the 5-minute pre-settlement warmup.

### Complete recipe-switch and input ablation table (07:00–08:00 UTC, `EMA(a, 240)`)

| Variant | BTC TWAP | BTC Bias | BTC RMSE | BTC Max | ETH TWAP | ETH Bias | ETH RMSE | ETH Max |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| **v2023 + server time (`creation_timestamp`)** | **53.7494** | **−0.0014** | **0.0113** | **0.0342** | **66.6880** | **+0.0012** | **0.0035** | **0.0143** |
| v2023 baseline (`t_req`) | 53.7485 | −0.0018 | 0.0116 | 0.0342 | 66.6877 | +0.0010 | 0.0038 | 0.0143 |
| Price: top-of-book → current mark (no `past_mark`) | 53.7485 | −0.0018 | 0.0116 | 0.0342 | 66.6877 | +0.0010 | 0.0038 | 0.0143 |
| Price: top-of-book unfiltered (no `is_wide`) | 53.7485 | −0.0018 | 0.0116 | 0.0342 | 66.6877 | +0.0010 | 0.0038 | 0.0143 |
| Price: `mark_price` only | 53.7140 | −0.0363 | 0.0572 | 0.1312 | 66.7778 | +0.0912 | 0.0944 | 0.1361 |
| Depth proxy: +1 tick spread widening | 53.7496 | −0.0006 | 0.0117 | 0.0342 | 66.6966 | +0.0100 | 0.0116 | 0.0242 |
| Depth proxy: +2 ticks spread widening | 53.7347 | −0.0156 | 0.0412 | 0.1542 | 66.7549 | +0.0682 | 0.0770 | 0.1313 |
| Forward: `underlying_price` (skip Step 5 parity) | 53.7457 | −0.0046 | 0.0130 | 0.0369 | 66.6897 | +0.0031 | 0.0053 | 0.0141 |
| Delta: Black-76 using parity forward | 53.7474 | −0.0029 | 0.0109 | 0.0349 | 66.6877 | +0.0010 | 0.0038 | 0.0142 |
| Delta: premium-adjusted (inverse) | 53.6993 | −0.0510 | 0.0569 | 0.1020 | 66.6875 | +0.0009 | 0.0038 | 0.0145 |
| A3: `delta_cutoff <= 0.05` (inclusive) | 53.7485 | −0.0018 | 0.0116 | 0.0342 | 66.6877 | +0.0010 | 0.0038 | 0.0143 |
| A3: `delta_cutoff = 0.04` | 54.0370 | +0.2867 | 0.5835 | 1.7894 | 66.8760 | +0.1894 | 0.1895 | 0.2039 |
| A3: `delta_cutoff = 0.06` | 53.6269 | −0.1233 | 0.1270 | 0.1844 | 66.6875 | +0.0009 | 0.0038 | 0.0145 |
| A3: `delta_cutoff = 0.00` (no delta cut) | 58.7053 | +4.9550 | 4.9575 | 5.2495 | 71.1310 | +4.4444 | 4.4460 | 4.6602 |
| A4: `day_count = "minutes"` | 53.7488 | −0.0015 | 0.0115 | 0.0339 | 66.6880 | +0.0014 | 0.0039 | 0.0139 |
| A5: `near_inclusive = false` | 53.7485 | −0.0018 | 0.0116 | 0.0342 | 66.6877 | +0.0010 | 0.0038 | 0.0143 |

Key findings from the ablations:
- **Live orderbook mids vs. mark prices:** Replacing book mids with `mark_price` worsens RMSE by **5× on BTC** (0.0572 vs. 0.0116) and **25× on ETH** (0.0944 vs. 0.0038), directly confirming that published DVOL is driven by live book quotes rather than exchange marks.
- **Step 5 put-call parity forward:** Using Step 5 inverse put-call parity improves RMSE over `underlying_price` on **both** assets (BTC: 0.0116 vs. 0.0130; ETH: 0.0038 vs. 0.0053).
- **A3 delta convention & cutoff:** Standard Black-76 forward delta ($N(d_1)$ for calls, $N(d_1)-1$ for puts) with $|\Delta| \ge 0.05$ is strongly confirmed. Premium-adjusted delta degrades BTC RMSE 5× (0.0569, bias −0.0510) by prematurely dropping the `75000 C` boundary strike. Shifting the cutoff to 0.04 or 0.06 causes +0.29 / −0.12 vol-point biases on BTC; dropping the cutoff entirely inflates DVOL by +4.96 (BTC) and +4.44 (ETH) vol points. No strike hit $|\Delta| = 0.050000$ exactly, so `<` vs. `<=` (`delta_inclusive`) was not exercised.
- **A4 (`day_count`) and A5 (`near_inclusive`):** Seconds vs. minutes differs by only 0.0003 vol points (well below 0.01 rounding; marginally favoring `seconds` on ETH). At 08:00:00 UTC, `25DEC26` reaches $t = T = 30/365$, where linear variance interpolation assigns 100% weight to `25DEC26` under both `near_inclusive=true` and `false`.

---

## 3. Time-Block Dispersion & BTC Put-Wing Microstructure Diagnosis

Splitting the 70-minute capture into 10-minute blocks (`t_server` alignment) exposes why BTC's full-hour RMSE (0.0113) is larger than ETH's (0.0035):

| Time Block (UTC) | BTC $n$ | BTC Bias | BTC MAE | BTC RMSE | BTC Max | BTC ≤0.01 | ETH $n$ | ETH Bias | ETH MAE | ETH RMSE | ETH Max | ETH ≤0.01 |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 06:55–07:00 (pre) | 302 | −0.0013 | 0.0033 | 0.0038 | 0.0074 | 100.0% | 300 | +0.0002 | 0.0026 | 0.0030 | 0.0058 | 100.0% |
| 07:00–07:10 | 598 | −0.0024 | 0.0038 | 0.0046 | 0.0104 | 99.5% | 600 | +0.0006 | 0.0019 | 0.0024 | 0.0057 | 100.0% |
| 07:10–07:20 | 600 | −0.0008 | **0.0027** | **0.0030** | 0.0062 | **100.0%** | 600 | +0.0017 | 0.0027 | 0.0032 | 0.0071 | 100.0% |
| **07:20–07:30** | 600 | −0.0076 | 0.0084 | 0.0123 | 0.0342 | 72.2% | 598 | +0.0003 | 0.0026 | 0.0030 | 0.0057 | 100.0% |
| **07:30–07:40** | 598 | −0.0134 | 0.0134 | 0.0148 | 0.0317 | 31.3% | 598 | −0.0004 | 0.0028 | 0.0035 | 0.0143 | 99.2% |
| **07:40–07:50** | 598 | +0.0135 | 0.0160 | 0.0184 | 0.0318 | 30.3% | 602 | +0.0008 | 0.0029 | 0.0033 | 0.0080 | 100.0% |
| 07:50–08:00 | 600 | +0.0025 | 0.0039 | 0.0048 | 0.0143 | 96.2% | 600 | +0.0041 | 0.0044 | 0.0051 | 0.0106 | 99.0% |
| 08:00–08:05 (post-roll) | 298 | −0.0086 | 0.0115 | 0.0137 | 0.0316 | 48.3% | 296 | +0.0027 | 0.0037 | 0.0045 | 0.0107 | 99.0% |

**Root cause of the BTC 07:20–07:50 excursion:**
During 06:55–07:20 and 07:50–08:00 UTC (35 minutes of the capture), BTC tracks published DVOL at **0.0027–0.0039 MAE** (96.2–100.0% within ±0.01) — indistinguishable from ETH and right against the ±0.005 rounding floor. Between 07:20 and 07:50 UTC, the residual swings to −0.034 (07:28–07:38) and then +0.032 (07:43–07:47).

Strike-level inspection of `BTC-25DEC26` shows why: `get_book_summary_by_currency` reports only top-of-book L1 `bid_price`/`ask_price` without resting sizes, whereas Deribit's DVOL computes a 2-BTC VWAP across 5 tick levels (`DepthVolume = 2 BTC`). At 07:45:30 UTC (peak +0.031 residual), `BTC-25DEC26-50000-P` quoted `0.0155 / 0.0160` (`mid = 0.01575`) while Deribit's own `mark_price` was `0.01532` — **below the top-of-book bid** — diagnostic of a thin (< 2 BTC) order resting 1 tick ahead of the true 2-BTC depth bid. Because `50000 P` sits between `45000` and `52000` ($\Delta K = 3{,}500$), its variance weight $\Delta K / K^2$ is large: a +0.00043 BTC discrepancy on that single strike shifts `DVOL.Raw` by **+0.080 vol points**, fully accounting for the +0.031 smoothed EMA residual. Conversely, at 07:28:30 UTC (peak −0.034 residual), `45000 P` ($\Delta K = 5{,}000$, the largest strike width in the chain) showed top-of-book mid below `mark_price` (`0.00725` vs `0.00738`). This empirically demonstrates both *why* Deribit uses a 2-BTC depth VWAP and the exact size (±0.03 vol pts) of the L1-proxy limitation when L2 depth is not recorded.

---

## 4. Settlement TWAP vs. Published Delivery Price (2026-10-28 & 2026-11-25)

![Residual CDF and Settlement Delivery-Price Decomposition](results/figures/fig3_residual_and_delivery.png)

Official BTC DVOL futures delivery prices from `public/get_delivery_prices?index_name=btcdvol_usdc`:
- **2026-10-28:** `37.297` (4 missing seconds in `[07:00, 08:00)`: `07:10:02`, `07:26:01`, `07:42:12`, `07:57:54`).
- **2026-11-25:** `53.7496` (6 missing seconds in `[07:00, 08:00)`: `07:00:35`, `07:15:44`, `07:31:05`, `07:45:21`, `07:59:52`, `07:59:56`).

| Series / Sampling Convention | 2026-10-28 ($n$) | 2026-10-28 TWAP | − 37.2970 | 2026-11-25 ($n$) | 2026-11-25 TWAP | − 53.7496 |
|---|---:|---:|---:|---:|---:|---:|
| Published 1 s, `[07:00:00, 08:00:00)`, skip missing | 3,596 | 37.296835 | −0.000165 | 3,594 | 53.750248 | +0.000648 |
| Published 1 s, `[07:00:00, 08:00:00)`, forward-fill | 3,600 | 37.296833 | −0.000167 | 3,600 | 53.750494 | +0.000894 |
| Published 1 s, `(07:00:00, 08:00:00]`, skip missing | 3,596 | 37.296796 | −0.000204 | 3,594 | 53.750545 | +0.000945 |
| Published 1 s, `[07:00:00, 08:00:00]`, skip missing | 3,597 | 37.296820 | −0.000180 | 3,595 | 53.750434 | +0.000834 |
| Published 4 s from 07:00:00, `[07:00, 08:00)`, skip | 899 | 37.296908 | −0.000092 | 897 | 53.748930 | −0.000670 |
| Published 4 s from 07:00:04, `(07:00, 08:00]`, skip | 899 | 37.296752 | −0.000248 | 897 | 53.750123 | +0.000523 |
| **Reconstructed `EMA(a, 240)` (`t_server`)** | — | — | — | 3,594 | **53.749363** | **−0.000237** |
| Reconstructed `EMA(a, 240)` (`t_req`) | — | — | — | 3,594 | 53.748479 | −0.001121 |
| *Reconstructed `DVOL.Raw` (no EMA)* | — | — | — | 3,594 | 53.784198 | +0.034598 |
| *Reconstructed Mark-only `EMA(240)`* | — | — | — | 3,594 | 53.713996 | −0.035604 |

**Interpretation:**
1. On 2026-11-25, BTC DVOL rose by +1.07 vol points during the settlement hour (53.35 → 54.42). Because `EMA(a, 240)` has an exponential lag $\tau = (1-\alpha)/\alpha = 120$ s, omitting EMA smoothing shifts the 1-hour settlement TWAP by $+120/3600 \times 1.07 \approx +0.035$ vol points (`53.7842` vs. `53.7496`), directly proving that futures settlement averages the **EMA-smoothed** DVOL index.
2. All six published 1 s and 4 s TWAP conventions land within **0.0005–0.0009 vol points** of `53.7496` (and **0.00009–0.00025** of `37.2970` on Oct 28). Because every published point is rounded to 0.01 (±0.005), neither settlement day can distinguish 1 s from 4 s sampling or open vs. closed interval endpoints; the exact sub-0.001 gap is consistent with Deribit averaging unrounded internal DVOL values.

---

## 5. 53-Day Published 1 s DVOL Continuity & Microstructure (2026-10-21 to 2026-12-12)

![53-Day Published 1 s DVOL Quality and Continuity](results/figures/fig4_53day_1s_diagnostics.png)

Auditing all 53 daily 1 s files (`4,556,560` BTC rows and `4,556,580` ETH rows; verified via `dvolcheck verify`) reveals four operational properties of Deribit's published feed:

1. **Exact 0.01 quantization:** **0** off-grid rows out of 9,113,140. Almost all 1 s bars are flat OHLC (`open = high = low = close`), with only 9 non-flat rows in BTC and 4 in ETH.
2. **Systematic ~15.5-minute single-second drop cadence:** Excluding the retention-truncated first day (2026-10-21) and three multi-minute outages, every normal day (49/49) is missing **91–112 s (median 97)** on BTC and **90–108 s (median 98)** on ETH. Single-second gaps (5,264 BTC / 5,248 ETH) recur with a tight inter-arrival median of **933 s (BTC)** and **932 s (ETH)** (p10 = 862–867 s, p90 = 962 s) — explaining the 4–6 missing seconds observed inside both settlement hours.
3. **Three synchronized BTC+ETH publication outages ($\ge 60$ s):**
   - `2026-11-10 09:01:04–09:32:42 UTC` (1,899 s BTC / 1,898 s ETH; 31.6 min)
   - `2026-11-20 19:28:27–21:08:26 UTC` (6,000 s BTC / 6,005 s ETH; 100.0 min)
   - `2026-11-27 09:01:04–09:28:51 UTC` (1,668 s BTC / 1,667 s ETH; 27.8 min)
4. **Smoothness and 08:00 UTC expiry-roll continuity:** **94.91%** (BTC) and **95.69%** (ETH) of consecutive seconds show $|\Delta\text{DVOL}| = 0.00$; **99.75%+** move by $\le 0.01$ vol points per second. Across all 53 daily 07:59:59 → 08:00:00 UTC transitions (including weekly and monthly expiry rolls), the maximum single-second jump is **±0.01 vol points** (6 non-zero transitions on BTC, 5 on ETH).

---

## 6. Recipe Audit & Code Hardening

Auditing `src/dvolcheck/recipe.py` and `src/dvolcheck/black.py` uncovered and resolved four edge-case bugs (each covered by regression tests in `tests/test_recipe.py` and `tests/test_replay.py`):
- **Negative bid depth on thin deep-OTM books:** `depth_price` previously stepped `u - t` below zero when walking 5 levels down from a low-priced bid (e.g., `0.0002` with fixed `0.0005` tick), returning negative option prices. Bid depth levels are now floored at 0.
- **Unvalidated degenerate inputs:** `depth_price` (`depth_volume <= 0`, `depth_levels < 1`, negative book prices, non-positive tick/price_unit), `forward` (non-positive parity denominator `1 - C + P <= 0`), `interpolate` (`target <= 0`), and `ema` (`period < 1`) now raise `RecipeError` loudly rather than dividing by zero or returning invalid values.
- **Mid-day EMA seeding:** Added an optional `seed` parameter to `recipe.ema` for recursive forms `"a"` and `"c"` (default `None` preserves existing behavior).
- **Performance without sacrificing exactness:** Cached the exact tick-grid GCD calculation in `recipe._grid` and removed redundant normal CDF evaluations in `black.delta`, preserving exact `Fraction` identities (`delta_C - delta_P == 1`) and `< 1.5e-14` float agreement.

---

## 7. Honest Caveats & Unverified Items

1. **L1 top-of-book proxy vs. L2 depth (`A2` untested directly):** `get_book_summary_by_currency` provides best bid/ask prices without resting sizes or levels 2–5, and no trade tape. While ETH tracked at the 0.01 rounding floor all hour, BTC's 07:20–07:50 ±0.03 excursion demonstrates that recording L2 depth books (`get_order_book` / WebSocket `book.*` channel) is required to eliminate the remaining ~0.008–0.03 BTC basis during thin-wing quoting and to test `A2` (`tick` vs. `tick_steps`).
2. **Single live settlement day:** Option quotes were captured for one 70-minute window (2026-11-25, quiet-to-moderate vol). A stressed/fast-market day with active wide spreads (`is_wide` triggering on liquid strikes and exercising trade-VWAP / `past_mark` fallbacks) remains to be tested.
3. **Sub-0.001 settlement sampling rule (`1 s` vs. `4 s`):** Because published 1 s DVOL is quantized to 0.01, neither Oct 28 nor Nov 25 can distinguish 1 s from 4 s sampling or open vs. closed interval endpoints in Deribit's delivery TWAP calculation.
4. **Exact boundary ties (`A3` `delta_inclusive`):** No option hit $|\Delta| = 0.050000$ exactly during the capture, leaving strict `<` vs. `<=` unresolved empirically.

---

## 8. Reproduction

```bash
uv run --python 3.13 pytest -q                                       # unit & exact-path tests (no network)
uv run --python 3.13 dvolcheck verify                                # verify data/raw against data/MANIFEST.json
uv run --python 3.13 python scripts/analyze_settlement_2026_11_25.py # regenerate results/nov25_summary.json
uv run --python 3.13 --no-build --with matplotlib python scripts/make_figures.py  # regenerate results/figures/*.png
```

Single-file CLI replay example:
```bash
uv run --python 3.13 dvolcheck replay \
  --options data/live/2026-11-25/options-BTC.ndjson \
  --published data/raw/BTC/r1/2026-11-25.csv.gz \
  --start 2026-11-25T07:00 --end 2026-11-25T08:00 \
  --server-time --seed-from-published
```

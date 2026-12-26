# Empirical Audit & Settlement-Window Rebuild of Deribit DVOL

**Date of live settlement capture:** 2026-11-25, 06:55:00–08:05:00 UTC (BTC DVOL futures settlement window: 07:00:00–08:00:00 UTC; official BTC delivery price: **53.7496**).  
**Historical 1 s record:** 2026-10-21 to 2026-12-24 (65 days, 11,179,689 rows across BTC and ETH; includes both 2026-10-28 and 2026-11-25 settlements and four synchronized platform outages).  
**Perpetual funding record (B6):** 2026-10-15 to 2026-12-14 (60 full UTC days, 2,880 hourly rows + 24h 1-minute snapshots + live ticker probes across `BTC-PERPETUAL` and `ETH-PERPETUAL`).  
**Coin-margined Greeks & WebSocket L2 audit:** 2026-12-18 live BTC/ETH near+far option chains (`n = 294` `public/ticker` Greeks) + 6-minute live WebSocket L2 depth & trade capture (`14:38:53–14:44:54 UTC`, 70,181 book snapshots, 249 option trades, 100.0% kept-strike coverage).  
**Config & code:** [`configs/recipe_v2023.toml`](configs/recipe_v2023.toml), [`src/dvolcheck/recipe.py`](src/dvolcheck/recipe.py), [`src/dvolcheck/book.py`](src/dvolcheck/book.py), [`src/dvolcheck/replay.py`](src/dvolcheck/replay.py), [`src/dvolcheck/funding.py`](src/dvolcheck/funding.py), [`src/dvolcheck/greeks.py`](src/dvolcheck/greeks.py), [`src/dvolcheck/l2.py`](src/dvolcheck/l2.py).  
**Machine-readable tables:** [`results/nov25_summary.json`](results/nov25_summary.json), [`results/funding_audit_summary.json`](results/funding_audit_summary.json), [`results/greeks_audit_summary.json`](results/greeks_audit_summary.json), [`results/l2_audit_summary.json`](results/l2_audit_summary.json).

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
| `form="a", N=180` ($\alpha = 2/181$) | +0.0073 | 0.0170 | 0.0503 | +0.0065 | 0.0175 | 0.0861 |
| `form="a", N=210` ($\alpha = 2/211$) | +0.0030 | 0.0123 | 0.0366 | +0.0039 | 0.0088 | 0.0429 |
| `form="a", N=235` ($\alpha = 2/236$) | −0.0007 | 0.0112 | 0.0335 | +0.0016 | 0.0037 | 0.0114 |
| **`form="a", N=240` ($\alpha = 2/241$)** | **−0.0014** | **0.0113** | **0.0342** | **+0.0012** | **0.0035** | **0.0143** |
| `form="a", N=245` ($\alpha = 2/246$) | −0.0021 | 0.0115 | 0.0352 | +0.0007 | 0.0039 | 0.0173 |
| `form="a", N=270` ($\alpha = 2/271$) | −0.0057 | 0.0140 | 0.0513 | −0.0015 | 0.0088 | 0.0412 |
| `form="a", N=300` ($\alpha = 2/301$) | −0.0100 | 0.0186 | 0.0681 | −0.0043 | 0.0156 | 0.0712 |
| `form="b", N=240` (240-pt finite window) | +0.0094 | 0.0207 | 0.0647 | +0.0081 | 0.0214 | 0.0946 |
| `form="c", N=240` ($\alpha = 1/240$) | −0.0347 | 0.0497 | 0.1559 | −0.0211 | 0.0511 | 0.1973 |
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
| Depth proxy: +2 ticks spread widening | 53.7347 | −0.0156 | 0.0412 | 0.1542 | 66.7548 | +0.0682 | 0.0770 | 0.1313 |
| Forward: `underlying_price` (skip Step 5 parity) | 53.7457 | −0.0046 | 0.0130 | 0.0369 | 66.6897 | +0.0031 | 0.0053 | 0.0141 |
| Delta: Black-76 using parity forward | 53.7474 | −0.0029 | 0.0109 | 0.0349 | 66.6876 | +0.0010 | 0.0038 | 0.0142 |
| Delta: true coin-margined ($\Delta_{\text{B76}} - V_{\text{coin}}$, see §8) | 53.7022 | −0.0481 | 0.0541 | 0.0989 | 66.6878 | +0.0011 | 0.0038 | 0.0140 |
| Delta: symmetric magnitude shrink (2026-12-14 baseline) | 53.6992 | −0.0510 | 0.0569 | 0.1020 | 66.6875 | +0.0009 | 0.0038 | 0.0145 |
| A3: `delta_cutoff <= 0.05` (inclusive) | 53.7485 | −0.0018 | 0.0116 | 0.0342 | 66.6877 | +0.0010 | 0.0038 | 0.0143 |
| A3: `delta_cutoff = 0.04` | 54.0370 | +0.2867 | 0.5835 | 1.7894 | 66.8760 | +0.1894 | 0.1895 | 0.2039 |
| A3: `delta_cutoff = 0.06` | 53.6269 | −0.1233 | 0.1270 | 0.1844 | 66.6875 | +0.0009 | 0.0038 | 0.0145 |
| A3: `delta_cutoff = 0.00` (no delta cut) | 58.7053 | +4.9550 | 4.9575 | 5.2495 | 71.1310 | +4.4443 | 4.4460 | 4.6602 |
| A4: `day_count = "minutes"` | 53.7487 | −0.0015 | 0.0115 | 0.0339 | 66.6880 | +0.0013 | 0.0039 | 0.0139 |
| A5: `near_inclusive = false` | 53.7485 | −0.0018 | 0.0116 | 0.0342 | 66.6877 | +0.0010 | 0.0038 | 0.0143 |

Key findings from the ablations:
- **Live orderbook mids vs. mark prices:** Replacing book mids with `mark_price` worsens RMSE by **5× on BTC** (0.0572 vs. 0.0116) and **25× on ETH** (0.0944 vs. 0.0038), directly confirming that published DVOL is driven by live book quotes rather than exchange marks.
- **Step 5 put-call parity forward:** Using Step 5 inverse put-call parity improves RMSE over `underlying_price` on **both** assets (BTC: 0.0116 vs. 0.0130; ETH: 0.0038 vs. 0.0053).
- **A3 delta convention & cutoff:** Standard Black-76 forward delta ($N(d_1)$ for calls, $N(d_1)-1$ for puts) with $|\Delta| \ge 0.05$ is strongly confirmed. True coin-margined delta ($\Delta_{\text{B76}} - V_{\text{coin}}$) degrades BTC `t_req` RMSE 4.7× (0.0541, bias −0.0481; symmetric shrink 0.0569, bias −0.0510; full call-vs-put sign forensics on `t_server` in Section 8) by prematurely dropping the `75000 C` boundary strike while expanding put $|\Delta|$. Shifting the cutoff to 0.04 or 0.06 causes +0.29 / −0.12 vol-point biases on BTC; dropping the cutoff entirely inflates DVOL by +4.96 (BTC) and +4.44 (ETH) vol points. No strike hit $|\Delta| = 0.050000$ exactly, so `<` vs. `<=` (`delta_inclusive`) was not exercised.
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

## 5. 65-Day Published 1 s DVOL Continuity & Microstructure (2026-10-21 to 2026-12-24)

![65-Day Published 1 s DVOL Quality and Continuity](results/figures/fig4_53day_1s_diagnostics.png)

Auditing all 65 daily 1 s files (`5,589,819` BTC rows and `5,589,870` ETH rows; `11,179,689` total rows, verified via `dvolcheck verify`) reveals four operational properties of Deribit's published feed:

1. **Exact 0.01 quantization:** **0** off-grid rows out of 11,179,689. Almost all 1 s bars are flat OHLC (`open = high = low = close`), with only 10 non-flat rows in BTC and 5 in ETH.
2. **Systematic ~15.5-minute single-second drop cadence:** Excluding the retention-truncated first day (2026-10-21) and four multi-minute outages, every normal day (60/60) is missing **91–114 s (median 96)** on BTC and **90–108 s (median 97)** on ETH. Single-second gaps (6,416 BTC / 6,372 ETH) recur with a tight inter-arrival median of **933 s (BTC)** and **931 s (ETH)** (p10 = 869–873 s, p90 = 960–961 s) — explaining the 4–6 missing seconds observed inside both settlement hours.
3. **Synchronized BTC+ETH publication outages ($\ge 60$ s):**
   - `2026-11-10 09:01:04–09:32:42 UTC` (1,899 s BTC / 1,898 s ETH; 31.6 min)
   - `2026-11-20 19:28:27–21:08:26 UTC` (6,000 s BTC / 6,005 s ETH; 100.0 min)
   - `2026-11-27 09:01:04–09:28:51 UTC` (1,668 s BTC / 1,667 s ETH; 27.8 min)
   - `2026-12-15 09:01:14–09:40:35 UTC` (2,362 s BTC / 2,363 s ETH; 39.4 min) — confirming a recurring `09:01 UTC` synchronized maintenance window across Nov 10, Nov 27, and Dec 15 (no additional outages occurred during Dec 18–24).
4. **Smoothness and 08:00 UTC expiry-roll continuity:** **94.92%** (BTC) and **95.56%** (ETH) of consecutive seconds show $|\Delta\text{DVOL}| = 0.00$; **99.77%+** (BTC) and **99.88%+** (ETH) move by $\le 0.01$ vol points per second. Across all 65 daily 07:59:59 → 08:00:00 UTC transitions (including weekly and monthly expiry rolls), the maximum single-second jump is **±0.01 vol points** (6 non-zero transitions on BTC, 6 on ETH).

---

## 6. Recipe Audit & Code Hardening

Auditing `src/dvolcheck/recipe.py` and `src/dvolcheck/black.py` uncovered and resolved four edge-case bugs (each covered by regression tests in `tests/test_recipe.py` and `tests/test_replay.py`):
- **Negative bid depth on thin deep-OTM books:** `depth_price` previously stepped `u - t` below zero when walking 5 levels down from a low-priced bid (e.g., `0.0002` with fixed `0.0005` tick), returning negative option prices. Bid depth levels are now floored at 0.
- **Unvalidated degenerate inputs:** `depth_price` (`depth_volume <= 0`, `depth_levels < 1`, negative book prices, non-positive tick/price_unit), `forward` (non-positive parity denominator `1 - C + P <= 0`), `interpolate` (`target <= 0`), and `ema` (`period < 1`) now raise `RecipeError` loudly rather than dividing by zero or returning invalid values.
- **Mid-day EMA seeding:** Added an optional `seed` parameter to `recipe.ema` for recursive forms `"a"` and `"c"` (default `None` preserves existing behavior).
- **Performance without sacrificing exactness:** Cached the exact tick-grid GCD calculation in `recipe._grid` and removed redundant normal CDF evaluations in `black.delta`, preserving exact `Fraction` identities (`delta_C - delta_P == 1`) and `< 1.5e-14` float agreement.

---

## 7. B6 Perpetual Funding-Rate Rebuild & Residual Forensics (60-Day BTC & ETH Audit)

![Deribit Perpetual Funding Rate Exact Rebuild & Residual Forensics](results/figures/funding_rebuild_audit.png)

Using the same zero-dependency, exact-rational (`fractions.Fraction`) + `float` parity architecture (`src/dvolcheck/funding.py`, manifest in `data/FUNDING_MANIFEST.json`, full metrics in [`results/funding_audit_summary.json`](results/funding_audit_summary.json)), we audited Deribit's perpetual funding mechanics across **60 full UTC days** (`2026-10-15T01:00Z` to `2026-12-14T00:00Z`, 1,440 hourly observations per perpetual), a synchronized **24-hour 1-minute snapshot** (`n = 1,440` min each), and **live `public/ticker` probes** (`n = 10` each) for `BTC-PERPETUAL` and `ETH-PERPETUAL`.

### Exact formula & exact-rational parity
Published Deribit perpetual funding applies a ±0.025% (±2.5 bps) deadband damper and instrument cap (±0.5% for `BTC-PERPETUAL`, ±1.0% for `ETH-PERPETUAL`, ±5.0% for linear USDC perpetuals):
$$p = \frac{\text{Mark} - \text{Index}}{\text{Index}}, \qquad f_{\text{uncapped}} = \max(\delta, p) + \min(-\delta, p), \qquad f = \min(c, \max(-c, f_{\text{uncapped}}))$$
with exact rational constants $\delta = 1/4000$ and $c \in \{1/200, 1/100\}$. Across all 2,880 hourly rows, the `float` path matches the exact `Fraction` reference path to **≤ 1.94 × 10⁻¹⁶** (instantaneous), **≤ 8.10 × 10⁻¹⁷** (8h TWAP), and **≤ 2.17 × 10⁻¹⁹** (8h inverse conservation).

### Discovery 1: Exact inverse-perpetual accumulator conservation law & Nov 20 outage echo
On inverse perpetuals (`BTC-PERPETUAL`, `ETH-PERPETUAL`), Deribit accumulates `interest_value` continuously in coin-per-USD units ($d\text{IV} = f(t)/(8\text{h} \cdot I(t))\,dt$) and reports funding over $[t_a, t_b]$ scaled by the **starting** index price $I(t_a)$ (`prev_index_price`). Across any 8 consecutive hours, this yields the exact conservation identity:
$$\text{interest\_8h}_i = I_{i-8} \sum_{k=i-7}^{i} \frac{\text{interest\_1h}_k}{I_{k-1}}$$
whereas naive unweighted summation $\sum_{k=i-7}^{i} \text{interest\_1h}_k$ drifts whenever spot moves during the 8-hour window:

| Instrument | Method ($n = 1{,}433$ windows) | MAE (dec) | Median \|Err\| | Max \|Err\| | Exact (< 10⁻¹⁵) | Corr $r$ | Sign Mismatch |
|---|---|---:|---:|---:|---:|---:|---:|
| **BTC-PERPETUAL** | **Exact inverse-index law** | **6.06 × 10⁻⁹** | **1.06 × 10⁻²²** | 3.37 × 10⁻⁶ | **1,158 (80.8%)** | **0.9999998** | **0** |
| *BTC-PERPETUAL* | *Naive unweighted sum* | 1.17 × 10⁻⁶ | 5.44 × 10⁻⁸ | 8.06 × 10⁻⁵ | 0 (0.0%) | 0.999437 | 0 |
| **ETH-PERPETUAL** | **Exact inverse-index law** | **6.72 × 10⁻⁹** | **1.46 × 10⁻²²** | 4.89 × 10⁻⁶ | **1,168 (81.5%)** | **0.9999976** | **0** |
| *ETH-PERPETUAL* | *Naive unweighted sum* | 4.17 × 10⁻⁷ | 3.54 × 10⁻⁸ | 2.67 × 10⁻⁵ | 0 (0.0%) | 0.999533 | 0 |

The inverse-index law lowers MAE by **193× on BTC** and **62× on ETH**. Crucially, the single largest residual in the entire 60-day record on **both** assets lands at **`2026-11-21T05:00:00Z`** (`+3.37 × 10⁻⁶` BTC, `+4.89 × 10⁻⁶` ETH) — the exact 8-hour window exit of `2026-11-20T21:00:00Z` (`interest_1h = 0.0` on both perpetuals), independently corroborating the **100-minute synchronized platform outage** (`2026-11-20 19:28–21:08 UTC`) discovered in the DVOL 1 s audit (Section 5).

### Discovery 2: 60-day from-scratch rebuild & clamp-regime breakdown
Rebuilding hourly instantaneous rates from `public/get_tradingview_chart_data` (`resolution=60`, bar close aligned to the hour-end `index_price`) through the exact ±0.025% damper and 8h trapezoid TWAP yields:

| Instrument | Window / Regime | $n$ | Share | Bias (bps) | MAE (bps) | Median (bps) | Max \|Err\| (bps) | Sign Mismatch / Exact-Zero Recall |
|---|---|---:|---:|---:|---:|---:|---:|---|
| **BTC-PERPETUAL** | **60d 8h Overall** | 1,432 | 100.0% | −0.087 | **0.273** | **0.097** | 11.923 | 23 (1.6%), $r = 0.880$ |
| BTC-PERPETUAL | 8h Deadband (`pub = 0%`) | 40 | 2.8% | −0.078 | 0.088 | 0.000 | 1.291 | **77.5%** exact zero (1h: **93.6%**, 337/360) |
| BTC-PERPETUAL | 8h Positive (`pub > 0`) | 1,001 | 69.9% | +0.072 | 0.136 | 0.091 | 1.297 | 11 (1.1%) |
| BTC-PERPETUAL | 8h Negative (`pub < 0`) | 391 | 27.3% | −0.495 | 0.644 | 0.186 | 11.923 | 12 (3.1%) |
| **ETH-PERPETUAL** | **60d 8h Overall** | 1,432 | 100.0% | −0.095 | **0.345** | **0.127** | 23.957 | 100 (7.0%), $r = 0.486$ |
| ETH-PERPETUAL | 8h Deadband (`pub = 0%`) | 44 | 3.1% | +0.012 | 0.046 | 0.000 | 0.197 | **56.8%** exact zero (1h: **87.7%**, 371/423) |
| ETH-PERPETUAL | 8h Positive (`pub > 0`) | 724 | 50.6% | +0.152 | 0.198 | 0.136 | 1.032 | 31 (4.3%) |
| ETH-PERPETUAL | 8h Negative (`pub < 0`) | 664 | 46.4% | −0.370 | 0.526 | 0.120 | 23.957 | 69 (10.4%) |

Zero published 8h windows hit the ±0.5% (BTC) or ±1.0% (ETH) cap during this 60-day window (2 BTC and 1 ETH single hourly trade-close boundary spikes briefly exceeded the unsmoothed cap during fast liquidations). At 1-hour granularity, **25.1% of BTC hours** (360/1,432) and **29.5% of ETH hours** (423/1,432) sit flat at exact `0%` inside the ±0.025% damper deadband.

### Discovery 3: Basis-EMA smoothing ablation (24h 1-min) & asymmetric `ticker` quantization
Two microstructure properties explain the gap between trade-close rebuilds and published funding:
1. **30-second basis-EMA smoothing (`Mark = Index + EMA_30s(Fair − Index)`):** Across 1,440 1-minute points (`public/get_funding_chart_data(length=24h)` aligned with 1-minute `get_tradingview_chart_data` closes), replacing raw 1m trade closes with a 1-minute basis-EMA mark proxy ($\alpha = 0.50$) cuts MAE by **45% on both perpetuals** (BTC: `0.396 → 0.216 bps`, $r: 0.654 \to 0.840$, `0` sign mismatches, deadband exact-zero recall `82.9% → 92.7%`; ETH: `0.252 → 0.139 bps`, $r: 0.448 \to 0.641$, `0` sign mismatches, deadband recall `81.9% → 86.5%`).
2. **Undocumented asymmetric quantization of `public/ticker.current_funding`:** Across 10 live probes per perpetual with exact `Fraction` evaluation of `(mark_price, index_price)`:
   - **`BTC-PERPETUAL`:** matches the exact formula to **≤ 4.02 × 10⁻⁹**, confirming rounding to a **`10⁻⁸` (0.0001 bps)** grid (`±5 × 10⁻⁹` floor).
   - **`ETH-PERPETUAL`:** matches the exact formula to **≤ 2.32 × 10⁻⁷**, confirming rounding to a **`10⁻⁶` (0.01 bps)** grid (`±5 × 10⁻⁷` floor) — **100× coarser** than `BTC-PERPETUAL`.

---

## 8. Coin-Margined Greeks & $|\Delta| \ge 0.05$ DVOL Cutoff Audit

![Deribit Coin-Margined Greeks & Delta-Cutoff Audit](results/figures/fig5_greeks_and_delta_cutoff.png)

Deribit options are inverse (coin-margined): premiums are quoted and settled in coin ($V_{\text{coin}} = V_{\text{usd}} / F$), so the true coin-space hedge ratio in underlying units is the **premium-adjusted delta**
$$\Delta_{\text{PA}} = F \frac{\partial V_{\text{coin}}}{\partial F} = \Delta_{\text{B76}} - V_{\text{coin}} = \begin{cases} +\dfrac{K}{F} N(d_2) & \text{(Call)} \\[6pt] -\dfrac{K}{F} N(-d_2) & \text{(Put)} \end{cases}$$
which satisfies $\Delta_{\text{PA, C}} - \Delta_{\text{PA, P}} = K/F$ rather than $1$. Crucially, premium adjustment has **opposite magnitude effects on calls vs. puts**: paying option premium in coin reduces call $|\Delta|$ by $C_{\text{coin}}$, but **expands** put $|\Delta|$ by $P_{\text{coin}}$ (adding negative underlying exposure on top of $-N(-d_1)$). Similarly, coin-margined gamma satisfies $\Gamma_{\text{PA}} = \partial \Delta_{\text{PA}} / \partial F = \Gamma_{\text{B76}} - \Delta_{\text{PA}} / F$.

Using number-generic exact `Fraction` and `float` formulas in [`src/dvolcheck/greeks.py`](src/dvolcheck/greeks.py) (max `|Exact − Float|` across sampled live options: **≤ 2.22 × 10⁻¹⁶** on delta, **≤ 7.59 × 10⁻¹⁹** on gamma, **≤ 1.42 × 10⁻¹⁴** on vega/theta; full output in [`results/greeks_audit_summary.json`](results/greeks_audit_summary.json)), we audited **294 live `public/ticker` options** across near (`08JAN27`) and far (`29JAN27`) expiries on 2026-12-18 plus the full 2026-11-25 settlement window:

### Live `public/ticker.greeks` verification (`2026-12-18`, BTC $n = 172$, ETH $n = 122$)

| Published Field | BTC Black-76 (365d) MAE | BTC Alt / Coin-Margined MAE | ETH Black-76 (365d) MAE | ETH Alt / Coin-Margined MAE | Finding |
|---|---:|---:|---:|---:|---|
| `greeks.delta` | **5.81 × 10⁻⁶** | 3.01 × 10⁻¹ (PA) / 4.50 × 10⁻⁵ (365.25d) | **6.21 × 10⁻⁶** | 2.86 × 10⁻¹ (PA) / 5.00 × 10⁻⁵ (365.25d) | Undiscounted Black-76, **365.0 d/yr** (7.7–8.1× vs 365.25d) |
| `greeks.gamma` | **2.72 × 10⁻⁹** | 1.68 × 10⁻⁵ (`gamma_prem_adj`) | **1.96 × 10⁻⁸** | 4.88 × 10⁻⁴ (`gamma_prem_adj`) | Black-76 USD gamma (6,000–25,000× tighter than coin gamma) |
| `greeks.vega` | **1.05 × 10⁻³** | 2.24 × 10¹ (coin) / 1.64 × 10⁻² (365.25d) | **3.23 × 10⁻⁵** | 7.90 × 10⁻¹ (coin) / 5.54 × 10⁻⁴ (365.25d) | USD per +1% IV, **365.0 d/yr** (15.6–17.1× vs 365.25d) |
| `greeks.theta` | **1.69 × 10⁻³** | 2.18 × 10¹ (coin) / 1.55 × 10⁻² (365.25d) | **6.50 × 10⁻⁵** | 8.61 × 10⁻¹ (coin) / 5.90 × 10⁻⁴ (365.25d) | USD per calendar day, **365.0 d/yr** (9.1–9.2× vs 365.25d) |
| `greeks.rho` | **3.34 × 10⁻⁴** (BS $r=0$) | 2.38 × 10¹ (Black-76 rho) | **1.02 × 10⁻⁵** (BS $r=0$) | 7.42 × 10⁻¹ (Black-76 rho) | **Spot Black-Scholes ($r=0$) rho**, NOT Black-76 (70,000× tighter) |

- **100.0% `mark_iv` rounding-floor match:** **172/172** BTC and **122/122** ETH options fall inside the exact `±0.005%` `mark_iv` publication rounding band for `delta`, `vega`, and `theta` simultaneously, and published call-put parity $\Delta_C - \Delta_P = 1$ holds to `MAE = 8.4 × 10⁻⁵` (ETH) and `1.1 × 10⁻⁴` (BTC).

### $|\Delta| \ge 0.05$ DVOL strike-cutoff verification (live 2026-12-18 & 2026-11-25 settlement)

| Dataset / Asset | Published / Black-76 (`b76`) | Black-76 Parity Fwd (`b76_fwd`) | True Coin-Margined (`Δ_B76 − V_coin`) | Symmetric Shrink (`Δ − C/F`, `Δ + P/F`) | Strike Flips vs. Black-76 |
|---|---:|---:|---:|---:|---|
| **Live 2026-12-18 BTC** (`pub = 67.54`) | **67.557** (0 flips) | **67.557** (0 flips) | 67.518 (−0.039) | 67.518 (−0.039) | PA drops `far: 64000-C` |
| **Live 2026-12-18 ETH** (`pub = 73.84`) | **73.845** (0 flips) | **73.845** (0 flips) | **75.241 (+1.396!)** | 73.794 (−0.050) | True PA drops `far: 2200-C` **& adds `far: 850-P`** |
| **2026-11-25 BTC** (`EMA RMSE` / bias) | **0.01127** (−0.0014) | **0.01058** (−0.0025) | 0.05370 (−0.0476) | 0.05646 (−0.0506) | True PA drops `far: 75000-C` (2,530 s) & adds `near: 45000-P` (2,164 s); sym shrink drops `near: 45000-P` (1,402 s) |
| **2026-11-25 ETH** (`EMA RMSE` / bias) | **0.00352** (+0.0012) | **0.00352** (+0.0012) | 0.00354 (+0.0013) | 0.00347 (+0.0010) | True PA adds `near: 1200-P` (562 s); sym shrink drops `near: 1200-P` (918 s) |

Both live chains and the 2026-11-25 settlement window decisively prove that Deribit's DVOL $|\Delta| \ge 0.05$ filter uses **undiscounted Black-76 forward delta** (matching `public/ticker.greeks.delta` with 0 flips on live BTC and ETH), whereas substituting true coin-margined delta degrades 2026-11-25 BTC RMSE **4.8×** (`0.0537` vs `0.0113`) and inflates live ETH DVOL by **+1.396 vol points** by pulling deep-OTM put wings across the 0.05 cutoff.

---

## 9. Live WebSocket L2 Orderbook Depth, A2 Tick-Mode & Thin-Book Wing Audit

![Deribit Live WebSocket L2 Depth, A2 Tick-Mode & Thin-Book Wing Audit](results/figures/fig6_l2_depth_and_wing_audit.png)

To directly test the L1 thin-book hypothesis from Section 3 and evaluate `A2` (`tick` vs. `tick_steps`), we built a zero-dependency RFC 6455 WebSocket recorder and L2 replay auditor in [`src/dvolcheck/l2.py`](src/dvolcheck/l2.py) reusing `live.py`'s torn/merged NDJSON hardening (`repair_ndjson_tail`, partial-write rollback, and transparent `.ndjson.gz` reading). On **2026-12-18 (14:38:53–14:44:54 UTC)**, `dvolcheck record-l2` streamed **274 live channels** across BTC and ETH (`book.<inst>.none.10.100ms`, `trades.option.{BTC,ETH}.100ms`, `deribit_volatility_index.{btc,eth}_usd`) alongside 1 Hz REST quotes: **43,325 BTC** and **26,856 ETH** L2 snapshots, **173 BTC** and **76 ETH** live option trades, **0 reconnects**, **100.0% kept-strike L2 coverage**, stored in **8.84 MiB (9.27 MB)** gzipped NDJSON (full metrics in [`results/l2_audit_summary.json`](results/l2_audit_summary.json)).

### Live tracking comparison (`EMA(a, 240)` seeded from published DVOL, `t_server` alignment)

| Asset & Window | Variant | $n$ | Bias | SD | MAE | RMSE | P95 | Max \|Err\| | Within ±0.01 |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|
| **BTC** (`14:39:02–14:44:53`, `dv=2`) | L1 Top-of-Book (REST) | 352 | −0.00551 | 0.00341 | 0.00557 | 0.00648 | 0.0111 | 0.0134 | 88.9% |
| **BTC** (`14:39:02–14:44:53`, `dv=2`) | L1 Top-of-Book (WS, clock-matched) | 352 | −0.00515 | 0.00343 | 0.00523 | 0.00619 | 0.0109 | 0.0133 | 90.3% |
| **BTC** (`14:39:02–14:44:53`, `dv=2`) | **L2 Fixed (`A2a`) / L2 Steps (`A2b`)** | 352 | **−0.00034** | **0.00294** | **0.00249** | **0.00296** | **0.0053** | **0.0080** | **100.0%** |
| *BTC* | *L2 `DepthVolume` sweep (`1` / `2` / `5` BTC)* | 352 | −0.0015 / **−0.0003** / +0.0049 | — | — | 0.00322 / **0.00296** / 0.00722 | — | — | 100% / **100%** / 79.8% |
| *BTC* | *Mark-price only* | 352 | +0.04578 | 0.02777 | 0.04585 | 0.05355 | 0.0803 | 0.0901 | 18.2% |
| **ETH** (`14:39:05–14:44:53`, `dv=25`) | L1 Top-of-Book (REST) | 348 | −0.00095 | 0.00300 | 0.00266 | 0.00314 | 0.0057 | 0.0077 | 100.0% |
| **ETH** (`14:39:05–14:44:53`, `dv=25`) | L1 Top-of-Book (WS, clock-matched) | 348 | −0.00127 | 0.00310 | 0.00277 | 0.00335 | 0.0062 | 0.0090 | 100.0% |
| **ETH** (`14:39:05–14:44:53`, `dv=25`) | L2 Fixed (`A2a`) / L2 Steps (`A2b`) | 348 | −0.00136 | 0.00312 | 0.00280 | 0.00340 | 0.0062 | 0.0092 | 100.0% |
| *ETH* | *L2 `DepthVolume` sweep (`2`/`10`/`20`/`25`/`30`/`50` ETH)* | 348 | — | — | — | 0.00328 / **0.00323** / 0.00332 / 0.00340 / 0.00368 / 0.00469 | — | — | 100% (`<=30`), 97.7% (`50`) |
| *ETH* | *Mark-price only* | 348 | +0.01079 | 0.01442 | 0.01216 | 0.01801 | 0.0397 | 0.0479 | 62.1% |

### Key empirical findings
1. **BTC L2 depth cuts tracking RMSE by 54.4% (52.2% vs. clock-matched WS L1) to the exact quantization floor:** Upgrading from REST L1 (`0.00648`) or clock-matched WebSocket L1 (`0.00619`, isolating pure depth from REST-vs-WS freshness) to live 2-BTC L2 depth VWAP cuts BTC EMA RMSE to **`0.00296`** (`MAE = 0.00249` vs. the theoretical 0.01 rounding floor `MAE = 0.00250`, `RMSE = 0.00289`), collapses bias **15–16×** (`−0.00515` WS L1 / `−0.00551` REST L1 → `−0.00034`), and puts **352/352 seconds (100.0%)** within ±0.01 vol points (non-quantization residual $\sqrt{0.00296^2 - 0.00289^2} \approx \mathbf{0.00064}$ vol points). The `DepthVolume` sweep (`1 / 2 / 5 BTC`) bottoms sharply at Deribit's documented **`2 BTC`**.
2. **Thin-book ask/wing asymmetry explains the L1 negative bias:** On BTC, `13.12%` of call-shoulder quotes (`0.15–0.35` Δ), `6.55%` of ATM quotes, and `5.65%` of put-shoulder quotes had top-of-book size `< 2 BTC` — predominantly thin asks (`13.12%` vs. `0.0%` thin bids on call shoulders), causing L1 to systematically understate 2-BTC depth asks and producing a **`+0.00627`** vol-point mean clock-matched `L2 − WS L1` raw basis (`MAE = 0.00694`, `max = 0.0255`; `+0.00679` vs. REST L1). Individual wide-spaced put wings (`BTC-29JAN27-33000-P` $\Delta K = 2{,}500$, `35000-P` and `36000-P` $\Delta K = 1{,}500$) generated single-strike `|L2 − L1|` spikes up to **`0.01015` vol points**. On ETH, wing books were completely liquid (`0.0%` thin L1 quotes on both put and call wings), keeping clock-matched `L2 − WS L1` tiny (`mean −0.00062`, `MAE 0.00190`, `max 0.0199`) and L1 vs. L2 within `0.0003` RMSE (with the ETH `DepthVolume` sweep favoring `10–25 ETH` and degrading above `30 ETH`). During replay, guarding `change_id` monotonicity skipped 20 BTC and 22 ETH out-of-order engine timestamps without letting stale states overwrite newer books.
3. **Direct `A2` (`tick` vs. `tick_steps`) test:** On both BTC and ETH during this elevated-vol capture (`67.5%` / `73.9%` DVOL, 21d/42d expiries), every kept $|\Delta| \ge 0.05$ strike traded at `>= 0.005` coin where fixed `0.0005` and `tick_steps` coincide, yielding **`0.00000` vol-point A2 difference** on kept strikes. However, `A2` did separate on **4 deep-OTM ETH quotes** priced `< 0.005` (`past_mark` fallbacks: `188` fixed vs. `184` steps). Separating `A2` on kept DVOL strikes requires a lower-IV (< 45%) or short near-expiry (< 10 d) capture where $|\Delta| \approx 0.05$ options trade below `0.005` coin.
4. **Exact `Fraction` vs. `float` parity on live L2 books:** Across sampled live L2 snapshots on both assets and both `A2` tick modes, `|Exact − Float|` is **≤ 1.42 × 10⁻¹⁴ vol points**.

---

## 10. Honest Caveats & Unverified Items

1. **`A2` (`tick` vs. `tick_steps`) on kept strikes under low-IV / short-expiry regimes:** Live WebSocket L2 depth eliminated BTC's L1 thin-book bias (`RMSE 0.00648 → 0.00296`), and `A2` separated on 4 deep-OTM ETH quotes `< 0.005` coin (`is_wide` fallback count `188` vs `184`). Because 2026-12-18 30d IV was elevated (67–74%), all kept $|\Delta| \ge 0.05$ strikes sat above `0.005` coin; testing `A2` directly on kept strikes requires a lower-IV (< 45%) or short near-expiry (< 10 d) L2 capture.
2. **Stressed-market `is_wide` & trade-VWAP fallbacks:** Both the 2026-11-25 settlement capture and the 2026-12-18 6-minute L2 capture occurred in orderly markets where kept liquid strikes rarely triggered `is_wide` (`0.0%` on 2026-12-18 kept strikes). A fast-market capture exercising active trade-VWAP and `past_mark` fallbacks on liquid strikes remains open.
3. **Sub-0.001 settlement sampling rule (`1 s` vs. `4 s`):** Because published 1 s DVOL is quantized to 0.01, neither Oct 28 nor Nov 25 can distinguish 1 s from 4 s sampling or open vs. closed interval endpoints in Deribit's delivery TWAP calculation.
4. **Exact boundary ties (`A3` `delta_inclusive`):** No option hit $|\Delta| = 0.050000$ exactly during either capture, leaving strict `<` vs. `<=` unresolved empirically.
5. **Historical perpetual mark-price availability (B6):** Deribit's public REST API does not archive historical perpetual `mark_price` (`public/get_mark_price_history` returns empty for perpetuals) or historical 1-minute `index_price` beyond 24 hours. Consequently, the 60-day from-scratch rebuild uses hourly trade closes (`get_tradingview_chart_data`, resolution 60) as an unsmoothed proxy for the 30-second EMA mark price, causing the ~0.27–0.35 bps hourly rebuild MAE and transient spikes during fast intra-hour liquidations.

---

## 11. Reproduction

```bash
uv run --python 3.13 pytest -q                                       # unit & exact-path tests (no network)
uv run --python 3.13 dvolcheck verify                                # verify DVOL & funding manifests
uv run --python 3.13 python scripts/analyze_settlement_2026_11_25.py # regenerate results/nov25_summary.json
uv run --python 3.13 --no-build --with matplotlib python scripts/make_figures.py         # DVOL figures
uv run --python 3.13 dvolcheck fetch-funding --days 60               # fetch 60d BTC/ETH funding & candles
uv run --python 3.13 dvolcheck audit-funding --out-json results/funding_audit_summary.json
uv run --python 3.13 --no-build --with matplotlib python scripts/make_funding_figure.py  # B6 300 DPI figure
uv run --python 3.13 dvolcheck audit-greeks --save-snapshot data/live/2026-12-18/greeks-snapshot.json \
  --out-json results/greeks_audit_summary.json
uv run --python 3.13 --no-build --with matplotlib python scripts/make_greeks_figure.py   # Greeks 300 DPI figure
uv run --python 3.13 dvolcheck record-l2 --duration 360 --out data/live/2026-12-18-l2    # 6-min live WS L2 capture
uv run --python 3.13 dvolcheck audit-l2 --capture-dir data/live/2026-12-18-l2 --out-json results/l2_audit_summary.json
uv run --python 3.13 --no-build --with matplotlib python scripts/make_l2_figure.py       # L2 300 DPI figure
```

Single-file CLI replay example:
```bash
uv run --python 3.13 dvolcheck replay \
  --options data/live/2026-11-25/options-BTC.ndjson \
  --published data/raw/BTC/r1/2026-11-25.csv.gz \
  --start 2026-11-25T07:00 --end 2026-11-25T08:00 \
  --server-time --seed-from-published
```

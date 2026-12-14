# DVOL futures settlement check, 2026-11-25 (BTC)

**Published delivery price: 53.7496.** Source: Deribit `public/get_delivery_prices?index_name=btcdvol_usdc`
(`{"date":"2026-11-25","delivery_price":53.7496}`).

**Data.** Published 1 s DVOL, `data/raw/BTC/r1/2026-11-25.csv.gz` (verified identical to the live REST capture
`data/live/2026-11-25/dvol-BTC.ndjson`, 0 diffs over `[07:00, 08:00)` UTC). 3,594 of the 3,600 seconds
07:00:00–07:59:59 are present; missing: `07:00:35`, `07:15:44`, `07:31:05`, `07:45:21`, `07:59:52`, `07:59:56` UTC.
Full option-chain rebuild and ETH comparison are in [REPORT.md](../REPORT.md).

**Assumed rule (main number).** Arithmetic mean of the 1 s close at every timestamp $t$ with
`07:00:00 <= t < 08:00:00` UTC, missing seconds skipped (not filled).

| Rule / Series | Points | TWAP | minus 53.7496 |
|---|---:|---:|---:|
| 1 s, `[07:00:00, 08:00:00)`, skip missing (main) | 3,594 | 53.750248 | +0.000648 |
| 1 s, `[07:00:00, 08:00:00)`, forward-fill missing | 3,600 | 53.750494 | +0.000894 |
| 1 s, `(07:00:00, 08:00:00]`, skip missing | 3,594 | 53.750545 | +0.000945 |
| 1 s, `[07:00:00, 08:00:00]`, skip missing | 3,595 | 53.750434 | +0.000834 |
| 4 s from 07:00:00, `[07:00, 08:00)`, skip missing | 897 | 53.748930 | −0.000670 |
| 4 s from 07:00:04, `(07:00, 08:00]`, skip missing | 897 | 53.750123 | +0.000523 |
| Reconstructed `EMA(a, 240)` from live quotes (`t_server`) | 3,594 | 53.749363 | −0.000237 |
| Reconstructed `EMA(a, 240)` from live quotes (`t_req`) | 3,594 | 53.748479 | −0.001121 |
| Reconstructed `DVOL.Raw` (no EMA smoothing) | 3,594 | 53.784198 | +0.034598 |

**Result.** All six published sampling rules sit within 0.00052–0.00095 vol points of `53.7496`, well below the
published 0.01 rounding (±0.005 per tick). As on 2026-10-28, this window cannot separate 1 s from 4 s sampling or
open vs. closed endpoints. However, because BTC DVOL climbed +1.07 vol points across the hour (53.35 → 54.42),
unsmoothed `DVOL.Raw` sits +0.0346 above delivery while `EMA(a, 240)` lands within −0.0002 to −0.0011 — confirming
that futures settlement averages the EMA-smoothed index.

Computed with `scripts/analyze_settlement_2026_11_25.py` (`results/nov25_summary.json`).

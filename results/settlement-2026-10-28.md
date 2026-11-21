# DVOL futures settlement check, 2026-10-28 (BTC)

**Published delivery price: 37.297.** Source: Deribit `public/get_delivery_prices?index_name=btcdvol_usdc`,
fetched 2026-11-21 03:31 UTC (`{"date":"2026-10-28","delivery_price":37.297}`; earlier settlements in the same
response carry 4 decimals, e.g. 35.5011, so this one is read as 37.2970 with the trailing zero dropped; that is an
inference, a 3-decimal value would print the same).

**Data.** Published 1 s DVOL, `data/raw/BTC/r1/2026-10-28.csv.gz` (`get_volatility_index_data`, resolution 1,
fetched 2026-11-21; rows are flat OHLC, open = close). 3596 of the 3600 seconds 07:00:00-07:59:59 are present;
missing: 07:10:02, 07:26:01, 07:42:12, 07:57:54 UTC.

**Assumed rule (main number).** Arithmetic mean of the 1 s close at every timestamp t with
07:00:00 <= t < 08:00:00 UTC, missing seconds skipped (not filled).

| Rule | Points | TWAP | minus 37.2970 |
|---|---|---|---|
| 1 s, [07:00:00, 08:00:00), skip missing (main) | 3596 | 37.296835 | -0.000165 |
| 1 s, [07:00:00, 08:00:00), forward-fill missing | 3600 | 37.296833 | -0.000167 |
| 1 s, (07:00:00, 08:00:00], skip missing | 3596 | 37.296796 | -0.000204 |
| 4 s from 07:00:00, [07:00, 08:00), skip missing | 899 | 37.296908 | -0.000092 |
| 4 s from 07:00:04, (07:00, 08:00], skip missing | 899 | 37.296752 | -0.000248 |

**Result.** Every rule rounds to 37.297 at 3 decimals; none reproduces 37.2970 at 4 decimals (they give
37.2968-37.2969). The gap, 0.0001-0.00025 vol points, is far below the published index's 0.01 rounding
(brief: ±0.005 per point), so Deribit averaging unrounded internal DVOL values is not excluded (nor are other sampling or source differences), and
this day cannot tell 1 s from 4 s sampling or the window's end convention apart. The settlement rule's
sampling interval stays unverified (brief, section on DVOL futures).

Computed with `scripts/settlement_twap.py` over the CSV above. The 4 s (07:00, 08:00] row was corrected on 2026-11-21:
the first version sampled from 07:00:01, not 07:00:04 (37.296841).

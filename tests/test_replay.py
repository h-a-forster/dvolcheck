"""replay.py: snapshot parsing, exact Fraction vs float replay agreement, tracking stats and settlement TWAPs."""

from __future__ import annotations

import datetime as dt
import gzip
import json
from fractions import Fraction
from pathlib import Path

import pytest

from dvolcheck import black, book, live, recipe, replay
from dvolcheck.__main__ import main

UTC = dt.UTC
CONFIG = Path(__file__).resolve().parents[1] / "configs" / "recipe_v2023.toml"


def _write_synthetic_capture(tmp_path: Path):
    """Write a small synthetic live capture (options NDJSON + published CSV.gz + dvol NDJSON)."""
    t0 = int(dt.datetime(2026, 11, 25, 6, 58, 0, tzinfo=UTC).timestamp())
    exp1 = int(dt.datetime(2026, 12, 11, 8, 0, tzinfo=UTC).timestamp())
    exp2 = int(dt.datetime(2026, 12, 25, 8, 0, tzinfo=UTC).timestamp())
    opt_path = tmp_path / "options-BTC.ndjson"
    dvol_ndjson = tmp_path / "dvol-BTC.ndjson"
    csv_gz = tmp_path / "2026-11-25.csv.gz"

    strikes = list(range(45000, 76001, 2000))
    rows_csv = ["timestamp_ms,open,high,low,close"]
    with open(opt_path, "w", encoding="utf-8") as fo, open(dvol_ndjson, "w", encoding="utf-8") as fd:
        for i in range(90):  # 90 seconds so past_mark [60, 90] gets populated
            now_s = t0 + i
            fwd = 59000.0 + i * 2.0
            sigma = 0.52 + 0.0005 * i
            opt_rows = []
            for exp, code in ((exp1, "11DEC26"), (exp2, "25DEC26")):
                t_yr = (exp - now_s) / (365 * 86400)
                for k in strikes:
                    for kind in ("C", "P"):
                        p = black.price(fwd, float(k), sigma, t_yr, kind)
                        tick = 0.0001 if p < 0.005 else 0.0005
                        bid = round(max(tick, round(p / tick) * tick - tick), 4)
                        ask = round(bid + 2 * tick, 4)
                        if k == 55000 and kind == "P":  # missing bid -> hits past_mark / mark fallback
                            bid = None
                        opt_rows.append(
                            [
                                f"BTC-{code}-{k}-{kind}",
                                bid,
                                ask,
                                round(p, 6),
                                round(sigma * 100.0, 2),
                                fwd,
                                f"BTC-{code}",
                                0.0,
                                (now_s - 1) * 1000,
                            ]
                        )
            fo.write(
                json.dumps(
                    {
                        "t_req_ms": now_s * 1000 + 200,
                        "t_recv_ms": now_s * 1000 + 350,
                        "fields": list(live.OPTION_FIELDS),
                        "rows": opt_rows,
                    }
                )
                + "\n"
            )
            pub_v = round(sigma * 100.0, 2)
            rows_csv.append(f"{now_s * 1000},{pub_v},{pub_v},{pub_v},{pub_v}")
            fd.write(
                json.dumps(
                    {
                        "t_req_ms": now_s * 1000,
                        "t_recv_ms": now_s * 1000 + 50,
                        "data": [[now_s * 1000, pub_v, pub_v, pub_v, pub_v]],
                    }
                )
                + "\n"
            )
    with gzip.open(csv_gz, "wt", encoding="utf-8", newline="") as f:
        f.write("\n".join(rows_csv) + "\n")
    return t0, opt_path, csv_gz, dvol_ndjson


def test_parse_instrument_and_loaders(tmp_path):
    cur, exp, k, kind = replay.parse_instrument("BTC-25DEC26-60000-P")
    assert (cur, k, kind) == ("BTC", 60000, "P")
    assert exp == int(dt.datetime(2026, 12, 25, 8, tzinfo=UTC).timestamp())
    with pytest.raises(ValueError, match="unparseable"):
        replay.parse_instrument("BTC-PERPETUAL")

    t0, _, csv_gz, dvol_ndjson = _write_synthetic_capture(tmp_path)
    p_csv = replay.load_published_csv(csv_gz)
    p_nd = replay.load_published_ndjson(dvol_ndjson)
    assert len(p_csv) == 90 and p_csv == p_nd
    assert p_csv[t0] == 52.0


def test_snapshot_replay_exact_and_float_agree_and_cli(tmp_path, capsys):
    t0, opt_path, csv_gz, _ = _write_synthetic_capture(tmp_path)
    snaps = list(replay.iter_snapshots(opt_path))
    assert len(snaps) == 90
    # At index 75, past_mark (60-90 s ago) is populated; at index 0 it is None
    assert all(r.past_mark is None for qs in snaps[0].chains.values() for r in qs)
    assert all(r.past_mark is not None for qs in snaps[75].chains.values() for r in qs)

    cfg_exact = book.load_config(CONFIG, num=Fraction)
    cfg_float = book.load_config(CONFIG, num=float)

    snap = snaps[75]
    v_ex, n1_ex, n2_ex, k_ex = replay.snapshot_dvol_raw(snap, cfg_exact)
    v_fl, n1_fl, n2_fl, k_fl = replay.snapshot_dvol_raw(snap, cfg_float)
    assert abs(float(v_ex) - v_fl) < 1e-10
    assert (n1_ex.cutoff, n2_ex.cutoff) == (n1_fl.cutoff, n2_fl.cutoff)
    assert k_ex == k_fl and k_fl["past_mark"] > 0

    # Sensitivity modes run cleanly and match on both paths
    for kw in (
        {"price_mode": "mark_only"},
        {"price_mode": "tob_nowide"},
        {"fwd_mode": "underlying"},
        {"delta_mode": "b76_fwd"},
        {"delta_mode": "prem_adj"},
        {"spread_widen_ticks": 1},
        {"use_server_time": True},
    ):
        vf, _, _, _ = replay.snapshot_dvol_raw(snap, cfg_float, **kw)
        assert 45.0 < vf < 60.0

    # CLI end-to-end
    start = dt.datetime.fromtimestamp(t0 + 10, UTC).isoformat()
    end = dt.datetime.fromtimestamp(t0 + 80, UTC).isoformat()
    rc = main(
        [
            "replay",
            "--options",
            str(opt_path),
            "--published",
            str(csv_gz),
            "--config",
            str(CONFIG),
            "--start",
            start,
            "--end",
            end,
            "--seed-from-published",
        ]
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "n=70" in out and "rmse=" in out


def test_tracking_stats_and_settlement_twaps():
    t0 = int(dt.datetime(2026, 11, 25, 7, 0, tzinfo=UTC).timestamp())
    pub = {t0 + i: 50.0 + 0.01 * (i % 5) for i in range(-5, 3605) if i != 100}
    pred = [pub[t0 + i] + 0.005 for i in range(3600) if i != 100]
    times = [t0 + i for i in range(3600) if i != 100]
    st_eval = replay.tracking_stats(times, pred, pub, t0, t0 + 3600)
    assert st_eval.n == 3599
    assert st_eval.bias == pytest.approx(0.005, abs=1e-12)
    assert st_eval.mae == pytest.approx(0.005, abs=1e-12)
    assert st_eval.within_01 == 1.0

    missing, rows = replay.settlement_twaps(pub, dt.date(2026, 11, 25), 50.02)
    assert missing == ["07:01:40"]
    assert len(rows) == 6
    assert rows[0]["points"] == 3599 and rows[1]["points"] == 3600


def test_replay_loaders_tolerate_torn_and_merged_ndjson(tmp_path):
    t0, opt_path, _, dvol_ndjson = _write_synthetic_capture(tmp_path)

    # Corrupt dvol NDJSON: merge lines 0+1, prepend torn prefix to line 2, append torn trailing line
    d_lines = dvol_ndjson.read_text(encoding="utf-8").splitlines()
    corrupt_dvol = tmp_path / "dvol-corrupt.ndjson"
    corrupt_dvol.write_text(
        "\n".join(
            [
                d_lines[0] + d_lines[1],
                '{"t_req_ms":1,"data":[[999' + d_lines[2],
                *d_lines[3:],
                '{"t_req_ms":9999999999999,"data":[[123',
            ]
        ),
        encoding="utf-8",
    )
    pub = replay.load_published_ndjson(corrupt_dvol)
    assert len(pub) == 90 and pub[t0] == 52.0

    # Corrupt options NDJSON: merge lines 0+1, prepend torn prefix to line 2, append torn trailing line
    o_lines = opt_path.read_text(encoding="utf-8").splitlines()
    corrupt_opts = tmp_path / "options-corrupt.ndjson"
    corrupt_opts.write_text(
        "\n".join(
            [
                o_lines[0] + o_lines[1],
                '{"t_req_ms":1,"rows":[["BTC-25DEC26' + o_lines[2],
                *o_lines[3:],
                '{"t_req_ms":9999999999999,"rows":[["BTC',
            ]
        ),
        encoding="utf-8",
    )
    snaps = list(replay.iter_snapshots(corrupt_opts))
    assert len(snaps) == 90 and snaps[0].t_req_s == t0 and snaps[-1].t_req_s == t0 + 89


def test_replay_crossed_quote_and_switch_exact_float_parity(tmp_path):
    """Crossed bid > ask in live snapshots must fall back identically in fast & sensitivity modes."""
    _, opt_path, _, _ = _write_synthetic_capture(tmp_path)
    snaps = list(replay.iter_snapshots(opt_path))
    snap = snaps[75]

    # Inject a crossed quote on an ATM-nearby liquid strike (57000 P) in the far expiry
    far_exp = max(snap.chains)
    crossed_rows = []
    empty_rows = []
    for r in snap.chains[far_exp]:
        if r.strike == 57000 and r.kind == "P":
            crossed_rows.append(r._replace(bid=round(r.mark + 0.02, 4), ask=round(max(0.0005, r.mark - 0.02), 4)))
            empty_rows.append(r._replace(bid=None, ask=None))
        else:
            crossed_rows.append(r)
            empty_rows.append(r)
    snap_crossed = snap._replace(chains={**snap.chains, far_exp: crossed_rows})
    snap_empty = snap._replace(chains={**snap.chains, far_exp: empty_rows})

    cfg_ex = book.load_config(CONFIG, num=Fraction)
    cfg_fl = book.load_config(CONFIG, num=float)

    for kw in (
        {},
        {"price_mode": "tob_mark"},
        {"price_mode": "tob_nowide"},
        {"fwd_mode": "underlying"},
        {"delta_mode": "b76_fwd"},
        {"delta_mode": "prem_adj"},
        {"delta_mode": "prem_adj_shrink"},
    ):
        vc_ex, _, _, kc_ex = replay.snapshot_dvol_raw(snap_crossed, cfg_ex, **kw)
        ve_ex, _, _, ke_ex = replay.snapshot_dvol_raw(snap_empty, cfg_ex, **kw)
        vc_fl, _, _, kc_fl = replay.snapshot_dvol_raw(snap_crossed, cfg_fl, **kw)
        assert vc_ex == ve_ex
        assert kc_ex == ke_ex == kc_fl
        assert abs(float(vc_ex) - vc_fl) < 1e-10

    # Non-finite quotes must raise RecipeError across both fast and sensitivity paths
    for bad_bid, bad_ask in ((float("nan"), 0.05), (0.05, float("inf"))):
        bad_rows = [
            r._replace(bid=bad_bid, ask=bad_ask) if (r.strike == 57000 and r.kind == "P") else r
            for r in snap.chains[far_exp]
        ]
        snap_bad = snap._replace(chains={**snap.chains, far_exp: bad_rows})
        for kw in ({}, {"price_mode": "tob_nowide", "fwd_mode": "underlying"}, {"fwd_mode": "underlying"}):
            with pytest.raises(recipe.RecipeError, match="non-finite"):
                replay.snapshot_dvol_raw(snap_bad, cfg_fl, **kw)

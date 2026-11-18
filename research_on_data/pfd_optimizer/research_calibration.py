#!/usr/bin/env python3
"""Per-symbol calibration with an honest first-half / second-half split.

For each symbol:
  - first half  : select the best pure-pz config on a small grid
                  (W, sigma, confirm, TP, SL, hold), constrained by min trades;
  - second half : evaluate the selected config OUT OF SAMPLE (never used);
  - also evaluate the fixed BTC config on both halves as a baseline.

This answers whether alts work with their OWN parameters or the edge is BTC-only.

Purge between halves = max hold (24h), so no train label overlaps the test.
"""
from __future__ import annotations

import argparse
import gc
import time
from itertools import product
from pathlib import Path

import numpy as np
import pandas as pd

from pfd_optimizer.data_loader import df_to_arrays, load_aggregated_1s
from pfd_optimizer.pfd_indicator import (
    aggregate_intervals,
    compute_pfd_components,
    compute_signals_from_components,
)
from pfd_optimizer.backtest import run_backtest

DAY_MS = 86_400_000
W_LIST = [120, 360]
SIGMA_LIST = [2.0, 2.5, 3.0, 3.5]
CONFIRM_LIST = [0, 1]
TP_LIST = [0.02, 0.05]
SL_LIST = [0.005, 0.01, 0.02]
HOLD_LIST = [43200, 86400]
FIXED = dict(W=120, sigma=3.0, confirm=0, TP=0.05, SL=0.01, hold=86400)
FEE_BPS = 16.0


def bt(sig, arrays, ts_int, px_int, tp, sl, hold, start, end):
    mask = (ts_int >= start) & (ts_int <= end) & (sig != 0)
    idx = np.flatnonzero(mask)
    if len(idx) == 0:
        return {"n": 0, "net": 0.0, "mean": 0.0, "win": 0.0, "dd": 0.0, "pf": 0.0}
    res = run_backtest(ts_int[idx], sig[idx], px_int[idx], arrays,
                       tp, sl, hold, fee_bps=FEE_BPS, conservative_intrabar=True,
                       start_ts=start, end_ts=end, max_gap_sec=3600.0)
    p = res.pnl_pct
    if len(p) == 0:
        return {"n": 0, "net": 0.0, "mean": 0.0, "win": 0.0, "dd": 0.0, "pf": 0.0}
    eq = np.concatenate(([0.0], np.cumsum(p)))
    dd = float((np.maximum.accumulate(eq) - eq).max())
    gp = float(p[p > 0].sum())
    gl = -float(p[p < 0].sum())
    pf = gp / gl if gl > 1e-12 else (999.0 if gp > 0 else 0.0)
    return {"n": int(len(p)), "net": float(p.sum()), "mean": float(p.mean()),
            "win": float((p > 0).mean()), "dd": dd, "pf": float(pf)}


def process_symbol(path: Path):
    df1 = load_aggregated_1s(path)
    arrays = df_to_arrays(df1)
    dint = aggregate_intervals(df1, 60)
    comps = {W: compute_pfd_components(dint, W, "vwap", max_gap_sec=3600.0) for W in W_LIST}
    signals = {}
    for W, sigma, confirm in product(W_LIST, SIGMA_LIST, CONFIRM_LIST):
        signals[(W, sigma, confirm)] = compute_signals_from_components(
            dint, comps[W], sigma, signal_mode="momentum",
            confirm_intervals=confirm, trend_ema_span=0, direction="both",
            pz_weight=1.0, intz_weight=0.0,
        )
    ts_int = dint["close_last_ts"].to_numpy(np.int64)
    px_int = dint["close_last"].to_numpy(np.float64)
    del df1, dint, comps
    gc.collect()
    return arrays, ts_int, px_int, signals


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--data-root", default="../data_loader")
    ap.add_argument("--symbols", default="BTCUSDT,ETHUSDT,SOLUSDT,BNBUSDT,XRPUSDT")
    ap.add_argument("--min-trades", type=int, default=20)
    ap.add_argument("--out", default="output/research/calibration")
    args = ap.parse_args()

    root = Path(__file__).resolve().parent / args.data_root
    symbols = [s.strip() for s in args.symbols.split(",") if s.strip()]
    rows = []
    t0 = time.time()
    for sym in symbols:
        path = root / sym / "aggregate_1s.csv"
        if not path.exists():
            print(f"{sym}: missing, skip", flush=True)
            continue
        ts = time.time()
        arrays, ts_int, px_int, signals = process_symbol(path)
        ts_min, ts_max = int(arrays["ts"].min()), int(arrays["ts"].max())
        d0, dmax = ts_min // DAY_MS, ts_max // DAY_MS
        mid_day = d0 + (dmax - d0 + 1) // 2
        mid_ts = mid_day * DAY_MS
        purge = max(HOLD_LIST) * 1000
        tr_s, tr_e = ts_min, mid_ts - purge - 1
        te_s, te_e = mid_ts, ts_max

        # select on train
        best = None
        for W, sigma, confirm, tp, sl, hold in product(
                W_LIST, SIGMA_LIST, CONFIRM_LIST, TP_LIST, SL_LIST, HOLD_LIST):
            m = bt(signals[(W, sigma, confirm)], arrays, ts_int, px_int,
                   tp, sl, hold, tr_s, tr_e)
            if m["n"] >= args.min_trades and m["pf"] >= 1.0 and m["mean"] > 0:
                if best is None or m["mean"] > best["train"]["mean"]:
                    best = {"cfg": dict(W=W, sigma=sigma, confirm=confirm,
                                        TP=tp, SL=sl, hold=hold),
                            "train": m}
        if best is None:
            best = {"cfg": FIXED, "train": bt(signals[(FIXED["W"], FIXED["sigma"], FIXED["confirm"])],
                                              arrays, ts_int, px_int, FIXED["TP"], FIXED["SL"],
                                              FIXED["hold"], tr_s, tr_e)}
        c = best["cfg"]
        test = bt(signals[(c["W"], c["sigma"], c["confirm"])], arrays, ts_int, px_int,
                  c["TP"], c["SL"], c["hold"], te_s, te_e)

        # fixed BTC config baseline on the same windows
        fsig = signals[(FIXED["W"], FIXED["sigma"], FIXED["confirm"])]
        f_train = bt(fsig, arrays, ts_int, px_int, FIXED["TP"], FIXED["SL"], FIXED["hold"], tr_s, tr_e)
        f_test = bt(fsig, arrays, ts_int, px_int, FIXED["TP"], FIXED["SL"], FIXED["hold"], te_s, te_e)

        rows.append({
            "symbol": sym,
            "sel_W": c["W"], "sel_sigma": c["sigma"], "sel_confirm": c["confirm"],
            "sel_TP": c["TP"], "sel_SL": c["SL"], "sel_hold_h": c["hold"] / 3600,
            "train_n": best["train"]["n"], "train_mean": best["train"]["mean"],
            "train_net": best["train"]["net"], "train_pf": best["train"]["pf"],
            "test_n": test["n"], "test_mean": test["mean"], "test_net": test["net"],
            "test_win": test["win"], "test_dd": test["dd"],
            "fixed_train_net": f_train["net"], "fixed_test_net": f_test["net"],
            "fixed_test_n": f_test["n"], "fixed_test_mean": f_test["mean"],
            "test_minus_fixed": test["net"] - f_test["net"],
        })
        print(f"{sym}: sel=W{c['W']}/s{c['sigma']}/c{c['confirm']}/TP{c['TP']}/SL{c['SL']}/{c['hold']//3600}h "
              f"train(n={best['train']['n']},mean={best['train']['mean']:+.3f}%) -> "
              f"TEST(n={test['n']},net={test['net']:+.2f}%,mean={test['mean']:+.3f}%) | "
              f"fixed TEST net={f_test['net']:+.2f}% ({time.time()-ts:.0f}s)", flush=True)
        del arrays, signals
        gc.collect()

    outdir = Path(args.out)
    outdir.mkdir(parents=True, exist_ok=True)
    df = pd.DataFrame(rows)
    df.to_csv(outdir / "calibration.csv", index=False)
    pd.set_option("display.width", 280)
    pd.set_option("display.max_columns", 60)
    print("\n=== PER-SYMBOL CALIBRATION: train(first half) -> OOS test(second half) ===")
    cols = ["symbol", "sel_W", "sel_sigma", "sel_confirm", "sel_TP", "sel_SL", "sel_hold_h",
            "train_n", "train_mean", "train_net", "test_n", "test_net", "test_mean",
            "test_win", "test_dd", "fixed_test_net", "test_minus_fixed"]
    print(df[cols].round(3).to_string(index=False))
    print(f"\nelapsed {time.time()-t0:.0f}s -> {outdir}")


if __name__ == "__main__":
    main()

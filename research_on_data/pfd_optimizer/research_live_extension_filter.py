#!/usr/bin/env python3
"""Live variant provenance + "don't chase" (max-extension) filter test.

Live config: W120, sigma3.0, confirm1, intz_weight=1.0 (comb=pz-intz),
vol_window720, vol_ratio>=0.8, TP2%, SL0.5%, hold24h, fee16bps.

Hypothesis: skip continuation signals when the prior move in the signal
direction is already too large (max-extension), i.e. "don't chase".

Filters (direction-aware, skip if sig * ext > M):
  ema120/ema360 distance from EMA
  move over 2h (W=120 intervals) and 24h
  normalized momentum pz
References: aligned EMA filter (what the grid tested) and no filter.
"""
from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd

from pfd_optimizer.data_loader import df_to_arrays, load_aggregated_1s
from pfd_optimizer.pfd_indicator import (
    aggregate_intervals, compute_pfd_components,
    compute_regime_features, compute_signals_from_components,
)
from pfd_optimizer.backtest import run_backtest

DAY_MS = 86_400_000
W, SIGMA, CONFIRM = 120, 3.0, 1
TP, SL, HOLD, FEE = 0.02, 0.005, 86400, 16.0
INIT_TRAIN, TEST_LEN, STEP = 90, 45, 45


def folds_for(ts):
    d0, dmax = int(ts.min()) // DAY_MS, int(ts.max()) // DAY_MS
    out, k = [], 0
    while True:
        sd = d0 + INIT_TRAIN + k * STEP
        if sd * DAY_MS >= ts.max():
            break
        ed = min(dmax + 1, sd + TEST_LEN)
        out.append((sd * DAY_MS, ed * DAY_MS - 1))
        k += 1
    return out


def evaluate(sig, arrays, ts_int, px_int, folds):
    nets, ns, wins, pnls = [], [], [], []
    reasons = {"tp": 0, "sl": 0, "timeout": 0}
    for (ts_s, ts_e) in folds:
        idx = np.flatnonzero((ts_int >= ts_s) & (ts_int <= ts_e) & (sig != 0))
        if len(idx) == 0:
            nets.append(0.0); ns.append(0); wins.append(0.0); continue
        res = run_backtest(ts_int[idx], sig[idx], px_int[idx], arrays, TP, SL, HOLD,
                           fee_bps=FEE, conservative_intrabar=True,
                           start_ts=ts_s, end_ts=ts_e, max_gap_sec=3600.0)
        p = res.pnl_pct
        if len(p) == 0:
            nets.append(0.0); ns.append(0); wins.append(0.0); continue
        nets.append(float(p.sum())); ns.append(int(len(p))); wins.append(float((p > 0).mean()))
        pnls.append(p)
        for r in res.exit_reason:
            if r in reasons:
                reasons[r] += 1
    nets = np.array(nets); ns = np.array(ns); wins = np.array(wins)
    eq = np.concatenate(([0.0], np.cumsum(nets)))
    dd = float((np.maximum.accumulate(eq) - eq).max())
    pnl = np.concatenate(pnls) if pnls else np.array([])
    top5 = 0.0
    if len(pnl) >= 5 and pnl.sum() != 0:
        top5 = float(np.sort(pnl)[::-1][:5].sum() / pnl.sum() * 100.0)
    h = len(nets) // 2
    return {"total_net": float(nets.sum()), "mean_trade": float(pnl.mean()) if len(pnl) else 0.0,
            "trades": int(ns.sum()), "win": float(np.average(wins, weights=ns)) if ns.sum() else 0.0,
            "prof_folds": float((nets > 0).mean() * 100), "dd": dd, "top5": top5,
            "half1": float(nets[:h].sum()), "half2": float(nets[h:].sum()),
            "tp": reasons["tp"], "sl": reasons["sl"], "to": reasons["timeout"]}


def main() -> None:
    data = "../data_loader/BTCUSDT/aggregate_1s.csv"
    outdir = Path("output/research/live_extension_filter"); outdir.mkdir(parents=True, exist_ok=True)

    df1 = load_aggregated_1s(data)
    arrays = df_to_arrays(df1)
    dint = aggregate_intervals(df1, 60)
    comp = compute_pfd_components(dint, W, "vwap", max_gap_sec=3600.0)
    vr = compute_regime_features(dint, comp, price_source="vwap", vol_window=720,
                                 max_gap_sec=3600.0)["vol_ratio"]
    sig0 = compute_signals_from_components(
        dint, comp, SIGMA, signal_mode="momentum", confirm_intervals=CONFIRM,
        trend_ema_span=0, direction="both", pz_weight=1.0, intz_weight=1.0,
        vol_window=720, vol_ratio_min=0.8, vol_ratio_max=1e9, vol_ratio=vr,
    )
    ts_int = dint["close_last_ts"].to_numpy(np.int64)
    px_int = dint["close_last"].to_numpy(np.float64)
    p = dint["vwap_last"].to_numpy(float)
    s = pd.Series(p)
    ema120 = s.ewm(span=120, adjust=False).mean().to_numpy()
    ema360 = s.ewm(span=360, adjust=False).mean().to_numpy()
    move2h = (s / s.shift(W) - 1.0).to_numpy()
    move1d = (s / s.shift(1440) - 1.0).to_numpy()
    pz = comp["pz"]
    folds = folds_for(arrays["ts"])

    def filt(ext, M):
        s2 = sig0.copy()
        skip = (sig0 != 0) & (sig0 * ext > M)
        s2[skip] = 0
        return s2

    variants = {"base_live": sig0}
    for M in [0.005, 0.01, 0.015, 0.02, 0.03]:
        variants[f"ema120_max_{M*100:g}%"] = filt(p / ema120 - 1.0, M)
    for M in [0.01, 0.02, 0.03, 0.05]:
        variants[f"ema360_max_{M*100:g}%"] = filt(p / ema360 - 1.0, M)
    for M in [0.01, 0.02, 0.03, 0.05]:
        variants[f"move2h_max_{M*100:g}%"] = filt(move2h, M)
    for M in [0.02, 0.03, 0.05, 0.08]:
        variants[f"move1d_max_{M*100:g}%"] = filt(move1d, M)
    for M in [4.0, 5.0, 6.0, 8.0]:
        variants[f"pz_max_{M:g}"] = filt(pz, M)
    # reference: aligned EMA filter (what the grid tested)
    s_al = sig0.copy()
    s_al[((sig0 == 1) & (p <= ema120)) | ((sig0 == -1) & (p >= ema120))] = 0
    variants["aligned_ema120"] = s_al

    rows = []
    for name, sig in variants.items():
        m = evaluate(sig, arrays, ts_int, px_int, folds)
        rows.append({"variant": name, **m})
    df = pd.DataFrame(rows)
    df.to_csv(outdir / "live_extension_filters.csv", index=False)

    pd.set_option("display.width", 260); pd.set_option("display.max_columns", 40)
    print("=== LIVE config (TP2/SL0.5/24h) + max-extension ('don't chase') filters ===")
    print(df.round(3).to_string(index=False))
    print(f"\n-> {outdir}")


if __name__ == "__main__":
    main()

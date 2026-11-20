#!/usr/bin/env python3
"""Coarse regime-conditioned selection test.

Uses the same 2-year cache, grid, blocks and test matrix as
research_horizon_2y.py.  For H=90 (optionally H too) it compares:

  - standard selection on the whole H-day window;
  - selection only on training trades from the same coarse trend regime
    (bear / range / bull);
  - selection only on training trades from the same volatility regime
    (low / high).

The regime of the test block is known at its start (causal labels), so this is
a valid "train on similar history" experiment.
"""
from __future__ import annotations

import argparse
import os
import time
from pathlib import Path

import numpy as np
import pandas as pd

import research_horizon_2y as hz

DAY_MS = 86400000


def regime_ids(entry_ts: np.ndarray, starts: np.ndarray, labels: np.ndarray) -> np.ndarray:
    idx = np.searchsorted(starts, entry_ts, side="right") - 1
    idx = np.clip(idx, 0, len(labels) - 1)
    return labels[idx]


def worker(args):
    H, block_idx = args
    start, end = hz.BLOCKS[block_idx]
    train_start = start - H * DAY_MS
    train_end = start - 1
    min_all = 8
    min_sub = 4
    test_trend = int(hz.TREND_AT_BLOCK[block_idx])
    test_vol = int(hz.VOL_AT_BLOCK[block_idx])

    best = {"all": None, "trend": None, "vol": None}
    for ci, cfg in enumerate(hz.CONFIGS):
        res = hz.window_backtest(cfg, train_start, train_end)
        if res is None:
            continue
        pnl = res.pnl_pct
        if not len(pnl):
            continue
        m = hz.fast_metrics(pnl)
        if (m["trades"] >= min_all and m["pf"] >= 1.0 and m["dd"] <= 20.0
                and m["exp"] > 0.0):
            if best["all"] is None or m["exp"] > best["all"][0]:
                best["all"] = (m["exp"], ci)
        tr = regime_ids(res.entry_ts, hz.DAY_START, hz.TREND_ID)
        vr = regime_ids(res.entry_ts, hz.DAY_START, hz.VOL_ID)
        for key, mask, mt in [("trend", tr == test_trend, min_sub),
                              ("vol", vr == test_vol, min_sub)]:
            if mask.sum() < mt:
                continue
            ms = hz.fast_metrics(pnl[mask])
            if (ms["trades"] >= mt and ms["pf"] >= 1.0 and ms["dd"] <= 20.0
                    and ms["exp"] > 0.0):
                if best[key] is None or ms["exp"] > best[key][0]:
                    best[key] = (ms["exp"], ci)

    out = dict(H=H, block=block_idx, test_trend=test_trend, test_vol=test_vol)
    for key in ["all", "trend", "vol"]:
        b = best[key]
        out[f"{key}_ci"] = b[1] if b is not None else -1
        out[f"{key}_fallback"] = b is None
    return out


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--cache", default="cache_2y")
    p.add_argument("--dir", default="output/research/horizon_2y")
    p.add_argument("--out", default="output/research/horizon_2y")
    p.add_argument("--H", type=int, default=90)
    p.add_argument("--workers", type=int, default=max(1, min(14, os.cpu_count() or 1)))
    args = p.parse_args()

    d = Path(args.dir)
    bars = np.load(Path(args.cache) / "bars60.npz")
    hz.BARS = pd.DataFrame({k: bars[k] for k in bars.files})
    del bars
    hz.TS1 = np.load(Path(args.cache) / "ts.npy")
    hz.HIGH1 = np.load(Path(args.cache) / "high.npy")
    hz.LOW1 = np.load(Path(args.cache) / "low.npy")
    hz.CLOSE1 = np.load(Path(args.cache) / "close.npy")
    hz.ARRAYS_1S = {"ts": hz.TS1, "high": hz.HIGH1, "low": hz.LOW1, "close": hz.CLOSE1}
    hz.ARRAYS_1S["gap_positions_3600"] = np.flatnonzero(
        (hz.TS1[1:] - hz.TS1[:-1]) > int(3600 * 1000)
    )

    signal_keys, hz.CONFIGS = hz.build_grid()
    signals = hz.compute_signals(signal_keys)
    ts_bars = hz.BARS["close_last_ts"].to_numpy(np.int64)
    px_bars = hz.BARS["close_last"].to_numpy(np.float64)
    hz.SIG_SPARSE = []
    for sig in signals:
        idx = np.flatnonzero(sig != 0)
        hz.SIG_SPARSE.append((ts_bars[idx], sig[idx].astype(np.int8), px_bars[idx]))
    del signals

    # Rebuild blocks exactly as in the main script.
    start_day = int(hz.TS1[0]) // DAY_MS
    end_day = int(hz.TS1[-1]) // DAY_MS
    oos_start = start_day + 180
    n_blocks = (end_day - oos_start + 1) // 6
    hz.BLOCKS = [((oos_start + 6 * b) * DAY_MS, (oos_start + 6 * (b + 1)) * DAY_MS - 1)
                 for b in range(n_blocks)]

    reg = pd.read_csv(d / "regime_labels.csv", parse_dates=["day"])
    day_first = int(reg["day"].iloc[0].value // 10**6) // DAY_MS
    hz.DAY_START = (day_first + np.arange(len(reg))) * DAY_MS
    hz.TREND_ID = reg["trend_reg"].to_numpy(np.int8)
    hz.VOL_ID = reg["vol_reg"].to_numpy(np.int8)
    hz.TREND_AT_BLOCK = [int(hz.TREND_ID[((s // DAY_MS) - day_first)]) for s, _ in hz.BLOCKS]
    hz.VOL_AT_BLOCK = [int(hz.VOL_ID[((s // DAY_MS) - day_first)]) for s, _ in hz.BLOCKS]

    test_mat = np.load(d / "test_matrix.npy")
    tasks = [(args.H, b) for b in range(len(hz.BLOCKS))]
    t0 = time.time()
    from multiprocessing import Pool
    rows = []
    with Pool(args.workers) as pool:
        for r in pool.imap_unordered(worker, tasks, chunksize=1):
            rows.append(r)
    rows.sort(key=lambda r: r["block"])
    df = pd.DataFrame(rows)
    for key in ["all", "trend", "vol"]:
        df[f"{key}_test_net"] = [
            test_mat[int(ci), int(b), 0] if int(ci) >= 0 else 0.0
            for ci, b in zip(df[f"{key}_ci"], df["block"])
        ]
        df[f"{key}_test_trades"] = [
            test_mat[int(ci), int(b), 1] if int(ci) >= 0 else 0.0
            for ci, b in zip(df[f"{key}_ci"], df["block"])
        ]
    df.to_csv(Path(args.out) / f"coarse_regime_H{args.H}.csv", index=False)

    # Percentile of the selected config on its test block.
    for key in ["all", "trend", "vol"]:
        pct = []
        for _, r in df.iterrows():
            ci = int(r[f"{key}_ci"])
            if ci < 0:
                pct.append(np.nan)
                continue
            col = test_mat[:, int(r["block"]), 0]
            pct.append(float(np.mean(col < col[ci])) * 100)
        df[f"{key}_pct"] = pct

    print(f"H={args.H} done in {time.time() - t0:.1f}s")
    for key in ["all", "trend", "vol"]:
        net = df[f"{key}_test_net"]
        pct = df[f"{key}_pct"]
        print(f"  {key:6s}: mean {net.mean():+.3f}% median {net.median():+.3f}% "
              f"prof {(net > 0).mean() * 100:5.1f}% pct {pct.mean():5.1f} "
              f"fallback {df[f'{key}_fallback'].mean() * 100:5.1f}%")
    df.to_csv(Path(args.out) / f"coarse_regime_H{args.H}.csv", index=False)


if __name__ == "__main__":
    main()

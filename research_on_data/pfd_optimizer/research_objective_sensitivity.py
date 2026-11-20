#!/usr/bin/env python3
"""Sensitivity of the horizon result to the selection objective (H=90).

The main experiment selects by train expectancy.  This script reruns one
horizon and compares:

  - expectancy
  - net PnL
  - profit factor
  - per-trade Sharpe
  - top-5 ensemble by expectancy

All on the same 6-day test blocks and the same grid.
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


def sharpe(pnl: np.ndarray) -> float:
    if len(pnl) < 2:
        return 0.0
    sd = float(np.std(pnl, ddof=1))
    return float(np.mean(pnl) / sd * np.sqrt(len(pnl))) if sd > 1e-12 else 0.0


def worker(args):
    H, block_idx = args
    start, end = hz.BLOCKS[block_idx]
    train_start = start - H * DAY_MS
    train_end = start - 1
    min_trades = 10

    best = {"exp": None, "net": None, "pf": None, "sharpe": None}
    top5: list[tuple[float, int]] = []
    for ci, cfg in enumerate(hz.CONFIGS):
        res = hz.window_backtest(cfg, train_start, train_end)
        if res is None or not len(res.pnl_pct):
            continue
        pnl = res.pnl_pct
        m = hz.fast_metrics(pnl)
        if (m["trades"] < min_trades or m["pf"] < 1.0
                or m["dd"] > 20.0 or m["exp"] <= 0.0):
            continue
        vals = {
            "exp": m["exp"],
            "net": m["net"],
            "pf": m["pf"],
            "sharpe": sharpe(pnl),
        }
        for key, val in vals.items():
            if best[key] is None or val > best[key][0]:
                best[key] = (val, ci)
        top5.append((m["exp"], ci))
        if len(top5) > 40:
            top5.sort(reverse=True)
            del top5[5:]
    top5.sort(reverse=True)
    return dict(
        block=block_idx,
        exp_ci=best["exp"][1] if best["exp"] else -1,
        net_ci=best["net"][1] if best["net"] else -1,
        pf_ci=best["pf"][1] if best["pf"] else -1,
        sharpe_ci=best["sharpe"][1] if best["sharpe"] else -1,
        top5=[ci for _, ci in top5[:5]],
    )


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--cache", default="cache_2y")
    p.add_argument("--dir", default="output/research/horizon_2y")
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
        (hz.TS1[1:] - hz.TS1[:-1]) > 3600 * 1000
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

    start_day = int(hz.TS1[0]) // DAY_MS
    end_day = int(hz.TS1[-1]) // DAY_MS
    oos_start = start_day + 180
    n_blocks = (end_day - oos_start + 1) // 6
    hz.BLOCKS = [((oos_start + 6 * b) * DAY_MS, (oos_start + 6 * (b + 1)) * DAY_MS - 1)
                 for b in range(n_blocks)]

    test_mat = np.load(d / "test_matrix.npy")
    from multiprocessing import Pool
    t0 = time.time()
    with Pool(args.workers) as pool:
        rows = list(pool.imap_unordered(worker, [(args.H, b) for b in range(n_blocks)], chunksize=1))
    rows.sort(key=lambda r: r["block"])
    print(f"H={args.H} objective run in {time.time() - t0:.1f}s")

    out = []
    for key in ["exp", "net", "pf", "sharpe"]:
        nets, pcts = [], []
        for r in rows:
            ci = r[f"{key}_ci"]
            b = r["block"]
            if ci < 0:
                nets.append(0.0); pcts.append(np.nan); continue
            col = test_mat[:, b, 0]
            nets.append(float(col[ci]))
            pcts.append(float(np.mean(col < col[ci]) * 100))
        out.append(dict(objective=key, mean=np.mean(nets), median=np.median(nets),
                        positive=np.mean(np.array(nets) > 0) * 100,
                        pct=np.nanmean(pcts)))
    # top-5 ensemble
    nets, pcts = [], []
    for r in rows:
        b = r["block"]
        cis = r["top5"]
        if not cis:
            nets.append(0.0); pcts.append(np.nan); continue
        col = test_mat[:, b, 0]
        nets.append(float(np.mean([col[ci] for ci in cis])))
        pcts.append(float(np.mean(col < np.mean([col[ci] for ci in cis])) * 100))
    out.append(dict(objective="top5_exp", mean=np.mean(nets), median=np.median(nets),
                    positive=np.mean(np.array(nets) > 0) * 100, pct=np.nanmean(pcts)))

    res = pd.DataFrame(out)
    res.to_csv(d / f"objective_sensitivity_H{args.H}.csv", index=False)
    pd.set_option("display.width", 240)
    print(res.round(3).to_string(index=False))


if __name__ == "__main__":
    main()

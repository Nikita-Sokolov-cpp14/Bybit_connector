#!/usr/bin/env python3
"""Prepare a compact cache for the 2-year 1s file.

The raw CSV is 3.7 GB.  Parsing it on every experiment is slow, so this script
writes:

  cache_2y/bars60.npz     - 60s aggregates (small)
  cache_2y/ts.npy         - 1s timestamps, int64
  cache_2y/high.npy       - 1s high, float32
  cache_2y/low.npy        - 1s low, float32
  cache_2y/close.npy      - 1s close, float32

Usage:
    python prepare_2y_cache.py \
      --data ../data_loader/BTCUSDT/aggregate_1s.csv \
      --out cache_2y
"""
from __future__ import annotations

import argparse
import gc
import resource
import time
from pathlib import Path

import numpy as np
import pandas as pd

from pfd_optimizer.pfd_indicator import aggregate_intervals

COLS = ["ts", "high", "low", "close", "buy_vol", "sell_vol", "vwap"]


def rss() -> float:
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1e6


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--data", default="../data_loader/BTCUSDT/aggregate_1s.csv")
    p.add_argument("--out", default="cache_2y")
    p.add_argument("--interval", type=int, default=60)
    args = p.parse_args()

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    t0 = time.time()

    dtypes = {
        "ts": "int64",
        "high": "float32",
        "low": "float32",
        "close": "float32",
        "buy_vol": "float32",
        "sell_vol": "float32",
        "vwap": "float32",
    }
    df = pd.read_csv(args.data, sep="\t", usecols=COLS, dtype=dtypes)
    df.columns = [c.strip() for c in df.columns]
    df = df.dropna(subset=COLS).sort_values("ts", kind="mergesort")
    df = df.drop_duplicates(subset=["ts"], keep="last").reset_index(drop=True)
    print(f"loaded {len(df)} rows in {time.time() - t0:.1f}s, rss={rss():.2f} GB", flush=True)

    t0 = time.time()
    bars = aggregate_intervals(df, args.interval)
    print(f"aggregated {len(bars)} bars in {time.time() - t0:.1f}s, rss={rss():.2f} GB", flush=True)

    np.savez_compressed(
        out / "bars60.npz",
        ts_interval=bars["ts_interval"].to_numpy(np.int64),
        buy_vol_acc=bars["buy_vol_acc"].to_numpy(np.float64),
        sell_vol_acc=bars["sell_vol_acc"].to_numpy(np.float64),
        flow=bars["flow"].to_numpy(np.float64),
        high_max=bars["high_max"].to_numpy(np.float64),
        low_min=bars["low_min"].to_numpy(np.float64),
        close_last=bars["close_last"].to_numpy(np.float64),
        vwap_last=bars["vwap_last"].to_numpy(np.float64),
        close_last_ts=bars["close_last_ts"].to_numpy(np.int64),
        count_sec=bars["count_sec"].to_numpy(np.int64),
    )

    for name in ["ts", "high", "low", "close"]:
        arr = df[name].to_numpy(dtype=np.int64 if name == "ts" else np.float32)
        np.save(out / f"{name}.npy", arr)
        print(f"saved {name}.npy {arr.nbytes / 1e9:.2f} GB", flush=True)

    print(f"done in {time.time() - t0:.1f}s, rss={rss():.2f} GB", flush=True)


if __name__ == "__main__":
    main()

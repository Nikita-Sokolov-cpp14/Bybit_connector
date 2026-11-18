#!/usr/bin/env python3
"""Multi-symbol screen of the fixed pure-pz candidate.

Supports:
  --format 1s : data_loader/<SYMBOL>/aggregate_1s.csv  (Bybit 1s aggregate)
  --format 1m : multisymbol/<SYMBOL>_1m.csv            (Binance 1m klines)

Fixed config: W=120, sigma=3.0, confirm=0, intz_weight=0 (pure pz),
TP=5%, SL=1%, hold=24h, fee=16bps. Purged walk-forward (day-based folds).

Processes symbols one at a time to keep memory bounded on multi-GB files.
"""
from __future__ import annotations

import argparse
import gc
import time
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
W = 120
SIGMA = 3.0
TP, SL, HOLD = 0.05, 0.01, 86400
FEE_BPS = 16.0


def folds_for(ts: np.ndarray, initial_train: int, test_len: int, step: int):
    d0, dmax = int(ts.min()) // DAY_MS, int(ts.max()) // DAY_MS
    out, k = [], 0
    while True:
        sd = d0 + initial_train + k * step
        if sd * DAY_MS >= ts.max():
            break
        ed = min(dmax + 1, sd + test_len)
        out.append((sd * DAY_MS, ed * DAY_MS - 1))
        k += 1
    return out


def run_fixed(arrays, ts_int, px_int, sig, initial_train, test_len, step):
    per_fold, trades = [], []
    for (ts_s, ts_e) in folds_for(arrays["ts"], initial_train, test_len, step):
        mask = (ts_int >= ts_s) & (ts_int <= ts_e) & (sig != 0)
        idx = np.flatnonzero(mask)
        if len(idx) == 0:
            per_fold.append({"net": 0.0, "n": 0, "win": 0.0})
            continue
        res = run_backtest(ts_int[idx], sig[idx], px_int[idx], arrays,
                           TP, SL, HOLD, fee_bps=FEE_BPS, conservative_intrabar=True,
                           start_ts=ts_s, end_ts=ts_e, max_gap_sec=3600.0)
        pnl = res.pnl_pct
        per_fold.append({"net": float(pnl.sum()) if len(pnl) else 0.0,
                         "n": int(len(pnl)),
                         "win": float((pnl > 0).mean()) if len(pnl) else 0.0})
        for et, p in zip(res.entry_ts, res.pnl_pct):
            trades.append((int(et), float(p)))
    return per_fold, trades, int((sig != 0).sum())


def process_1s(path: Path):
    df1 = load_aggregated_1s(path)
    arrays = df_to_arrays(df1)
    dint = aggregate_intervals(df1, 60)
    comp = compute_pfd_components(dint, W, "vwap", max_gap_sec=3600.0)
    sig = compute_signals_from_components(
        dint, comp, SIGMA, signal_mode="momentum", confirm_intervals=0,
        trend_ema_span=0, direction="both", pz_weight=1.0, intz_weight=0.0,
    )
    ts_int = dint["close_last_ts"].to_numpy(np.int64)
    px_int = dint["close_last"].to_numpy(np.float64)
    info = (len(df1), len(dint))
    del df1, dint, comp
    gc.collect()
    return arrays, ts_int, px_int, sig, info


def process_1m(path: Path):
    df = pd.read_csv(path)
    df.columns = [c.strip() for c in df.columns]
    for c in ["ts", "high", "low", "close", "volume"]:
        if c in df.columns:
            df[c] = pd.to_numeric(df[c], errors="coerce")
    df = df.dropna(subset=["ts", "high", "low", "close"]).sort_values("ts")
    df = df.drop_duplicates("ts").reset_index(drop=True)
    arrays = {"ts": df["ts"].to_numpy(np.int64), "high": df["high"].to_numpy(float),
              "low": df["low"].to_numpy(float), "close": df["close"].to_numpy(float)}
    vol = df["volume"].to_numpy(float) if "volume" in df.columns else np.zeros(len(df))
    dint = pd.DataFrame({
        "ts_interval": arrays["ts"], "high_max": arrays["high"], "low_min": arrays["low"],
        "close_last": arrays["close"], "vwap_last": arrays["close"],
        "flow": np.zeros(len(df)), "buy_vol_acc": vol * 0.5, "sell_vol_acc": vol * 0.5,
        "count_sec": np.ones(len(df), dtype=np.int64),
    })
    comp = compute_pfd_components(dint, W, "close", max_gap_sec=3600.0)
    sig = compute_signals_from_components(
        dint, comp, SIGMA, signal_mode="momentum", confirm_intervals=0,
        trend_ema_span=0, direction="both", pz_weight=1.0, intz_weight=0.0,
    )
    ts_int = dint["ts_interval"].to_numpy(np.int64)
    px_int = dint["close_last"].to_numpy(np.float64)
    info = (len(df), len(dint))
    return arrays, ts_int, px_int, sig, info


def summarize(name: str, per_fold: list[dict]) -> dict:
    nets = np.array([f["net"] for f in per_fold], float)
    ns = np.array([f["n"] for f in per_fold], int)
    wins = np.array([f["win"] for f in per_fold], float)
    eq = np.concatenate(([0.0], np.cumsum(nets)))
    dd = np.maximum.accumulate(eq) - eq
    return {
        "symbol": name, "folds": len(per_fold), "total_net_pct": float(nets.sum()),
        "mean_fold_net_pct": float(nets.mean()) if len(nets) else 0.0,
        "pct_profitable_folds": float((nets > 0).mean() * 100) if len(nets) else 0.0,
        "total_trades": int(ns.sum()),
        "mean_trade_net_pct": float(nets.sum() / max(ns.sum(), 1)),
        "mean_win_rate": float(np.average(wins, weights=ns)) if ns.sum() else 0.0,
        "max_dd_pct": float(dd.max()) if len(dd) else 0.0,
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--format", choices=["1s", "1m"], default="1s")
    ap.add_argument("--data-root", default="../data_loader")
    ap.add_argument("--symbols", default="BTCUSDT,ETHUSDT,SOLUSDT,BNBUSDT,XRPUSDT")
    ap.add_argument("--initial-train", type=int, default=90)
    ap.add_argument("--test-len", type=int, default=45)
    ap.add_argument("--step", type=int, default=45)
    ap.add_argument("--out", default="output/research/multisymbol_1s")
    args = ap.parse_args()

    root = Path(__file__).resolve().parent / args.data_root
    symbols = [s.strip() for s in args.symbols.split(",") if s.strip()]
    rows, fold_nets = [], {}
    t0 = time.time()
    for sym in symbols:
        if args.format == "1s":
            path = root / sym / "aggregate_1s.csv"
        else:
            path = root / sym / f"{sym}_1m.csv"
        if not path.exists():
            print(f"{sym}: missing {path}, skip", flush=True)
            continue
        ts = time.time()
        if args.format == "1s":
            arrays, ts_int, px_int, sig, info = process_1s(path)
        else:
            arrays, ts_int, px_int, sig, info = process_1m(path)
        per_fold, trades, n_sig = run_fixed(arrays, ts_int, px_int, sig,
                                            args.initial_train, args.test_len, args.step)
        rows.append(summarize(sym, per_fold))
        fold_nets[sym] = [f["net"] for f in per_fold]
        print(f"{sym}: rows={info[0]:,} bars={info[1]:,} signals={n_sig} "
              f"folds={len(per_fold)} net={sum(f['net'] for f in per_fold):+.2f}% "
              f"({time.time()-ts:.0f}s)", flush=True)
        del arrays, sig
        gc.collect()

    outdir = Path(args.out)
    outdir.mkdir(parents=True, exist_ok=True)
    summ = pd.DataFrame(rows)
    if summ.empty:
        print("no data")
        return
    summ.to_csv(outdir / "per_symbol.csv", index=False)

    fn = pd.DataFrame(fold_nets)
    fn.index = [f"fold{i+1}" for i in range(len(fn))]
    fn.to_csv(outdir / "per_fold_net.csv")
    corr = fn.corr()
    corr.to_csv(outdir / "fold_corr.csv")

    port = fn.sum(axis=1).to_numpy(float)
    eq = np.concatenate(([0.0], np.cumsum(port)))
    dd = np.maximum.accumulate(eq) - eq
    portfolio = {
        "symbol": "PORTFOLIO_eq", "folds": len(port), "total_net_pct": float(port.sum()),
        "mean_fold_net_pct": float(port.mean()),
        "pct_profitable_folds": float((port > 0).mean() * 100),
        "total_trades": int(summ["total_trades"].sum()),
        "mean_trade_net_pct": float(summ["total_net_pct"].sum() / max(summ["total_trades"].sum(), 1)),
        "mean_win_rate": float(np.average(summ["mean_win_rate"], weights=summ["total_trades"])) if summ["total_trades"].sum() else 0.0,
        "max_dd_pct": float(dd.max()),
    }
    summ2 = pd.concat([summ, pd.DataFrame([portfolio])], ignore_index=True)
    summ2.to_csv(outdir / "summary.csv", index=False)

    pd.set_option("display.width", 240)
    pd.set_option("display.max_columns", 40)
    print("\n=== PER-SYMBOL (fixed pure-pz W120/s3.0/confirm0/TP5/SL1/24h) ===")
    print(summ2.to_string(index=False))
    print("\n=== correlation of per-fold net PnL ===")
    print(corr.round(2).to_string())
    print(f"\nelapsed {time.time()-t0:.0f}s -> {outdir}")


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""Two hypotheses for BTC (pure pz), honest purged walk-forward:

Part A - lower targets: does a smaller TP/SL give a more consistent profile
         (less concentration, better half-stability) than TP5/SL1?
Part B - many noisy signals (sigma=2.0) + a filter / a different indicator:
         trend(EMA), vol regime, activity, cross-asset (ETH/SOL/XRP momentum).
         Is any filter able to lift OOS quality?

Fixed config family: W=120, intz_weight=0 (pure pz), fee=16bps.
Metrics include concentration (top-5 share of net) and half-stability.
"""
from __future__ import annotations

import argparse
import gc
from itertools import product
from pathlib import Path

import numpy as np
import pandas as pd

from pfd_optimizer.data_loader import df_to_arrays, load_aggregated_1s
from pfd_optimizer.pfd_indicator import (
    aggregate_intervals, compute_pfd_components, compute_signals_from_components,
)
from pfd_optimizer.backtest import run_backtest

DAY_MS = 86_400_000
W = 120
FEE_BPS = 16.0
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


def eval_config(sig, arrays, ts_int, px_int, tp, sl, hold, folds, collect_pnl=False):
    nets, ns, wins, pnls = [], [], [], []
    reasons = {"tp": 0, "sl": 0, "timeout": 0}
    for (ts_s, ts_e) in folds:
        mask = (ts_int >= ts_s) & (ts_int <= ts_e) & (sig != 0)
        idx = np.flatnonzero(mask)
        if len(idx) == 0:
            nets.append(0.0); ns.append(0); wins.append(0.0); continue
        res = run_backtest(ts_int[idx], sig[idx], px_int[idx], arrays, tp, sl, hold,
                           fee_bps=FEE_BPS, conservative_intrabar=True,
                           start_ts=ts_s, end_ts=ts_e, max_gap_sec=3600.0)
        p = res.pnl_pct
        if len(p) == 0:
            nets.append(0.0); ns.append(0); wins.append(0.0); continue
        nets.append(float(p.sum())); ns.append(int(len(p))); wins.append(float((p > 0).mean()))
        if collect_pnl:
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
    return {
        "total_net": float(nets.sum()), "mean_trade": float(pnl.mean()) if len(pnl) else 0.0,
        "trades": int(ns.sum()), "win": float(np.average(wins, weights=ns)) if ns.sum() else 0.0,
        "prof_folds": float((nets > 0).mean() * 100), "dd": dd, "top5_share": top5,
        "half1": float(nets[:h].sum()), "half2": float(nets[h:].sum()),
        "tp": reasons["tp"], "sl": reasons["sl"], "to": reasons["timeout"],
    }


def part_a(arrays, ts_int, px_int, signals, folds):
    rows = []
    for sigma in [2.5, 3.0]:
        for tp, sl, hold in product(
                [0.0075, 0.01, 0.015, 0.02, 0.03, 0.05],
                [0.0025, 0.005, 0.01],
                [14400, 28800, 43200, 86400]):
            m = eval_config(signals[sigma], arrays, ts_int, px_int, tp, sl, hold, folds, True)
            rows.append({"sigma": sigma, "TP": tp, "SL": sl, "hold_h": hold / 3600,
                         **{k: v for k, v in m.items()}})
    df = pd.DataFrame(rows)
    return df


def build_aux(rets: dict, btc_ts: np.ndarray) -> pd.DataFrame:
    out = {}
    for sym, s in rets.items():
        out[sym] = s.reindex(btc_ts).ffill().to_numpy()
    return pd.DataFrame(out)


def load_aux_1h_ret(path: Path, interval_sec: int = 60, hours: int = 1) -> pd.Series:
    """Light loader: only ts+vwap, aggregate to interval bars, return h-hour return."""
    df = pd.read_csv(path, sep="\t", usecols=["ts", "vwap"],
                     dtype={"ts": "int64", "vwap": "float64"})
    df = df.sort_values("ts").drop_duplicates("ts")
    step = interval_sec * 1000
    df["bar"] = (df["ts"] // step) * step
    s = df.groupby("bar")["vwap"].last()
    del df
    gc.collect()
    return s / s.shift(hours * (3600 // interval_sec)) - 1.0


def part_b(arrays, ts_int, px_int, dint, comp, folds, data_root: Path):
    # relaxed signal: many signals
    sig = compute_signals_from_components(
        dint, comp, 2.0, signal_mode="momentum", confirm_intervals=0,
        trend_ema_span=0, direction="both", pz_weight=1.0, intz_weight=0.0,
    )
    p = dint["vwap_last"].to_numpy(float)
    flow_vol = (dint["buy_vol_acc"].to_numpy(float) + dint["sell_vol_acc"].to_numpy(float))
    vol_ratio = (pd.Series(comp["sig_px"])
                 / pd.Series(comp["sig_px"]).rolling(720, min_periods=180).median()).to_numpy()
    ema = pd.Series(p).ewm(span=120, adjust=False).mean().to_numpy()
    vol_med = pd.Series(flow_vol).rolling(720, min_periods=180).median().to_numpy()
    activity = np.divide(flow_vol, vol_med, out=np.zeros_like(flow_vol), where=vol_med > 0)

    # cross-asset 1h returns (ETH/SOL/XRP)
    btc_ts = dint["ts_interval"].to_numpy(np.int64)
    rets = {}
    for sym in ["ETHUSDT", "SOLUSDT", "XRPUSDT"]:
        path = data_root / sym / "aggregate_1s.csv"
        if not path.exists():
            continue
        rets[sym] = load_aux_1h_ret(path)
        gc.collect()
    aux = build_aux(rets, btc_ts) if rets else pd.DataFrame(index=range(len(btc_ts)))
    for c in aux.columns:
        aux[c] = np.where(np.isfinite(aux[c]), np.sign(aux[c]), 0)

    def keep(mask, name):
        s = sig.copy()
        s[~mask] = 0
        return s

    long_ok = p > ema
    short_ok = p < ema
    trend_mask = np.where(sig == 1, long_ok, np.where(sig == -1, short_ok, False))
    vol_mask = np.isfinite(vol_ratio) & (vol_ratio >= 0.8) & (vol_ratio <= 1.5)
    act_mask = np.isfinite(activity) & (activity >= 0.8)

    variants = {
        "none": sig,
        "trend": keep(trend_mask, "trend"),
        "vol": keep(vol_mask, "vol"),
        "activity": keep(act_mask, "activity"),
    }
    if "ETHUSDT" in aux.columns:
        eth = aux["ETHUSDT"].to_numpy()
        variants["cross_eth"] = keep(np.where(sig == 1, eth > 0, np.where(sig == -1, eth < 0, False)), "eth")
    if len(aux.columns) >= 2:
        maj = aux.sum(axis=1).to_numpy()
        variants["cross_breadth"] = keep(np.where(sig == 1, maj > 0, np.where(sig == -1, maj < 0, False)), "breadth")

    rows = []
    for tp, sl, hold in product([0.015, 0.02], [0.005], [43200]):
        for name, s in variants.items():
            m = eval_config(s, arrays, ts_int, px_int, tp, sl, hold, folds, True)
            rows.append({"filter": name, "TP": tp, "SL": sl, "hold_h": hold / 3600, **m})
    return pd.DataFrame(rows)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--part", choices=["A", "B", "AB"], default="A")
    ap.add_argument("--data", default="../data_loader/BTCUSDT/aggregate_1s.csv")
    ap.add_argument("--data-root", default="../data_loader")
    ap.add_argument("--out", default="output/research/lowtarget_filter")
    args = ap.parse_args()

    df1 = load_aggregated_1s(args.data)
    arrays = {k: v.copy() for k, v in df_to_arrays(df1).items()}
    dint = aggregate_intervals(df1, 60)
    comp = compute_pfd_components(dint, W, "vwap", max_gap_sec=3600.0)
    ts_int = dint["close_last_ts"].to_numpy(np.int64)
    px_int = dint["close_last"].to_numpy(np.float64)
    del df1
    gc.collect()
    folds = folds_for(arrays["ts"])
    outdir = Path(args.out); outdir.mkdir(parents=True, exist_ok=True)

    if "A" in args.part:
        sig25 = compute_signals_from_components(dint, comp, 2.5, signal_mode="momentum",
                                                confirm_intervals=0, trend_ema_span=0,
                                                direction="both", pz_weight=1.0, intz_weight=0.0)
        sig30 = compute_signals_from_components(dint, comp, 3.0, signal_mode="momentum",
                                                confirm_intervals=0, trend_ema_span=0,
                                                direction="both", pz_weight=1.0, intz_weight=0.0)
        dfA = part_a(arrays, ts_int, px_int, {2.5: sig25, 3.0: sig30}, folds)
        dfA.to_csv(outdir / "partA_low_targets.csv", index=False)
        pd.set_option("display.width", 260); pd.set_option("display.max_columns", 40)
        print("=== PART A: lower targets (sorted by total net) ===")
        print(dfA.sort_values("total_net", ascending=False).head(20).round(3).to_string(index=False))
        print("\n--- key pairs (sigma=3.0, hold comparison) ---")
        key = dfA[(dfA.sigma == 3.0) & (
            ((dfA.TP == 0.015) & (dfA.SL == 0.005)) |
            ((dfA.TP == 0.01) & (dfA.SL == 0.005)) |
            ((dfA.TP == 0.0075) & (dfA.SL == 0.0025)) |
            ((dfA.TP == 0.05) & (dfA.SL == 0.01)))]
        print(key.sort_values(["TP", "hold_h"]).round(3).to_string(index=False))

    if "B" in args.part:
        dfB = part_b(arrays, ts_int, px_int, dint, comp, folds,
                     Path(__file__).resolve().parent / args.data_root)
        dfB.to_csv(outdir / "partB_filters.csv", index=False)
        pd.set_option("display.width", 240); pd.set_option("display.max_columns", 40)
        print("\n=== PART B: sigma=2.0 noisy signal + filters ===")
        print(dfB.sort_values(["TP", "total_net"], ascending=[True, False]).round(3).to_string(index=False))


if __name__ == "__main__":
    main()

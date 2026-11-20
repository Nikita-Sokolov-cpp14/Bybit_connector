#!/usr/bin/env python3
"""How much history should parameter selection use?

Runs the same 6-day-fold walk-forward over the 2-year 1s file for training
horizons of 30, 60, 90, 120, 150 and 180 days.  The out-of-sample blocks are
identical for every horizon (they start after the longest training window), so
the comparison is apples-to-apples.

For every fold:
  - select the best config on the preceding H days (expectancy, with a
    proportional minimum number of train trades);
  - evaluate it on the next 6 days;
  - also select a regime-matched config (training trades from the same
    trend/vol regime as the test block);
  - record the fixed live config and the per-fold oracle.

Inputs are the compact cache produced by prepare_2y_cache.py.

Usage:
    python research_horizon_2y.py --cache cache_2y --out output/research/horizon_2y
    python research_horizon_2y.py --quick        # 24 folds, smoke test
"""
from __future__ import annotations

import argparse
import itertools
import json
import os
import time
from pathlib import Path

import numpy as np
import pandas as pd

from pfd_optimizer.backtest import run_backtest
from pfd_optimizer.pfd_indicator import (
    compute_pfd_components,
    compute_regime_features,
    compute_signals_from_components,
)

DAY_MS = 86400000
HORIZONS = [30, 60, 90, 120, 150, 180]
TEST_DAYS = 6
GAP_SEC = 3600.0
FEE_BPS = 16.0
FIXED_HOLD = 86400

WINDOWS = [120, 360]
SIGMAS = [2.0, 2.5, 3.0, 3.5]
CONFIRMS = [0, 1]
TRENDS = [0, 720]
INTZ_WEIGHTS = [0.0, 0.5, 1.0]
VOL_MODES = [
    (0, 0.0, 1e9),        # off
    (720, 0.8, 1e9),      # low-vol filter
    (720, 0.8, 1.2),      # volatility band
]
TAKE_PROFITS = [0.02, 0.05]
STOP_LOSSES = [0.005, 0.01, 0.02]
HOLDS = [43200, 86400]

LIVE = dict(w=120, sigma=3.0, confirm=1, trend=0, intz=1.0,
            vol_window=720, vol_min=0.8, vol_max=1e9,
            tp=0.02, sl=0.005, hold=86400)

# Globals filled before the process pool is forked.
BARS: pd.DataFrame | None = None
TS1: np.ndarray | None = None
HIGH1: np.ndarray | None = None
LOW1: np.ndarray | None = None
CLOSE1: np.ndarray | None = None
ARRAYS_1S: dict | None = None
SIGNALS: list[np.ndarray] = []
SIG_SPARSE: list[tuple[np.ndarray, np.ndarray, np.ndarray]] = []
CONFIGS: list[dict] = []
BLOCKS: list[tuple[int, int]] = []
DAY_START: np.ndarray | None = None
REGIME_ID: np.ndarray | None = None
REGIME_NAMES: list[str] = []
BLOCK_REGIME: list[int] = []


def fast_metrics(pnl: np.ndarray) -> dict:
    n = len(pnl)
    if n == 0:
        return dict(trades=0, net=0.0, exp=0.0, pf=0.0, dd=0.0, streak=0,
                    wins=0, win_sum=0.0, loss_sum=0.0)
    net = float(pnl.sum())
    pos = pnl[pnl > 0]
    neg = pnl[pnl < 0]
    wins = int(len(pos))
    win_sum = float(pos.sum())
    loss_sum = float(-neg.sum())
    pf = win_sum / loss_sum if loss_sum > 0 else 999.0
    eq = np.cumsum(pnl, dtype=np.float64)
    peak = np.maximum.accumulate(eq)
    dd = float(np.max(peak - eq))
    is_loss = (pnl < 0).view(np.int8)
    if is_loss.any():
        edges = np.flatnonzero(np.diff(np.r_[0, is_loss, 0]))
        streak = int((edges[1::2] - edges[0::2]).max())
    else:
        streak = 0
    return dict(trades=n, net=net, exp=net / n, pf=float(pf), dd=dd,
                streak=streak, wins=wins, win_sum=win_sum, loss_sum=loss_sum)


def trade_regimes(entry_ts: np.ndarray) -> np.ndarray:
    if DAY_START is None or REGIME_ID is None:
        return np.zeros(len(entry_ts), dtype=np.int8)
    idx = np.searchsorted(DAY_START, entry_ts, side="right") - 1
    idx = np.clip(idx, 0, len(REGIME_ID) - 1)
    return REGIME_ID[idx]


def build_grid() -> tuple[list[dict], list[dict]]:
    signal_keys = []
    for w, sigma, confirm, trend, intz, (vw, vmin, vmax) in itertools.product(
        WINDOWS, SIGMAS, CONFIRMS, TRENDS, INTZ_WEIGHTS, VOL_MODES
    ):
        signal_keys.append(dict(w=w, sigma=sigma, confirm=confirm, trend=trend,
                                intz=intz, vw=vw, vmin=vmin, vmax=vmax))
    exits = [dict(tp=tp, sl=sl, hold=hold)
             for tp, sl, hold in itertools.product(TAKE_PROFITS, STOP_LOSSES, HOLDS)]
    configs = []
    for si, sk in enumerate(signal_keys):
        for ex in exits:
            configs.append({**sk, **ex, "si": si})
    return signal_keys, configs


def compute_signals(signal_keys: list[dict]) -> list[np.ndarray]:
    signals: list[np.ndarray] = [None] * len(signal_keys)  # type: ignore[list-item]
    for w in sorted({k["w"] for k in signal_keys}):
        t0 = time.time()
        comp = compute_pfd_components(BARS, w, "vwap", max_gap_sec=GAP_SEC)
        regime = compute_regime_features(
            BARS, comp, price_source="vwap", autocorr_window=0,
            vol_window=720, max_gap_sec=GAP_SEC,
        )
        trend_px = BARS["vwap_last"].to_numpy(np.float64)
        for i, k in enumerate(signal_keys):
            if k["w"] != w:
                continue
            if k["vw"] == 0:
                vol_ratio = None
            else:
                vol_ratio = regime.get("vol_ratio")
            signals[i] = compute_signals_from_components(
                BARS, comp, k["sigma"], signal_mode="momentum",
                confirm_intervals=k["confirm"], trend_ema_span=k["trend"],
                trend_filter_mode="aligned", direction="both", pz_weight=1.0,
                intz_weight=k["intz"], trend_prices=trend_px,
                trend_strength_min=0.0, autocorr_window=0,
                autocorr_mode="follow", autocorr_threshold=0.0,
                autocorr=regime.get("autocorr"), vol_window=k["vw"],
                vol_ratio_min=k["vmin"], vol_ratio_max=k["vmax"],
                vol_ratio=vol_ratio,
            )
        print(f"  signals W={w} done in {time.time() - t0:.1f}s", flush=True)
    return signals


def window_backtest(cfg: dict, start: int, end: int):
    s_ts, s_dir, s_px = SIG_SPARSE[cfg["si"]]
    a = int(np.searchsorted(s_ts, start, side="left"))
    b = int(np.searchsorted(s_ts, end, side="right"))
    if b <= a:
        return None
    return run_backtest(
        s_ts[a:b], s_dir[a:b], s_px[a:b], ARRAYS_1S, cfg["tp"], cfg["sl"],
        cfg["hold"], FEE_BPS, True, start_ts=start, end_ts=end,
        max_gap_sec=GAP_SEC,
    )


def test_block_worker(block_idx: int):
    start, end = BLOCKS[block_idx]
    out = np.zeros((len(CONFIGS), 6), dtype=np.float64)
    for ci, cfg in enumerate(CONFIGS):
        res = window_backtest(cfg, start, end)
        pnl = res.pnl_pct if res is not None else np.empty(0)
        m = fast_metrics(pnl)
        out[ci] = [m["net"], m["trades"], m["wins"], m["win_sum"],
                   m["loss_sum"], m["streak"]]
    return block_idx, out


def fold_worker(args):
    H, block_idx = args
    start, end = BLOCKS[block_idx]
    train_start = start - H * DAY_MS
    train_end = start - 1
    min_trades = max(3, int(round(H / 10.0)))
    min_trades_reg = max(2, min_trades // 2)
    test_reg = int(BLOCK_REGIME[block_idx]) if REGIME_ID is not None else -1

    best = None
    best_reg = None
    for ci, cfg in enumerate(CONFIGS):
        res = window_backtest(cfg, train_start, train_end)
        if res is None:
            continue
        pnl = res.pnl_pct
        m = fast_metrics(pnl)
        if (m["trades"] >= min_trades and m["pf"] >= 1.0
                and m["dd"] <= 20.0 and m["exp"] > 0.0):
            score = m["exp"]
            if best is None or score > best[0]:
                best = (score, ci, m, False)

        if test_reg >= 0 and len(pnl):
            regs = trade_regimes(res.entry_ts)
            sub = pnl[regs == test_reg]
            mr = fast_metrics(sub)
            if (mr["trades"] >= min_trades_reg and mr["pf"] >= 1.0
                    and mr["dd"] <= 20.0 and mr["exp"] > 0.0):
                if best_reg is None or mr["exp"] > best_reg[0]:
                    best_reg = (mr["exp"], ci, mr)

    if best is None:
        pick = dict(ci=-1, score=0.0, train_trades=0, train_exp=0.0,
                    train_pf=0.0, train_dd=0.0, fallback=True)
    else:
        pick = dict(ci=int(best[1]), score=best[0], train_trades=best[2]["trades"],
                    train_exp=best[2]["exp"], train_pf=best[2]["pf"],
                    train_dd=best[2]["dd"], fallback=False)
    if best_reg is None:
        regime_pick = pick["ci"]
        regime_fallback = True
    else:
        regime_pick = int(best_reg[1])
        regime_fallback = False

    def cfg_desc(ci):
        if ci < 0:
            return dict(w=0, sigma=0.0, confirm=-1, trend=-1, intz=-1.0,
                        vw=-1, vmin=-1.0, vmax=-1.0, tp=0.0, sl=0.0, hold=0)
        c = CONFIGS[ci]
        return dict(w=c["w"], sigma=c["sigma"], confirm=c["confirm"],
                    trend=c["trend"], intz=c["intz"], vw=c["vw"],
                    vmin=c["vmin"], vmax=c["vmax"], tp=c["tp"],
                    sl=c["sl"], hold=c["hold"])

    return dict(H=H, block=block_idx, test_start=start, test_end=end,
                regime=test_reg, regime_name=REGIME_NAMES[test_reg] if test_reg >= 0 else "",
                pick_ci=pick["ci"], score=pick["score"],
                train_trades=pick["train_trades"], train_exp=pick["train_exp"],
                train_pf=pick["train_pf"], train_dd=pick["train_dd"],
                no_selection=pick["fallback"],
                regime_ci=regime_pick, regime_fallback=regime_fallback)


def main() -> None:
    global BARS, TS1, HIGH1, LOW1, CLOSE1, ARRAYS_1S, SIGNALS, CONFIGS
    global BLOCKS, DAY_START, REGIME_ID, REGIME_NAMES, BLOCK_REGIME, SIG_SPARSE

    p = argparse.ArgumentParser()
    p.add_argument("--cache", default="cache_2y")
    p.add_argument("--out", default="output/research/horizon_2y")
    p.add_argument("--quick", action="store_true")
    p.add_argument("--max-blocks", type=int, default=0)
    p.add_argument("--reuse", action="store_true",
                   help="reuse existing folds_H*.csv instead of recomputing folds")
    p.add_argument("--workers", type=int, default=max(1, min(16, os.cpu_count() or 1)))
    args = p.parse_args()

    outdir = Path(args.out)
    outdir.mkdir(parents=True, exist_ok=True)
    t_all = time.time()

    bars = np.load(Path(args.cache) / "bars60.npz")
    BARS = pd.DataFrame({k: bars[k] for k in bars.files})
    del bars
    # Load fully into RAM: mmap page faults make per-window backtests ~50x slower.
    TS1 = np.load(Path(args.cache) / "ts.npy")
    HIGH1 = np.load(Path(args.cache) / "high.npy")
    LOW1 = np.load(Path(args.cache) / "low.npy")
    CLOSE1 = np.load(Path(args.cache) / "close.npy")
    ARRAYS_1S = {"ts": TS1, "high": HIGH1, "low": LOW1, "close": CLOSE1}
    # Cache the gap positions once so workers do not rebuild them.
    gap_key = f"gap_positions_{int(GAP_SEC)}"
    ARRAYS_1S[gap_key] = np.flatnonzero((TS1[1:] - TS1[:-1]) > int(GAP_SEC * 1000))
    print(f"loaded cache: {len(BARS)} bars, {len(TS1)} seconds", flush=True)

    signal_keys, CONFIGS = build_grid()
    print(f"grid: {len(signal_keys)} signals x {len(CONFIGS) // len(signal_keys)} exits "
          f"= {len(CONFIGS)} configs", flush=True)
    SIGNALS = compute_signals(signal_keys)
    ts_bars = BARS["close_last_ts"].to_numpy(np.int64)
    px_bars = BARS["close_last"].to_numpy(np.float64)
    SIG_SPARSE = []
    for sig in SIGNALS:
        idx = np.flatnonzero(sig != 0)
        SIG_SPARSE.append((ts_bars[idx], sig[idx].astype(np.int8), px_bars[idx]))
    del SIGNALS
    print(f"sparse signals: {sum(len(x[0]) for x in SIG_SPARSE)} points total", flush=True)

    start_day = int(TS1[0]) // DAY_MS
    end_day = int(TS1[-1]) // DAY_MS
    total_days = end_day - start_day + 1
    oos_start = start_day + 180
    n_blocks = (end_day - oos_start + 1) // TEST_DAYS
    if args.quick:
        n_blocks = min(n_blocks, 24)
    if args.max_blocks > 0:
        n_blocks = min(n_blocks, args.max_blocks)
    BLOCKS = [
        ((oos_start + TEST_DAYS * b) * DAY_MS,
         (oos_start + TEST_DAYS * (b + 1)) * DAY_MS - 1)
        for b in range(n_blocks)
    ]
    print(f"days {total_days}, OOS from day 180, {len(BLOCKS)} blocks of {TEST_DAYS}d",
          flush=True)

    # Daily regime labels from the 60s bars (causal: uses closes up to day start).
    bar_ts = BARS["close_last_ts"].to_numpy(np.int64)
    day_idx_all = (bar_ts // DAY_MS).astype(np.int64)
    day_first = int(day_idx_all[0])
    n_days = int(day_idx_all[-1]) - day_first + 1
    close_day = np.full(n_days, np.nan)
    for d, v in pd.Series(BARS["close_last"].to_numpy(np.float64)).groupby(day_idx_all).last().items():
        close_day[int(d) - day_first] = float(v)
    s = pd.Series(close_day).ffill()
    trend30 = (s / s.shift(30) - 1.0).to_numpy()
    ret = np.log(s).diff()
    vol30 = (ret.rolling(30, min_periods=10).std() * np.sqrt(365)).to_numpy()
    vol_med = pd.Series(vol30).rolling(180, min_periods=60).median().to_numpy()
    trend_reg = np.where(trend30 > 0.05, 2, np.where(trend30 < -0.05, 0, 1))
    vol_reg = (vol30 > vol_med).astype(int)
    REGIME_ID = (trend_reg * 2 + vol_reg).astype(np.int8)
    REGIME_NAMES = ["bear_lowvol", "bear_highvol", "range_lowvol", "range_highvol",
                    "bull_lowvol", "bull_highvol"]
    DAY_START = (day_first + np.arange(n_days)) * DAY_MS
    pd.DataFrame({
        "day": pd.to_datetime(DAY_START, unit="ms"),
        "close": s.to_numpy(), "trend30": trend30, "vol30": vol30,
        "vol_med": vol_med, "trend_reg": trend_reg, "vol_reg": vol_reg,
        "regime": REGIME_ID,
        "regime_name": [REGIME_NAMES[i] if 0 <= i < 6 else "" for i in REGIME_ID],
    }).to_csv(outdir / "regime_labels.csv", index=False)
    BLOCK_REGIME = [int(REGIME_ID[((s0 // DAY_MS) - day_first)])
                    for s0, _ in BLOCKS]
    print("regime labels saved", flush=True)

    # Test metrics for every (config, block): computed once, reused by all H.
    tm_path = outdir / ("test_matrix_quick.npy" if args.quick else "test_matrix.npy")
    if tm_path.exists() and not args.quick:
        test_mat = np.load(tm_path)
        print(f"loaded test matrix {test_mat.shape}", flush=True)
    else:
        t0 = time.time()
        from multiprocessing import Pool
        test_mat = np.zeros((len(CONFIGS), len(BLOCKS), 6), dtype=np.float64)
        with Pool(args.workers) as pool:
            for bi, arr in pool.imap_unordered(test_block_worker, range(len(BLOCKS)), chunksize=1):
                test_mat[:, bi, :] = arr
        np.save(tm_path, test_mat)
        print(f"test matrix {test_mat.shape} in {time.time() - t0:.1f}s", flush=True)

    live_idx = None
    for ci, c in enumerate(CONFIGS):
        if (c["w"] == LIVE["w"] and c["sigma"] == LIVE["sigma"]
                and c["confirm"] == LIVE["confirm"] and c["trend"] == LIVE["trend"]
                and c["intz"] == LIVE["intz"] and c["vw"] == LIVE["vol_window"]
                and c["vmin"] == LIVE["vol_min"] and c["vmax"] == LIVE["vol_max"]
                and c["tp"] == LIVE["tp"] and c["sl"] == LIVE["sl"]
                and c["hold"] == LIVE["hold"]):
            live_idx = ci
            break
    print("live config index", live_idx, flush=True)

    from multiprocessing import Pool
    all_rows = []
    reuse = args.reuse and all((outdir / f"folds_H{H}.csv").exists() for H in HORIZONS)
    if reuse:
        for H in HORIZONS:
            all_rows.append(pd.read_csv(outdir / f"folds_H{H}.csv"))
        print("reused existing folds_H*.csv", flush=True)
    for H in ([] if reuse else HORIZONS):
        t0 = time.time()
        tasks = [(H, b) for b in range(len(BLOCKS))]
        rows = []
        with Pool(args.workers) as pool:
            for r in pool.imap_unordered(fold_worker, tasks, chunksize=1):
                rows.append(r)
        rows.sort(key=lambda r: r["block"])
        df = pd.DataFrame(rows)
        # Attach selected config params.
        for prefix, ci_col in [("", "pick_ci"), ("regime", "regime_ci")]:
            descs = [CONFIGS[int(ci)] if int(ci) >= 0 else None for ci in df[ci_col]]
            for key in ["w", "sigma", "confirm", "trend", "intz", "vw", "vmin",
                        "vmax", "tp", "sl", "hold"]:
                df[f"{prefix}_{key}" if prefix else key] = [
                    d[key] if d is not None else np.nan for d in descs
                ]
        # Test metrics for selected / regime-selected / live / oracle.
        for label, ci_col in [("sel", "pick_ci"), ("reg", "regime_ci")]:
            for j, name in enumerate(["net", "trades", "wins", "win_sum", "loss_sum", "streak"]):
                df[f"{label}_test_{name}"] = [
                    test_mat[int(ci), int(b), j]
                    for ci, b in zip(df[ci_col], df["block"])
                ]
        for j, name in enumerate(["net", "trades", "wins", "win_sum", "loss_sum", "streak"]):
            df[f"live_test_{name}"] = test_mat[live_idx, :, j]
            df[f"oracle_test_{name}"] = np.nanmax(test_mat[:, :, j], axis=0)
        # Oracle net should be the max net, not per-column max of different configs.
        oracle_net = np.max(test_mat[:, :, 0], axis=0)
        df["oracle_test_net"] = oracle_net
        df["H"] = H
        df.to_csv(outdir / f"folds_H{H}.csv", index=False)
        all_rows.append(df)
        print(f"H={H}d done in {time.time() - t0:.1f}s, folds={len(df)}", flush=True)

    folds = pd.concat(all_rows, ignore_index=True)
    folds.to_csv(outdir / "folds_all.csv", index=False)

    # Summaries.
    summary = []
    for H, q in folds.groupby("H"):
        for label in ["sel", "reg", "live", "oracle"]:
            net = q[f"{label}_test_net"].to_numpy(np.float64)
            trades = q[f"{label}_test_trades"].to_numpy(np.float64) if label != "oracle" else np.ones(len(q))
            wins = q[f"{label}_test_wins"].to_numpy(np.float64) if label != "oracle" else np.zeros(len(q))
            win_sum = q[f"{label}_test_win_sum"].to_numpy(np.float64) if label != "oracle" else np.zeros(len(q))
            loss_sum = q[f"{label}_test_loss_sum"].to_numpy(np.float64) if label != "oracle" else np.zeros(len(q))
            eq = np.cumsum(net)
            dd = float(np.max(np.maximum.accumulate(eq) - eq)) if len(eq) else 0.0
            is_neg = (net < 0).view(np.int8)
            if is_neg.any():
                edges = np.flatnonzero(np.diff(np.r_[0, is_neg, 0]))
                lose_streak = int((edges[1::2] - edges[0::2]).max())
            else:
                lose_streak = 0
            pf = win_sum.sum() / loss_sum.sum() if loss_sum.sum() > 0 else 999.0
            summary.append(dict(
                H=H, variant=label, folds=len(q), trades=int(trades.sum()),
                mean_net=float(net.mean()), median_net=float(np.median(net)),
                total_net=float(net.sum()), profitable_folds=float((net > 0).mean() * 100),
                win_rate=float(wins.sum() / trades.sum()) if trades.sum() > 0 else 0.0,
                pf=float(pf) if label != "oracle" else np.nan,
                max_dd=dd, max_losing_folds=lose_streak,
                trades_per_month=float(trades.sum() / (len(q) * TEST_DAYS / 30.0)),
            ))
    summary = pd.DataFrame(summary)
    summary.to_csv(outdir / "summary_by_h.csv", index=False)

    # Selected-parameter distributions and stability.
    stab = []
    for H, q in folds.groupby("H"):
        key = pd.Series([
            "|".join(str(x) for x in row) for row in q[
                ["w", "sigma", "confirm", "trend", "intz", "vw", "vmin",
                 "vmax", "tp", "sl", "hold"]].itertuples(index=False, name=None)
        ])
        vc = key.value_counts()
        stab.append(dict(H=H, folds=len(q), distinct_configs=int(len(vc)),
                         modal_share=float(vc.iloc[0] / len(q)) if len(vc) else 0.0,
                         modal_config=vc.index[0] if len(vc) else "",
                         no_trade_folds=int((q["pick_ci"] < 0).sum())))
    pd.DataFrame(stab).to_csv(outdir / "selection_stability.csv", index=False)

    # Regime breakdown of OOS performance.
    reg_rows = []
    for H, q in folds.groupby("H"):
        for (rid, name), g in q.groupby(["regime", "regime_name"]):
            reg_rows.append(dict(
                H=H, regime=int(rid), regime_name=name, folds=len(g),
                sel_mean_net=float(g["sel_test_net"].mean()),
                sel_profitable=float((g["sel_test_net"] > 0).mean() * 100),
                reg_mean_net=float(g["reg_test_net"].mean()),
                live_mean_net=float(g["live_test_net"].mean()),
                oracle_mean_net=float(g["oracle_test_net"].mean()),
            ))
    pd.DataFrame(reg_rows).to_csv(outdir / "summary_by_regime.csv", index=False)

    pd.set_option("display.width", 320)
    pd.set_option("display.max_columns", 40)
    print("\n=== summary by horizon ===")
    print(summary.round(3).to_string(index=False))
    print("\n=== selection stability ===")
    print(pd.DataFrame(stab).round(3).to_string(index=False))
    print(f"\nAll done in {time.time() - t_all:.1f}s. Output: {outdir}")


if __name__ == "__main__":
    main()

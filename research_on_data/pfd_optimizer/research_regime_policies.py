#!/usr/bin/env python3
"""Compare adaptation policies for a pure-pz swing config, purged walk-forward.

Policies (same universe, same test schedule):
  fixed       : always use one pre-registered config
  periodicN   : every period, pick the best config on the last N days
  regime      : every period, pick the best config from the POOLED history of
                the current market regime (trend/range x low/high vol), with a
                fallback to the fixed config when per-regime data is too thin
  oracle      : pick the best config on the TEST period (ex-post ceiling)

Regime label (causal, daily, dwell + 1-day lag):
  trend  = |7d trend| / (7d vol * sqrt(7)) > 1  (else range)
  vol    = 7d realized vol / 90d rolling median > 1  (high/low)
  accepted only after 3 days stable; a trade on day d uses the label of d-1.

Selection uses trades with entry_ts < test_start - embargo (embargo = max hold).
This is a monthly-rebalance policy comparison, not a per-tick regime switcher.
"""
from __future__ import annotations

import argparse
import json
import time
from itertools import product
from pathlib import Path

import numpy as np
import pandas as pd

from pfd_optimizer.data_loader import df_to_arrays, load_aggregated_1s
from pfd_optimizer.pfd_indicator import (
    aggregate_intervals,
    compute_pfd_components,
    compute_regime_features,
    compute_signals_from_components,
)
from pfd_optimizer.backtest import run_backtest

DAY_MS = 86_400_000
W_LIST = [120, 360]
SIGMA_LIST = [2.5, 3.0, 3.5]
CONFIRM_LIST = [0, 1]
VOLWIN_LIST = [0, 720]
TP_LIST = [0.02, 0.05]
SL_LIST = [0.005, 0.01]
HOLD_LIST = [43200, 86400]
FIXED_KEY = (120, 3.0, 0, 720, 0.05, 0.01, 86400)


def build_regime_labels(dint: pd.DataFrame):
    """Causal daily regime label per absolute day number (dwell 3, lag 1)."""
    dint = dint[["ts_interval", "vwap_last"]].copy()
    dint["day"] = dint["ts_interval"].to_numpy(dtype=np.int64) // DAY_MS
    daily = dint.groupby("day", sort=True)["vwap_last"].last().reset_index()
    daily["ret"] = daily["vwap_last"].pct_change()
    daily["vol7"] = daily["ret"].rolling(7, min_periods=7).std()
    daily["vol_long"] = daily["vol7"].rolling(30, min_periods=30).median()
    daily["vol_ratio"] = daily["vol7"] / daily["vol_long"]
    daily["trend7"] = daily["vwap_last"] / daily["vwap_last"].shift(7) - 1.0
    daily["trend_z"] = daily["trend7"] / (daily["vol7"] * np.sqrt(7.0))

    trend = np.where(daily["trend_z"].abs() > 1.0, "trend", "range")
    vol = np.where(daily["vol_ratio"] > 1.0, "highvol", "lowvol")
    raw = pd.Series([f"{t}_{v}" for t, v in zip(trend, vol)], dtype=object)
    raw[daily["vol_ratio"].isna() | daily["trend_z"].isna()] = np.nan

    run_len = raw.groupby((raw != raw.shift()).cumsum()).cumcount() + 1
    accepted = raw.where(run_len >= 3).ffill()
    label_for_day = accepted.shift(1)  # a trade on day d uses accepted[d-1]

    day0 = int(daily["day"].min())
    day1 = int(daily["day"].max())
    arr = np.full(day1 - day0 + 1, "", dtype=object)
    for d, lab in zip(daily["day"].to_numpy(), label_for_day.to_numpy()):
        if isinstance(lab, str):
            arr[int(d) - day0] = lab
    return arr, day0, daily


def regime_at(ts: np.ndarray, arr: np.ndarray, day0: int) -> np.ndarray:
    d = (np.asarray(ts, dtype=np.int64) // DAY_MS) - day0
    out = np.full(len(d), "", dtype=object)
    ok = (d >= 0) & (d < len(arr))
    out[ok] = arr[d[ok]]
    return out


def trade_metrics(entry_ts: np.ndarray, pnl: np.ndarray, mask: np.ndarray) -> dict:
    p = pnl[mask]
    n = int(len(p))
    if n == 0:
        return {"n": 0, "mean": 0.0, "pf": 0.0, "net": 0.0, "win": 0.0}
    wins = p[p > 0]
    losses = p[p < 0]
    gp = float(wins.sum())
    gl = -float(losses.sum())
    pf = gp / gl if gl > 1e-12 else (999.0 if gp > 0 else 0.0)
    return {"n": n, "mean": float(p.mean()), "pf": float(pf),
            "net": float(p.sum()), "win": float((p > 0).mean())}


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--data", default="../data_loader/BTCUSDT/aggregate_1s.csv")
    p.add_argument("--out", default="output/research/regime_policies")
    p.add_argument("--recent-days", type=int, default=0, help="0 = full history")
    p.add_argument("--initial-train", type=int, default=365)
    p.add_argument("--test-len", type=int, default=30)
    p.add_argument("--step", type=int, default=30)
    p.add_argument("--periodic-window", type=int, default=180)
    p.add_argument("--min-trades-periodic", type=int, default=10)
    p.add_argument("--min-trades-regime", type=int, default=8)
    p.add_argument("--min-trades-oracle", type=int, default=2)
    p.add_argument("--fee-bps", type=float, default=16.0)
    p.add_argument("--max-gap-sec", type=float, default=3600.0)
    args = p.parse_args()

    t0 = time.time()
    df1 = load_aggregated_1s(args.data)
    if args.recent_days and args.recent_days > 0:
        cutoff = int(df1["ts"].max()) - args.recent_days * DAY_MS
        df1 = df1[df1["ts"] >= cutoff].copy()
    arrays = df_to_arrays(df1)
    dint = aggregate_intervals(df1, 60)
    sig_ts = dint["close_last_ts"].to_numpy(dtype=np.int64)
    entry_px = dint["close_last"].to_numpy(dtype=np.float64)

    print(f"rows={len(df1):,} intervals={len(dint):,} "
          f"range={df1['ts'].min()}..{df1['ts'].max()}", flush=True)

    comps = {W: compute_pfd_components(dint, W, "vwap", max_gap_sec=args.max_gap_sec)
             for W in W_LIST}
    vr_cache: dict = {}

    def vol_ratio_for(W: int, vw: int):
        if vw <= 0:
            return None
        key = (W, vw)
        if key not in vr_cache:
            vr_cache[key] = compute_regime_features(
                dint, comps[W], price_source="vwap", vol_window=vw,
                max_gap_sec=args.max_gap_sec)["vol_ratio"]
        return vr_cache[key]

    signals: dict = {}
    for W, sigma, confirm, vw in product(W_LIST, SIGMA_LIST, CONFIRM_LIST, VOLWIN_LIST):
        signals[(W, sigma, confirm, vw)] = compute_signals_from_components(
            dint, comps[W], sigma,
            signal_mode="momentum", confirm_intervals=confirm, trend_ema_span=0,
            direction="both", pz_weight=1.0, intz_weight=0.0,
            vol_window=vw, vol_ratio_min=0.8, vol_ratio_max=1e9,
            vol_ratio=vol_ratio_for(W, vw),
        )
    print(f"signals built: {len(signals)} ({time.time()-t0:.0f}s)", flush=True)

    arr, day0, daily = build_regime_labels(dint)
    print("regime distribution (daily):\n", daily.assign(
        raw=pd.Series([f"{t}_{v}" for t, v in zip(
            np.where(daily['trend_z'].abs() > 1.0, 'trend', 'range'),
            np.where(daily['vol_ratio'] > 1.0, 'highvol', 'lowvol'))])
    )["raw"].value_counts().to_string(), flush=True)

    # Build all configs and their trades (one full-history backtest each).
    configs = []
    keys = list(product(W_LIST, SIGMA_LIST, CONFIRM_LIST, VOLWIN_LIST,
                        TP_LIST, SL_LIST, HOLD_LIST))
    for i, (W, sigma, confirm, vw, tp, sl, hold) in enumerate(keys):
        res = run_backtest(
            sig_ts, signals[(W, sigma, confirm, vw)], entry_px, arrays,
            tp, sl, hold, fee_bps=args.fee_bps, conservative_intrabar=True,
            max_gap_sec=args.max_gap_sec,
        )
        et = res.entry_ts.astype(np.int64)
        configs.append({
            "key": (W, sigma, confirm, vw, tp, sl, hold),
            "entry_ts": et,
            "pnl": res.pnl_pct.astype(np.float64),
            "regime": regime_at(et, arr, day0),
        })
        if (i + 1) % 48 == 0:
            print(f"backtests {i+1}/{len(keys)} ({time.time()-t0:.0f}s)", flush=True)
    key_to_idx = {c["key"]: i for i, c in enumerate(configs)}
    fixed_ci = key_to_idx[FIXED_KEY]

    # Test schedule.
    ts_min = int(df1["ts"].min())
    ts_max = int(df1["ts"].max())
    day_start = ts_min // DAY_MS
    day_max = ts_max // DAY_MS
    periods = []
    k = 0
    while True:
        sd = day_start + args.initial_train + k * args.step
        if sd * DAY_MS >= ts_max:
            break
        ed = min(day_max + 1, sd + args.test_len)
        periods.append((sd * DAY_MS, ed * DAY_MS - 1))
        k += 1
    print(f"periods: {len(periods)}  first={periods[0] if periods else None}", flush=True)

    embargo = max(HOLD_LIST) * 1000
    policies = ["fixed", f"periodic{args.periodic_window}", "regime", "oracle"]
    per_period = {pol: [] for pol in policies}
    selected_log = []
    per_period_rows = []

    def pick(ci_mask_fn) -> int:
        best_ci, best_mean = None, -1e18
        for ci, cfg in enumerate(configs):
            m = ci_mask_fn(cfg)
            met = trade_metrics(cfg["entry_ts"], cfg["pnl"], m)
            if met["n"] <= 0:
                continue
            best_ci = ci if best_ci is None else best_ci
            if met["mean"] > best_mean:
                best_mean = met["mean"]
                best_ci = ci
        return best_ci

    for pi, (ts_s, ts_e) in enumerate(periods):
        cutoff = ts_s - embargo
        cur_reg = regime_at(np.array([ts_s], dtype=np.int64), arr, day0)[0]

        # fixed
        sel = {"fixed": fixed_ci, "oracle": fixed_ci}

        # periodic
        best_ci, best_mean = fixed_ci, -1e18
        for ci, cfg in enumerate(configs):
            m = (cfg["entry_ts"] < cutoff) & (cfg["entry_ts"] >= ts_s - args.periodic_window * DAY_MS)
            met = trade_metrics(cfg["entry_ts"], cfg["pnl"], m)
            if met["n"] >= args.min_trades_periodic and met["pf"] >= 1.0 and met["mean"] > best_mean:
                best_mean, best_ci = met["mean"], ci
        sel[f"periodic{args.periodic_window}"] = best_ci

        # regime pooled
        best_ci, best_mean = fixed_ci, -1e18
        if cur_reg:
            for ci, cfg in enumerate(configs):
                m = (cfg["entry_ts"] < cutoff) & (cfg["regime"] == cur_reg)
                met = trade_metrics(cfg["entry_ts"], cfg["pnl"], m)
                if met["n"] >= args.min_trades_regime and met["pf"] >= 1.0 and met["mean"] > best_mean:
                    best_mean, best_ci = met["mean"], ci
        sel["regime"] = best_ci

        # oracle
        best_ci, best_net = fixed_ci, -1e18
        for ci, cfg in enumerate(configs):
            m = (cfg["entry_ts"] >= ts_s) & (cfg["entry_ts"] <= ts_e)
            met = trade_metrics(cfg["entry_ts"], cfg["pnl"], m)
            if met["n"] >= args.min_trades_oracle and met["net"] > best_net:
                best_net, best_ci = met["net"], ci
        sel["oracle"] = best_ci

        for pol in policies:
            cfg = configs[sel[pol]]
            m = (cfg["entry_ts"] >= ts_s) & (cfg["entry_ts"] <= ts_e)
            met = trade_metrics(cfg["entry_ts"], cfg["pnl"], m)
            per_period[pol].append(met)
            per_period_rows.append({
                "period": pi + 1, "regime": cur_reg, "policy": pol,
                "key": str(cfg["key"]), "net": met["net"],
                "n": met["n"], "win": met["win"], "mean": met["mean"],
            })
        selected_log.append({
            "period": pi + 1, "regime": cur_reg,
            **{f"{pol}_key": str(configs[sel[pol]]["key"]) for pol in policies},
        })

    # Aggregate.
    summary = {}
    rows = []
    for pol in policies:
        nets = np.array([m["net"] for m in per_period[pol]], dtype=float)
        trades = np.array([m["n"] for m in per_period[pol]], dtype=int)
        wins = np.array([m["win"] for m in per_period[pol]], dtype=float)
        eq = np.concatenate(([0.0], np.cumsum(nets)))
        peak = np.maximum.accumulate(eq)
        mdd = float(np.max(peak - eq)) if len(eq) else 0.0
        tot_tr = int(trades.sum())
        days = sum((te - ts) for ts, te in periods) / DAY_MS
        summary[pol] = {
            "periods": len(periods),
            "total_net_pct": float(nets.sum()),
            "mean_period_net_pct": float(nets.mean()) if len(nets) else 0.0,
            "median_period_net_pct": float(np.median(nets)) if len(nets) else 0.0,
            "pct_profitable_periods": float((nets > 0).mean() * 100.0) if len(nets) else 0.0,
            "max_drawdown_pct": mdd,
            "total_trades": tot_tr,
            "trades_per_month": tot_tr / (days / 30.4375) if days > 0 else 0.0,
            "mean_win_rate": float(np.average(wins, weights=trades)) if tot_tr > 0 else 0.0,
        }
        rows.append({"policy": pol, **summary[pol]})

    outdir = Path(args.out)
    outdir.mkdir(parents=True, exist_ok=True)
    df = pd.DataFrame(rows)
    df.to_csv(outdir / "policy_summary.csv", index=False)
    pd.DataFrame(selected_log).to_csv(outdir / "selected_configs.csv", index=False)
    pd.DataFrame(per_period_rows).to_csv(outdir / "per_period.csv", index=False)
    with (outdir / "summary.json").open("w") as fh:
        json.dump({"args": vars(args), "summary": summary,
                   "elapsed_sec": time.time() - t0,
                   "n_configs": len(configs), "n_periods": len(periods)}, fh, indent=2)

    pd.set_option("display.width", 240)
    pd.set_option("display.max_columns", 40)
    print("\n=== POLICY COMPARISON (purged, monthly rebalance) ===")
    print(df.to_string(index=False))
    print(f"\nelapsed {time.time()-t0:.0f}s -> {outdir}")


if __name__ == "__main__":
    main()

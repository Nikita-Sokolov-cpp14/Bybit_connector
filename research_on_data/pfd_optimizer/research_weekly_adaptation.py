#!/usr/bin/env python3
"""Weekly adaptation with 3-month training, top-k ensemble, hysteresis and
regime-change trigger.

Design:
  - last ~455 days of data (90-day train + 52 weekly test blocks);
  - every week: train on the previous 90 days;
  - reduced grid: only sigma x take_profit (other params fixed to the current
    live configuration);
  - select top-k configs by train weighted expectancy, with min train trades
    of 20 or 30;
  - compare top1, top5, top5 with dwell hysteresis, and top5 with a
    regime-change trigger;
  - regime features are computed from the last completed week vs the previous
    12 weeks: volatility, 7d trend, lag-1 autocorrelation, log volume.
    A regime change is flagged when max |z| > threshold.

Example:
    python research_weekly_adaptation.py \
      --data ../data_loader/BTCUSDT/aggregate_1s.csv \
      --out output/research/weekly_adapt
"""
from __future__ import annotations

import argparse
from pathlib import Path

import numpy as np
import pandas as pd

from pfd_optimizer.backtest import run_backtest
from pfd_optimizer.data_loader import df_to_arrays, load_aggregated_1s
from pfd_optimizer.metrics import compute_metrics, time_in_position_sec
from pfd_optimizer.pfd_indicator import (
    aggregate_intervals,
    compute_pfd_components,
    compute_regime_features,
    compute_signals_from_components,
)


def _metrics(res, start_ts: int, end_ts: int, fee_bps: float, half_life_days: float | None) -> dict:
    trades = res.to_frame()
    total_sec = max(0.0, (end_ts - start_ts) / 1000.0)
    period_days = total_sec / 86400.0
    in_pos = time_in_position_sec(res.entry_ts, res.exit_ts, start_ts, end_ts)
    weights = None
    if half_life_days and half_life_days > 0 and len(res.entry_ts):
        age_days = (int(end_ts) - res.entry_ts.astype(np.int64)) / 86400000.0
        weights = np.power(0.5, np.maximum(age_days, 0.0) / float(half_life_days))
    return compute_metrics(
        trades,
        0,
        0,
        in_pos,
        total_sec,
        fee_bps=fee_bps,
        recency_weights=weights,
        period_days=period_days,
    )


def _weekly_features(hourly_ts, hourly_close, hourly_volume, start_ts: int, end_ts: int):
    i0 = int(np.searchsorted(hourly_ts, start_ts, side="left"))
    i1 = int(np.searchsorted(hourly_ts, end_ts, side="left"))
    if i1 - i0 < 12:
        return np.array([np.nan, np.nan, np.nan, np.nan], dtype=float)
    close = hourly_close[i0:i1]
    volume = hourly_volume[i0:i1]
    ret = close[1:] / close[:-1] - 1.0
    vol = float(np.std(ret, ddof=1)) if len(ret) > 1 else np.nan
    trend = float(close[-1] / close[0] - 1.0)
    if len(ret) > 2 and np.std(ret[1:]) > 1e-12 and np.std(ret[:-1]) > 1e-12:
        ac = float(np.corrcoef(ret[1:], ret[:-1])[0, 1])
    else:
        ac = np.nan
    log_volume = float(np.log1p(np.mean(volume)))
    return np.array([vol, trend, ac, log_volume], dtype=float)


def _regime_z(feature_current, feature_train):
    mean = np.nanmean(feature_train, axis=0)
    std = np.nanstd(feature_train, axis=0)
    z = np.zeros_like(feature_current)
    for j in range(len(feature_current)):
        if np.isfinite(feature_current[j]) and np.isfinite(mean[j]) and std[j] > 1e-12:
            z[j] = (feature_current[j] - mean[j]) / std[j]
    return z


def _select(candidates, week_idx: int, min_trades: int, top_k: int):
    valid = []
    for cfg in candidates:
        m = cfg["train"][week_idx]
        if (
            m["num_trades"] >= min_trades
            and m["profit_factor"] >= 1.0
            and m["max_drawdown_pct"] <= 20.0
            and m["weighted_expectancy_pct"] > 0.0
        ):
            valid.append((m["weighted_expectancy_pct"], cfg))
    valid.sort(key=lambda x: x[0], reverse=True)
    return [cfg for _, cfg in valid[:top_k]]


def _ensemble_test(selected, week_idx: int):
    if not selected:
        return {
            "net_pnl_pct": 0.0,
            "num_trades": 0,
            "win_rate": 0.0,
            "active_configs": 0,
        }
    nets = []
    trades = 0
    wins = 0.0
    for cfg in selected:
        m = cfg["test"][week_idx]
        nets.append(m["net_pnl_pct"])
        trades += m["num_trades"]
        wins += m["win_rate"] * m["num_trades"]
    return {
        "net_pnl_pct": float(np.mean(nets)),
        "num_trades": int(trades),
        "win_rate": float(wins / trades) if trades > 0 else 0.0,
        "active_configs": int(len(selected)),
    }


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--data", default="../data_loader/BTCUSDT/aggregate_1s.csv")
    p.add_argument("--interval", type=int, default=60)
    p.add_argument("--window", type=int, default=120)
    p.add_argument("--recent-days", type=int, default=455)
    p.add_argument("--train-days", type=int, default=90)
    p.add_argument("--test-days", type=int, default=7)
    p.add_argument("--weeks", type=int, default=52)
    p.add_argument("--sigmas", default="2.0,2.5,3.0,3.5")
    p.add_argument("--take-profits", default="0.01,0.015,0.02,0.03,0.05")
    p.add_argument("--stop-loss", type=float, default=0.005)
    p.add_argument("--max-hold-sec", type=int, default=86400)
    p.add_argument("--confirm", type=int, default=1)
    p.add_argument("--intz-weight", type=float, default=1.0)
    p.add_argument("--vol-window", type=int, default=720)
    p.add_argument("--vol-min", type=float, default=0.8)
    p.add_argument("--vol-max", type=float, default=1e9)
    p.add_argument("--fee-bps", type=float, default=16.0)
    p.add_argument("--max-gap-sec", type=float, default=3600.0)
    p.add_argument("--train-half-life-days", type=float, default=30.0)
    p.add_argument("--top-k", type=int, default=5)
    p.add_argument("--min-trades", default="20,30")
    p.add_argument("--regime-z", type=float, default=2.0)
    p.add_argument("--dwells", default="2,4")
    p.add_argument("--out", default="output/research/weekly_adapt")
    args = p.parse_args()

    df = load_aggregated_1s(args.data)
    cutoff = int(df["ts"].max()) - args.recent_days * 86400000
    df = df[df["ts"] >= cutoff].reset_index(drop=True)
    arrays_1s = df_to_arrays(df)
    d = aggregate_intervals(df, args.interval)
    comp = compute_pfd_components(d, args.window, "vwap", max_gap_sec=args.max_gap_sec)
    regime = compute_regime_features(
        d, comp, price_source="vwap", autocorr_window=0,
        vol_window=args.vol_window, max_gap_sec=args.max_gap_sec,
    )
    vr = regime["vol_ratio"]

    sig_ts = d["close_last_ts"].to_numpy(dtype=np.int64)
    entry_px = d["close_last"].to_numpy(dtype=np.float64)
    sigmas = [float(x) for x in args.sigmas.split(",")]
    tps = [float(x) for x in args.take_profits.split(",")]
    min_trades_list = [int(x) for x in args.min_trades.split(",")]
    dwells = [int(x) for x in args.dwells.split(",")]

    signal_arrays = {}
    for sigma in sigmas:
        s = compute_signals_from_components(
            d, comp, sigma,
            signal_mode="momentum",
            confirm_intervals=args.confirm,
            trend_ema_span=0,
            direction="both",
            pz_weight=1.0,
            intz_weight=args.intz_weight,
            vol_window=args.vol_window,
            vol_ratio_min=args.vol_min,
            vol_ratio_max=args.vol_max,
            vol_ratio=vr,
        )
        signal_arrays[sigma] = s

    # Hourly bars for regime features.
    hour_ms = 3600 * 1000
    hourly = d.assign(hour=(d["ts_interval"] // hour_ms) * hour_ms).groupby("hour").agg(
        close=("close_last", "last"),
        buy=("buy_vol_acc", "sum"),
        sell=("sell_vol_acc", "sum"),
    ).reset_index()
    hourly_ts = hourly["hour"].to_numpy(dtype=np.int64)
    hourly_close = hourly["close"].to_numpy(dtype=np.float64)
    hourly_volume = (hourly["buy"] + hourly["sell"]).to_numpy(dtype=np.float64)

    ts_min = int(df["ts"].min())
    ts_max = int(df["ts"].max())
    day_ms = 86400000
    train_ms = args.train_days * day_ms
    test_ms = args.test_days * day_ms

    weeks = []
    for i in range(args.weeks):
        test_start = ts_min + train_ms + i * test_ms
        test_end = min(test_start + test_ms - 1, ts_max)
        if test_start >= ts_max:
            break
        weeks.append({
            "week": i + 1,
            "train_start": test_start - train_ms,
            "train_end": test_start - 1,
            "test_start": test_start,
            "test_end": test_end,
        })

    # Precompute train/test metrics for every config and week.
    configs = []
    for sigma in sigmas:
        sig = signal_arrays[sigma]
        for tp in tps:
            cfg = {"sigma": sigma, "take_profit": tp, "train": [], "test": []}
            for w in weeks:
                tr = run_backtest(
                    sig_ts, sig, entry_px, arrays_1s,
                    tp, args.stop_loss, args.max_hold_sec,
                    args.fee_bps, True, w["train_start"], w["train_end"],
                    max_gap_sec=args.max_gap_sec,
                )
                tr_m = _metrics(tr, w["train_start"], w["train_end"], args.fee_bps, args.train_half_life_days)
                te = run_backtest(
                    sig_ts, sig, entry_px, arrays_1s,
                    tp, args.stop_loss, args.max_hold_sec,
                    args.fee_bps, True, w["test_start"], w["test_end"],
                    max_gap_sec=args.max_gap_sec,
                )
                te_m = _metrics(te, w["test_start"], w["test_end"], args.fee_bps, None)
                cfg["train"].append(tr_m)
                cfg["test"].append(te_m)
            configs.append(cfg)

    # Regime features: current completed week vs previous 12 weeks.
    regime_rows = []
    regime_change = []
    for w in weeks:
        end_ts = w["test_start"]
        cur = _weekly_features(hourly_ts, hourly_close, hourly_volume, end_ts - test_ms, end_ts)
        train = np.vstack([
            _weekly_features(
                hourly_ts, hourly_close, hourly_volume,
                end_ts - test_ms * (j + 1), end_ts - test_ms * j,
            )
            for j in range(1, 13)
        ])
        z = _regime_z(cur, train)
        max_abs = float(np.nanmax(np.abs(z))) if np.isfinite(z).any() else 0.0
        changed = bool(max_abs > args.regime_z)
        reasons = []
        names = ["vol", "trend", "autocorr", "volume"]
        for name, val in zip(names, z):
            if np.isfinite(val) and abs(val) > args.regime_z:
                reasons.append(f"{name}({val:+.1f})")
        regime_change.append(changed)
        regime_rows.append({
            "week": w["week"],
            "test_start": w["test_start"],
            "z_vol": z[0], "z_trend": z[1], "z_autocorr": z[2], "z_volume": z[3],
            "max_abs_z": max_abs,
            "regime_change": changed,
            "reasons": ";".join(reasons),
        })

    outdir = Path(args.out)
    outdir.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(regime_rows).to_csv(outdir / "regime_log.csv", index=False)

    summary_rows = []
    selected_log = []

    def simulate(min_trades: int, mode: str, dwell: int, use_regime: bool):
        current = []
        weeks_since = 10**9
        rows = []
        for i, w in enumerate(weeks):
            scheduled = (i == 0) or (weeks_since >= dwell)
            forced = bool(use_regime and regime_change[i] and weeks_since >= 1)
            if mode == "top1":
                selected = _select(configs, i, min_trades, 1)
            elif mode == "top5":
                selected = _select(configs, i, min_trades, args.top_k)
            else:
                if scheduled or forced or not current:
                    current = _select(configs, i, min_trades, args.top_k)
                    weeks_since = 0
                    for cfg in current:
                        selected_log.append({
                            "min_trades": min_trades,
                            "mode": mode,
                            "dwell": dwell,
                            "week": w["week"],
                            "sigma": cfg["sigma"],
                            "take_profit": cfg["take_profit"],
                        })
                selected = current
            weeks_since += 1
            ens = _ensemble_test(selected, i)
            ens.update({
                "min_trades": min_trades,
                "mode": mode,
                "dwell": dwell,
                "week": w["week"],
                "test_start": w["test_start"],
                "test_end": w["test_end"],
                "regime_change": regime_change[i],
                "selected": len(selected),
            })
            rows.append(ens)
        dfw = pd.DataFrame(rows)
        pnl = dfw["net_pnl_pct"].to_numpy(dtype=float)
        eq = np.concatenate(([0.0], np.cumsum(pnl)))
        peak = np.maximum.accumulate(eq)
        mdd = float(np.max(peak - eq)) if len(eq) else 0.0
        summary_rows.append({
            "min_trades": min_trades,
            "mode": mode,
            "dwell": dwell,
            "use_regime": use_regime,
            "weeks": len(dfw),
            "trades": int(dfw["num_trades"].sum()),
            "mean_week_net_pct": float(np.mean(pnl)) if len(pnl) else 0.0,
            "median_week_net_pct": float(np.median(pnl)) if len(pnl) else 0.0,
            "mean_win_rate": float(dfw["win_rate"].mean()) if len(dfw) else 0.0,
            "profitable_weeks_pct": float(np.mean(pnl > 0) * 100.0) if len(pnl) else 0.0,
            "cumulative_net_pct": float(np.sum(pnl)),
            "max_drawdown_pct": mdd,
            "worst_week_pct": float(np.min(pnl)) if len(pnl) else 0.0,
            "avg_selected": float(dfw["selected"].mean()) if len(dfw) else 0.0,
        })
        dfw.to_csv(outdir / f"weekly_{min_trades}_{mode}_{dwell}.csv", index=False)

    for min_trades in min_trades_list:
        simulate(min_trades, "top1", 1, False)
        simulate(min_trades, "top5", 1, False)
        for dwell in dwells:
            simulate(min_trades, "top5_dwell", dwell, False)
            simulate(min_trades, "top5_regime", dwell, True)

    summary = pd.DataFrame(summary_rows)
    summary.to_csv(outdir / "summary.csv", index=False)
    pd.DataFrame(selected_log).to_csv(outdir / "selected_configs.csv", index=False)

    pd.set_option("display.width", 320)
    pd.set_option("display.max_columns", 40)
    print(summary.to_string(index=False))
    print(f"Saved to {outdir}")


if __name__ == "__main__":
    main()

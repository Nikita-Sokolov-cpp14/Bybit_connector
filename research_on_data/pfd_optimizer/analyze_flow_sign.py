#!/usr/bin/env python3
"""Analyse the flow-sign experiment (config_flow_sign_2y.yaml) output.

Groups configs into signal families:
    base       intz_weight = +1, pz_weight = 1   -> pz - intz  (live / divergence)
    pure_pz    intz_weight =  0, pz_weight = 1   -> pz          (known 2y candidate)
    pz+intz    intz_weight = -1, pz_weight = 1   -> pz + intz   (NEW)
    pure_flow  intz_weight = -1, pz_weight = 0   -> +intz       (NEW)
    flow_fade  intz_weight = +1, pz_weight = 0   -> -intz       (NEW)
    degenerate intz_weight =  0, pz_weight = 0   -> 0           (skip)
"""
from __future__ import annotations
import sys
from pathlib import Path
import numpy as np
import pandas as pd

pd.set_option("display.width", 260)
pd.set_option("display.max_columns", 60)
pd.set_option("display.max_colwidth", 20)


def family(pz_w: float, intz_w: float) -> str:
    if pz_w == 0.0 and intz_w == 0.0:
        return "degenerate"
    if pz_w == 0.0 and intz_w < 0.0:
        return "pure_flow"
    if pz_w == 0.0 and intz_w > 0.0:
        return "flow_fade"
    if pz_w > 0.0 and intz_w < 0.0:
        return "pz+intz"
    if pz_w > 0.0 and intz_w == 0.0:
        return "pure_pz"
    return "base"


def main(outdir: str, min_trades: int = 30) -> None:
    d = Path(outdir)
    s = pd.read_csv(d / "all_configs_test_summary.csv")
    s["family"] = [family(a, b) for a, b in zip(s["pz_weight"], s["intz_weight"])]
    s = s[s["family"] != "degenerate"].copy()

    print(f"configs (non-degenerate): {len(s)}   folds per config: {int(s['n_folds'].max())}")
    print("\n=== family overview (all configs, n>=%d total test trades) ===" % min_trades)
    f = s[s["total_test_trades"] >= min_trades]
    ov = f.groupby("family").agg(
        n_configs=("family", "size"),
        best_meanw_exp=("mean_test_weighted_expectancy_pct", "max"),
        best_median_net=("median_test_net_pnl_pct", "max"),
        med_of_meanw_exp=("mean_test_weighted_expectancy_pct", "median"),
        med_pct_prof=("pct_profitable_folds", "median"),
    ).sort_values("best_meanw_exp", ascending=False)
    print(ov.to_string())

    # Per family: best config by mean weighted expectancy that is also robust-ish.
    cols = [
        "family", "window_size", "sigma", "confirm_intervals", "vol_window",
        "take_profit", "stop_loss", "max_hold_sec",
        "total_test_trades", "mean_test_weighted_expectancy_pct",
        "median_test_weighted_expectancy_pct", "mean_test_net_pnl_pct",
        "median_test_net_pnl_pct", "mean_test_win_rate", "median_test_profit_factor",
        "median_test_max_consecutive_losses", "median_test_max_dd_pct",
        "pct_profitable_folds", "median_test_trades_per_month",
    ]
    for fam in ["pz+intz", "pure_flow", "flow_fade", "base", "pure_pz"]:
        g = f[f["family"] == fam]
        if g.empty:
            continue
        print(f"\n=== {fam}: top-5 by mean weighted expectancy (total trades>={min_trades}) ===")
        print(g.sort_values(["mean_test_weighted_expectancy_pct", "median_test_net_pnl_pct"],
                            ascending=False)[cols].head(5).to_string(index=False))

    # Honest per-fold selection (train-selected), summarised.
    agg_path = d / "aggregate_test.csv"
    if agg_path.exists():
        a = pd.read_csv(agg_path)
        print("\n=== honest per-fold train selection: aggregate of test metrics ===")
        for metric in ["test_net_pnl_pct", "test_expectancy_pct",
                       "test_weighted_expectancy_pct", "test_sharpe_trades",
                       "test_max_drawdown_pct", "test_num_trades"]:
            row = a[a["metric"] == metric]
            if len(row):
                r = row.iloc[0]
                print(f"  {metric:32s} median={r['median']:+.4f} mean={r['mean']:+.4f} "
                      f"min={r['min']:+.4f} max={r['max']:+.4f} prof%={r['pct_profitable_folds']:.1f}")

    # Per-fold best config chosen by the honest walk-forward.
    pf = d / "results_per_fold.csv"
    if pf.exists():
        p = pd.read_csv(pf)
        keep = [c for c in [
            "fold", "window_size", "sigma", "pz_weight", "intz_weight",
            "confirm_intervals", "vol_window", "take_profit", "stop_loss",
            "max_hold_sec", "test_net_pnl_pct", "test_weighted_expectancy_pct",
            "test_num_trades", "test_win_rate", "test_max_drawdown_pct",
        ] if c in p.columns]
        print("\n=== honest walk-forward: selected config per fold ===")
        print(p[keep].to_string(index=False))


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "output/research/flow_sign_2y",
         int(sys.argv[2]) if len(sys.argv) > 2 else 30)

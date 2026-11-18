#!/usr/bin/env python3
"""Re-optimization checks on the short (63-day) aggregated_1s file.

Two modes:

``--part split``
    Build a full grid on the file, compute train metrics (start .. --split-date)
    and test metrics (--split-date .. end) for every configuration, and save
    one row per config.  This answers: if we had re-optimized on the earlier
    part of the two months, would the selected configs have worked in the last
    two weeks?

``--part eval``
    Evaluate a list of named candidate configs over fixed windows
    (full 61d, last 21/14/7 days, Nov 15-17, Nov 16-18) and over the last
    8 weeks.  Used to compare the live config with re-optimized candidates.

Examples:
    python research_reopt_2m.py --part split --out output/research/reopt_2m
    python research_reopt_2m.py --part eval  --out output/research/reopt_2m
"""
from __future__ import annotations

import argparse
import itertools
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

# Live configuration (TP 2% / SL 0.5%).
CURRENT = dict(w=120, s=3.0, c=1, tr=0, intz=1.0, vw=720, vmin=0.8, vmax=1e9,
               tp=0.02, sl=0.005, hold=86400)

# Configs found by the two-month grid / earlier recent-regime work.
CANDIDATES = {
    "current_TP2_SL0.5": CURRENT,
    "A_TP2_SL2_c0": dict(w=120, s=3.0, c=0, tr=0, intz=1.0, vw=720, vmin=0.8,
                         vmax=1e9, tp=0.02, sl=0.02, hold=86400),
    "B_TP2_SL2_c1": dict(w=120, s=3.0, c=1, tr=0, intz=1.0, vw=720, vmin=0.8,
                         vmax=1e9, tp=0.02, sl=0.02, hold=86400),
    "C_TP2_SL1_c0": dict(w=120, s=3.0, c=0, tr=0, intz=1.0, vw=720, vmin=0.8,
                         vmax=1e9, tp=0.02, sl=0.01, hold=86400),
    "D_TP5_SL2_W360": dict(w=360, s=3.0, c=1, tr=0, intz=1.0, vw=720, vmin=0.8,
                           vmax=1.2, tp=0.05, sl=0.02, hold=86400),
    "E_TP2_SL1_W360_tr720": dict(w=360, s=3.0, c=0, tr=720, intz=0.5, vw=0,
                                 vmin=0.8, vmax=1.2, tp=0.02, sl=0.01, hold=43200),
    "F_TP3_SL1_W360_tr720": dict(w=360, s=3.0, c=0, tr=720, intz=1.0, vw=720,
                                 vmin=0.8, vmax=1.2, tp=0.03, sl=0.01, hold=86400),
    "C1_TP5_SL2": dict(w=120, s=2.5, c=1, tr=0, intz=0.5, vw=0, vmin=0.0,
                       vmax=1e9, tp=0.05, sl=0.02, hold=86400),
    "C2_TP2_SL2_s2.5": dict(w=120, s=2.5, c=0, tr=0, intz=1.0, vw=720, vmin=0.8,
                            vmax=1e9, tp=0.02, sl=0.02, hold=86400),
    "C3_TP5_SL2_12h": dict(w=120, s=2.5, c=1, tr=0, intz=0.0, vw=720, vmin=0.8,
                           vmax=1e9, tp=0.05, sl=0.02, hold=43200),
}

SIG_GRID = list(itertools.product(
    [120, 360], [2.5, 3.0, 3.5], [0, 1], [0, 720], [0.0, 0.5, 1.0],
    [0, 720], [0.0, 0.8], [1e9, 1.2],
))
EXIT_GRID = list(itertools.product(
    [0.015, 0.02, 0.03, 0.05], [0.005, 0.01, 0.02], [43200, 86400],
))


class Data:
    def __init__(self, path: str, interval: int = 60, gap: float = 3600.0) -> None:
        self.df = load_aggregated_1s(path)
        self.arrays_1s = df_to_arrays(self.df)
        self.d = aggregate_intervals(self.df, interval)
        self.ts = self.d["close_last_ts"].to_numpy(dtype=np.int64)
        self.px = self.d["close_last"].to_numpy(dtype=np.float64)
        self.vwap = self.d["vwap_last"].to_numpy(dtype=np.float64)
        self.ts_min = int(self.df["ts"].min())
        self.ts_max = int(self.df["ts"].max())
        self.gap = gap
        self._comp: dict[int, dict] = {}

    def components(self, window: int) -> dict:
        if window not in self._comp:
            self._comp[window] = compute_pfd_components(
                self.d, window, "vwap", max_gap_sec=self.gap
            )
        return self._comp[window]

    def signal(self, cfg: dict) -> np.ndarray:
        comp = self.components(cfg["w"])
        regime = compute_regime_features(
            self.d, comp, price_source="vwap", autocorr_window=0,
            vol_window=cfg["vw"], max_gap_sec=self.gap,
        )
        return compute_signals_from_components(
            self.d, comp, cfg["s"], signal_mode="momentum",
            confirm_intervals=cfg["c"], trend_ema_span=cfg["tr"],
            trend_filter_mode="aligned", direction="both", pz_weight=1.0,
            intz_weight=cfg["intz"], trend_prices=self.vwap,
            trend_strength_min=0.0, autocorr_window=0, autocorr_mode="follow",
            autocorr_threshold=0.0, autocorr=regime.get("autocorr"),
            vol_window=cfg["vw"], vol_ratio_min=cfg["vmin"],
            vol_ratio_max=cfg["vmax"], vol_ratio=regime.get("vol_ratio"),
        )

    def backtest(self, signal: np.ndarray, cfg: dict, start: int, end: int):
        return run_backtest(
            self.ts, signal, self.px, self.arrays_1s, cfg["tp"], cfg["sl"],
            cfg["hold"], 16.0, True, start_ts=int(start), end_ts=int(end),
            max_gap_sec=self.gap,
        )

    def metrics(self, res, start: int, end: int, half_life: float = 14.0) -> dict:
        trades = res.to_frame()
        total_sec = max(0.0, (end - start) / 1000.0)
        in_pos = time_in_position_sec(res.entry_ts, res.exit_ts, start, end)
        weights = None
        if half_life and len(res.entry_ts):
            age_days = (int(end) - res.entry_ts.astype(np.int64)) / 86400000.0
            weights = np.power(0.5, np.maximum(age_days, 0.0) / float(half_life))
        return compute_metrics(
            trades, 0, 0, in_pos, total_sec, fee_bps=16.0,
            recency_weights=weights, period_days=total_sec / 86400000.0,
        )


def split_mode(data: Data, split_date: str, outdir: Path) -> None:
    train_s, train_e = data.ts_min, int(pd.Timestamp(split_date, tz="UTC").timestamp() * 1000) - 1
    test_s, test_e = train_e + 1, data.ts_max
    print("train", pd.to_datetime(train_s, unit="ms"), pd.to_datetime(train_e, unit="ms"))
    print("test ", pd.to_datetime(test_s, unit="ms"), pd.to_datetime(test_e, unit="ms"))

    rows = []
    for w in sorted({g[0] for g in SIG_GRID}):
        comp = data.components(w)
        for sig_p in SIG_GRID:
            if sig_p[0] != w:
                continue
            w_, sigma, confirm, trend, intz, vw, vmin, vmax = sig_p
            cfg = dict(w=w_, s=sigma, c=confirm, tr=trend, intz=intz, vw=vw,
                       vmin=vmin, vmax=vmax, tp=0.02, sl=0.005, hold=86400)
            signal = data.signal(cfg)
            for tp, sl, hold in EXIT_GRID:
                ecfg = dict(cfg, tp=tp, sl=sl, hold=hold)
                tr = data.metrics(data.backtest(signal, ecfg, train_s, train_e), train_s, train_e)
                te = data.metrics(data.backtest(signal, ecfg, test_s, test_e), test_s, test_e)
                rows.append(dict(
                    w=w_, sigma=sigma, c=confirm, trend=trend, intz=intz, vw=vw,
                    vmin=vmin, vmax=vmax, tp=tp, sl=sl, hold=hold,
                    tr_trades=tr["num_trades"], tr_net=tr["net_pnl_pct"],
                    tr_wexp=tr["weighted_expectancy_pct"], tr_pf=tr["profit_factor"],
                    tr_dd=tr["max_drawdown_pct"], tr_streak=tr["max_consecutive_losses"],
                    te_trades=te["num_trades"], te_net=te["net_pnl_pct"],
                    te_wexp=te["weighted_expectancy_pct"], te_pf=te["profit_factor"],
                    te_dd=te["max_drawdown_pct"], te_streak=te["max_consecutive_losses"],
                    te_win=te["win_rate"],
                ))

    df = pd.DataFrame(rows)
    outdir.mkdir(parents=True, exist_ok=True)
    df.to_csv(outdir / "train_test_all.csv", index=False)
    print(f"saved {len(df)} rows to {outdir / 'train_test_all.csv'}")


def eval_mode(data: Data, outdir: Path) -> None:
    end = data.ts_max
    windows = {
        "full61d": (end - 61 * 86400000, end),
        "last21d": (end - 21 * 86400000, end),
        "last14d": (end - 14 * 86400000, end),
        "last7d": (end - 7 * 86400000, end),
        "nov15_17": (int(pd.Timestamp("2026-11-15", tz="UTC").timestamp() * 1000),
                     int(pd.Timestamp("2026-11-18", tz="UTC").timestamp() * 1000) - 1),
        "nov16_18": (int(pd.Timestamp("2026-11-16", tz="UTC").timestamp() * 1000), end),
    }

    rows = []
    weekly = []
    for name, cfg in CANDIDATES.items():
        signal = data.signal(cfg)
        for wn, (s, e) in windows.items():
            m = data.metrics(data.backtest(signal, cfg, s, e), s, e)
            rows.append(dict(
                cand=name, window=wn, trades=m["num_trades"],
                win=round(m["win_rate"], 4), net=round(m["net_pnl_pct"], 3),
                w_exp=round(m["weighted_expectancy_pct"], 3),
                pf=round(m["profit_factor"], 3), sharpe=round(m["sharpe_trades"], 3),
                dd=round(m["max_drawdown_pct"], 3), streak=m["max_consecutive_losses"],
                tp=m["tp_count"], sl=m["sl_count"], to=m["timeout_count"],
            ))
        for i in range(8):
            e = end - i * 7 * 86400000
            s = e - 7 * 86400000
            m = data.metrics(data.backtest(signal, cfg, s, e), s, e)
            weekly.append(dict(
                cand=name, week=f"-{i}w", trades=m["num_trades"],
                win=round(m["win_rate"], 3), net=round(m["net_pnl_pct"], 3),
                pf=round(m["profit_factor"], 3), dd=round(m["max_drawdown_pct"], 3),
                streak=m["max_consecutive_losses"],
            ))

    outdir.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(rows).to_csv(outdir / "candidates_eval.csv", index=False)
    pd.DataFrame(weekly).to_csv(outdir / "candidates_weekly.csv", index=False)

    pd.set_option("display.width", 320)
    pd.set_option("display.max_columns", 40)
    for wn in windows:
        print(f"\n=== {wn} ===")
        q = pd.DataFrame(rows)
        print(q[q.window == wn].drop(columns=["window"]).to_string(index=False))
    print("\nweekly net %:")
    print(pd.DataFrame(weekly).pivot(index="week", columns="cand", values="net").to_string())


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--data", default="../aggregated_1s/aggregated_1s.csv")
    p.add_argument("--part", choices=["split", "eval"], required=True)
    p.add_argument("--split-date", default="2026-11-02")
    p.add_argument("--out", default="output/research/reopt_2m")
    args = p.parse_args()

    data = Data(args.data)
    outdir = Path(args.out)
    if args.part == "split":
        split_mode(data, args.split_date, outdir)
    else:
        eval_mode(data, outdir)


if __name__ == "__main__":
    main()

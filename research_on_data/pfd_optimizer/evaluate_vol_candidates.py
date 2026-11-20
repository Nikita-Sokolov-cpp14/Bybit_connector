#!/usr/bin/env python3
"""Evaluate top configs from the 2-month vol-filter search on fixed windows."""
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

DAY = 86400000
GAP = 3600.0
LIVE = dict(w=120, s=3.0, c=1, tr=0, intz=1.0, vw=720, vmin=0.8, vmax=1e9,
            v24=0.0, v1=0.0, vs=0.0, tp=0.02, sl=0.005, hold=86400)


def row_to_cfg(r: pd.Series) -> dict:
    return dict(w=int(r.window_size), s=float(r.sigma),
                c=int(r.confirm_intervals), tr=int(r.trend_ema_span),
                intz=float(r.intz_weight), vw=int(r.vol_window),
                vmin=float(r.vol_ratio_min), vmax=float(r.vol_ratio_max),
                v24=float(r.vol24_max), v1=float(r.vol1h_max),
                vs=float(r.volspike_max), tp=float(r.take_profit),
                sl=float(r.stop_loss), hold=int(r.max_hold_sec))


def cfg_key(c: dict) -> tuple:
    return tuple(c[k] for k in ["w", "s", "c", "tr", "intz", "vw", "vmin", "vmax",
                                "v24", "v1", "vs", "tp", "sl", "hold"])


class Data:
    def __init__(self, path: str) -> None:
        self.df = load_aggregated_1s(path)
        self.arrays = df_to_arrays(self.df)
        self.d = aggregate_intervals(self.df, 60)
        self.ts = self.d["close_last_ts"].to_numpy(np.int64)
        self.px = self.d["close_last"].to_numpy(np.float64)
        self.vwap = self.d["vwap_last"].to_numpy(np.float64)
        self._comp = {}
        self._reg = {}

    def comp(self, w: int):
        if w not in self._comp:
            self._comp[w] = compute_pfd_components(self.d, w, "vwap", max_gap_sec=GAP)
        return self._comp[w]

    def reg(self, w: int):
        if w not in self._reg:
            self._reg[w] = compute_regime_features(
                self.d, self.comp(w), price_source="vwap", autocorr_window=0,
                vol_window=720, max_gap_sec=GAP)
        return self._reg[w]

    def signal(self, c: dict):
        comp = self.comp(c["w"])
        reg = self.reg(c["w"])
        return compute_signals_from_components(
            self.d, comp, c["s"], signal_mode="momentum",
            confirm_intervals=c["c"], trend_ema_span=c["tr"],
            trend_filter_mode="aligned", direction="both", pz_weight=1.0,
            intz_weight=c["intz"], trend_prices=self.vwap,
            trend_strength_min=0.0, autocorr_window=0, autocorr_mode="follow",
            autocorr_threshold=0.0, autocorr=reg.get("autocorr"),
            vol_window=c["vw"], vol_ratio_min=c["vmin"], vol_ratio_max=c["vmax"],
            vol_ratio=reg.get("vol_ratio") if c["vw"] else None,
            vol24_max=c["v24"], vol1h_max=c["v1"], volspike_max=c["vs"],
            vol24=reg.get("vol24"), vol1h=reg.get("vol1h"),
            volspike=reg.get("volspike"))

    def metrics(self, res, start, end, hl=14.0):
        trades = res.to_frame()
        total = max(0.0, (end - start) / 1000.0)
        inpos = time_in_position_sec(res.entry_ts, res.exit_ts, start, end)
        w = None
        if hl and len(res.entry_ts):
            age = (int(end) - res.entry_ts.astype(np.int64)) / 86400000.0
            w = np.power(0.5, np.maximum(age, 0.0) / hl)
        return compute_metrics(trades, 0, 0, inpos, total, fee_bps=16.0,
                               recency_weights=w, period_days=total / 86400000.0)


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--data", default="../aggregated_1s/aggregated_1s.csv")
    p.add_argument("--results", default="output/research/reopt_2m_vol/direct")
    p.add_argument("--out", default="output/research/reopt_2m_vol")
    p.add_argument("--top", type=int, default=5)
    args = p.parse_args()

    d = pd.read_csv(Path(args.results) / "all_configs_test_metrics.csv")
    d = d[d.test_num_trades >= 15].copy()
    picks: dict[str, dict] = {"live": LIVE}

    def add(name, row):
        c = row_to_cfg(row)
        if cfg_key(c) not in {cfg_key(v) for v in picks.values()}:
            picks[name] = c

    add("best_wexp", d.sort_values("test_weighted_expectancy_pct", ascending=False).iloc[0])
    add("best_net", d.sort_values("test_net_pnl_pct", ascending=False).iloc[0])
    live_exit = d[(d.take_profit == 0.02) & (d.stop_loss == 0.005)]
    if len(live_exit):
        add("best_live_exit_wexp",
            live_exit.sort_values("test_weighted_expectancy_pct", ascending=False).iloc[0])
        add("best_live_exit_net",
            live_exit.sort_values("test_net_pnl_pct", ascending=False).iloc[0])
    sl2 = d[(d.take_profit == 0.02) & (d.stop_loss == 0.02)]
    if len(sl2):
        add("best_TP2_SL2", sl2.sort_values("test_weighted_expectancy_pct", ascending=False).iloc[0])
    tp5 = d[(d.take_profit == 0.05) & (d.stop_loss == 0.02)]
    if len(tp5):
        add("best_TP5_SL2", tp5.sort_values("test_weighted_expectancy_pct", ascending=False).iloc[0])

    data = Data(args.data)
    end = int(data.df["ts"].max())
    windows = {
        "full61d": (end - 61 * DAY, end),
        "last21d": (end - 21 * DAY, end),
        "last14d": (end - 14 * DAY, end),
        "last7d": (end - 7 * DAY, end),
        "calm_sep20_oct31": (int(pd.Timestamp("2026-09-20", tz="UTC").timestamp() * 1000),
                             int(pd.Timestamp("2026-11-01", tz="UTC").timestamp() * 1000) - 1),
        "nov01_11": (int(pd.Timestamp("2026-11-01", tz="UTC").timestamp() * 1000),
                     int(pd.Timestamp("2026-11-12", tz="UTC").timestamp() * 1000) - 1),
        "nov12_18": (int(pd.Timestamp("2026-11-12", tz="UTC").timestamp() * 1000), end),
        "nov15_17": (int(pd.Timestamp("2026-11-15", tz="UTC").timestamp() * 1000),
                     int(pd.Timestamp("2026-11-18", tz="UTC").timestamp() * 1000) - 1),
        "nov16_18": (int(pd.Timestamp("2026-11-16", tz="UTC").timestamp() * 1000), end),
    }

    rows, weekly = [], []
    for name, c in picks.items():
        sig = data.signal(c)
        for wn, (s, e) in windows.items():
            res = run_backtest(
                data.ts, sig, data.px, data.arrays, c["tp"], c["sl"], c["hold"],
                16.0, True, start_ts=s, end_ts=e, max_gap_sec=GAP)
            m = data.metrics(res, s, e)
            rows.append(dict(cand=name, window=wn, trades=m["num_trades"],
                             win=round(m["win_rate"], 4), net=round(m["net_pnl_pct"], 3),
                             w_exp=round(m["weighted_expectancy_pct"], 3),
                             pf=round(m["profit_factor"], 3), dd=round(m["max_drawdown_pct"], 3),
                             streak=m["max_consecutive_losses"],
                             tp=m["tp_count"], sl=m["sl_count"], to=m["timeout_count"],
                             **{f"p_{k}": v for k, v in c.items()}))
        for i in range(8):
            e = end - i * 7 * DAY
            s = e - 7 * DAY
            m = data.metrics(run_backtest(
                data.ts, sig, data.px, data.arrays, c["tp"], c["sl"], c["hold"],
                16.0, True, start_ts=s, end_ts=e, max_gap_sec=GAP), s, e)
            weekly.append(dict(cand=name, week=f"-{i}w", trades=m["num_trades"],
                               net=round(m["net_pnl_pct"], 3),
                               pf=round(m["profit_factor"], 3),
                               dd=round(m["max_drawdown_pct"], 3),
                               streak=m["max_consecutive_losses"]))

    out = Path(args.out)
    pd.DataFrame(rows).to_csv(out / "candidates_eval.csv", index=False)
    pd.DataFrame(weekly).to_csv(out / "candidates_weekly.csv", index=False)
    pd.set_option("display.width", 340)
    pd.set_option("display.max_columns", 50)
    ev = pd.DataFrame(rows)
    for wn in ["full61d", "last14d", "last7d", "nov15_17", "nov16_18"]:
        print(f"\n=== {wn} ===")
        print(ev[ev.window == wn][["cand", "trades", "win", "net", "w_exp", "pf", "dd", "streak", "tp", "sl", "to"]].to_string(index=False))
    print("\nweekly net:")
    print(pd.DataFrame(weekly).pivot(index="week", columns="cand", values="net").to_string())
    print("\nparams:")
    for name, c in picks.items():
        print(name, c)


if __name__ == "__main__":
    main()

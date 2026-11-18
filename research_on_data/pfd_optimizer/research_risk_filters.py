#!/usr/bin/env python3
"""Protective mechanisms against high-volatility loss clusters.

Motivated by 2026-11-15..18, when the live TP2/SL0.5 config produced 7
consecutive losses while 1h realized volatility doubled.

Tested on the 63-day aggregated_1s file:
  - volatility-scaled stop loss (ATR-based, per-signal);
  - volatility kill-switch (block entries above a vol threshold);
  - volatility-spike filter (1h vol / 24h vol);
  - trend alignment filters (EMA 6..72h);
  - cooldown after N consecutive losses;
  - post-gap guard;
  - combinations.

Usage:
    python research_risk_filters.py --data ../aggregated_1s/aggregated_1s.csv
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

CURRENT = dict(w=120, s=3.0, c=1, tr=0, intz=1.0, vw=720, vmin=0.8, vmax=1e9,
               tp=0.02, sl=0.005, hold=86400)
DAY = 86400000
YEAR_MIN = 365 * 24 * 60


class Data:
    def __init__(self, path: str, interval: int = 60, gap: float = 3600.0) -> None:
        self.df = load_aggregated_1s(path)
        self.arrays_1s = df_to_arrays(self.df)
        self.d = aggregate_intervals(self.df, interval)
        self.ts = self.d["close_last_ts"].to_numpy(dtype=np.int64)
        self.px = self.d["close_last"].to_numpy(dtype=np.float64)
        self.vwap = self.d["vwap_last"].to_numpy(dtype=np.float64)
        self.high = self.d["high_max"].to_numpy(dtype=np.float64) if "high_max" in self.d else self.d["high"].to_numpy(dtype=np.float64)
        self.low = self.d["low_min"].to_numpy(dtype=np.float64) if "low_min" in self.d else self.d["low"].to_numpy(dtype=np.float64)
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

    def backtest(self, signal: np.ndarray, cfg: dict, start: int, end: int,
                 sl_arr: np.ndarray | None = None, tp_arr: np.ndarray | None = None):
        if sl_arr is not None and tp_arr is None:
            tp_arr = np.full(len(signal), float(cfg["tp"]), dtype=np.float64)
        return run_backtest(
            self.ts, signal, self.px, self.arrays_1s, cfg["tp"], cfg["sl"],
            cfg["hold"], 16.0, True, start_ts=int(start), end_ts=int(end),
            max_gap_sec=self.gap, stop_loss_arr=sl_arr, take_profit_arr=tp_arr,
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


def rolling_vol(close: np.ndarray, bars: int) -> np.ndarray:
    r = np.zeros_like(close)
    r[1:] = np.log(close[1:] / close[:-1])
    s = pd.Series(r).rolling(bars, min_periods=bars // 4).std()
    return (s * np.sqrt(YEAR_MIN)).to_numpy(dtype=np.float64)


def atr_pct(high, low, close, bars: int = 60) -> np.ndarray:
    prev = np.concatenate(([close[0]], close[:-1]))
    tr = np.maximum(high - low, np.maximum(np.abs(high - prev), np.abs(low - prev)))
    s = pd.Series(tr).rolling(bars, min_periods=bars // 4).mean()
    return (s / pd.Series(close)).to_numpy(dtype=np.float64)


def ema(close: np.ndarray, span: int) -> np.ndarray:
    return pd.Series(close).ewm(span=span, adjust=False).mean().to_numpy(dtype=np.float64)


def apply_mask(signal: np.ndarray, allow_long: np.ndarray | None = None,
               allow_short: np.ndarray | None = None) -> np.ndarray:
    out = signal.copy()
    if allow_long is not None:
        out[(out > 0) & ~allow_long] = 0
    if allow_short is not None:
        out[(out < 0) & ~allow_short] = 0
    return out


def cooldown(data: Data, signal: np.ndarray, cfg: dict, start: int, end: int,
             losses: int, hours: float) -> np.ndarray:
    """Block entries for `hours` after the N-th consecutive losing exit."""
    mask = np.zeros(len(signal), dtype=bool)
    cur = signal
    for _ in range(6):
        res = data.backtest(cur, cfg, start, end)
        t = res.to_frame()
        if t.empty:
            break
        streak = 0
        triggers: list[int] = []
        for pnl, exit_ts in zip(t["pnl_pct"].to_numpy(), t["exit_ts"].to_numpy()):
            if pnl < 0:
                streak += 1
                if streak >= losses:
                    triggers.append(int(exit_ts))
            else:
                streak = 0
        new_mask = mask.copy()
        for ts_exit in triggers:
            new_mask |= (data.ts > ts_exit) & (data.ts <= ts_exit + int(hours * 3600 * 1000))
        if np.array_equal(new_mask, mask):
            break
        mask = new_mask
        cur = signal.copy()
        cur[mask] = 0
    return cur


def gap_guard(data: Data, signal: np.ndarray, hours: float) -> np.ndarray:
    ts1 = data.df["ts"].to_numpy(dtype=np.int64)
    gaps = np.flatnonzero(np.diff(ts1) > int(data.gap * 1000))
    out = signal.copy()
    for i in gaps:
        gap_end = int(ts1[i + 1])
        out[(data.ts > gap_end) & (data.ts <= gap_end + int(hours * 3600 * 1000))] = 0
    return out


def evaluate(data: Data, variants: dict, windows: dict) -> pd.DataFrame:
    rows = []
    for name, (sig, sl_arr, tp_arr) in variants.items():
        for wn, (s, e) in windows.items():
            m = data.metrics(data.backtest(sig, CURRENT, s, e, sl_arr, tp_arr), s, e)
            rows.append(dict(
                variant=name, window=wn, trades=m["num_trades"],
                win=round(m["win_rate"], 3), net=round(m["net_pnl_pct"], 3),
                pf=round(m["profit_factor"], 3),
                dd=round(m["max_drawdown_pct"], 3),
                streak=m["max_consecutive_losses"],
            ))
    return pd.DataFrame(rows)


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--data", default="../aggregated_1s/aggregated_1s.csv")
    p.add_argument("--out", default="output/research/risk_filters")
    args = p.parse_args()

    data = Data(args.data)
    end = data.ts_max
    windows = {
        "calm_sep20_oct31": (int(pd.Timestamp("2026-09-20", tz="UTC").timestamp() * 1000),
                             int(pd.Timestamp("2026-11-01", tz="UTC").timestamp() * 1000) - 1),
        "nov01_11": (int(pd.Timestamp("2026-11-01", tz="UTC").timestamp() * 1000),
                     int(pd.Timestamp("2026-11-12", tz="UTC").timestamp() * 1000) - 1),
        "nov12_18": (int(pd.Timestamp("2026-11-12", tz="UTC").timestamp() * 1000), end),
        "nov15_17": (int(pd.Timestamp("2026-11-15", tz="UTC").timestamp() * 1000),
                     int(pd.Timestamp("2026-11-18", tz="UTC").timestamp() * 1000) - 1),
        "full61d": (end - 61 * DAY, end),
    }

    base = data.signal(CURRENT)
    close = data.px
    vol24 = rolling_vol(close, 1440)
    vol1 = rolling_vol(close, 60)
    # one-hour return sigma (in return units), the correct scale for a stop
    sigma1h = vol1 * np.sqrt(60.0 / YEAR_MIN)
    variants: dict[str, tuple] = {"base_current": (base, None, None)}

    # --- volatility-scaled stop loss: SL = k * sigma_1h, floored/capped ---
    for k, cap in [(2.0, 0.02), (3.0, 0.02), (3.0, 0.03), (4.0, 0.03)]:
        sl = np.clip(k * np.nan_to_num(sigma1h, nan=0.0), 0.005, cap)
        variants[f"sigSL_k{k}_cap{cap}"] = (base, sl, None)

    # --- volatility kill-switch ---
    for thr in [0.40, 0.42, 0.45, 0.48, 0.50, 0.55]:
        ok = ~(vol24 > thr)
        variants[f"volcap_{int(thr*100)}"] = (apply_mask(base, ok, ok), None, None)

    # --- adaptive cap: 24h vol vs 7d vol ---
    vol7 = rolling_vol(close, 10080)
    for q in [1.15, 1.25, 1.35, 1.5]:
        ok = ~(vol24 > q * vol7)
        variants[f"volrel_{q}"] = (apply_mask(base, ok, ok), None, None)

    # --- volatility spike ---
    ratio = vol1 / np.where(vol24 > 0, vol24, np.nan)
    for thr in [1.5, 2.0, 2.5]:
        ok = ~(ratio > thr)
        variants[f"volspike_{thr}"] = (apply_mask(base, ok, ok), None, None)

    # --- trend alignment ---
    for hours in [6, 12, 24, 48, 72]:
        e = ema(close, hours * 60)
        variants[f"trend_{hours}h"] = (apply_mask(base, close > e, close < e), None, None)

    # --- post-gap guard ---
    for hours in [3, 6, 12]:
        variants[f"gapguard_{hours}h"] = (gap_guard(data, base, hours), None, None)

    # --- cooldown ---
    for losses, hours in [(3, 3), (3, 6), (3, 12), (4, 6)]:
        variants[f"cooldown_{losses}x{hours}h"] = (
            cooldown(data, base, CURRENT, windows["full61d"][0], end, losses, hours),
            None, None,
        )

    # --- hybrid: in high vol keep only trend-aligned entries ---
    e24b = ema(close, 24 * 60)
    e72b = ema(close, 72 * 60)
    for thr, e, tag in [(0.45, e24b, "45_t24"), (0.50, e24b, "50_t24"),
                        (0.50, e72b, "50_t72"), (0.55, e24b, "55_t24")]:
        hi = vol24 > thr
        lo = ~hi
        sig_h = apply_mask(base, close > e, close < e)
        sig_mix = np.where(hi, sig_h, base)
        variants[f"hybrid_vol{tag}"] = (sig_mix, None, None)

    # --- combinations of the most causal pieces ---
    sl3 = np.clip(3.0 * np.nan_to_num(sigma1h, nan=0.0), 0.005, 0.02)
    ok45 = ~(vol24 > 0.45)
    ok50 = ~(vol24 > 0.50)
    e24 = ema(close, 24 * 60)
    cd = cooldown(data, base, CURRENT, windows["full61d"][0], end, 3, 6)
    variants["sigSL3+volcap50"] = (apply_mask(base, ok50, ok50), sl3, None)
    variants["sigSL3+trend24h"] = (apply_mask(base, close > e24, close < e24), sl3, None)
    variants["volcap45+cooldown3x6"] = (apply_mask(cd, ok45, ok45), None, None)
    variants["volspike1.5+cooldown3x6"] = (
        apply_mask(cd, ~(ratio > 1.5), ~(ratio > 1.5)), None, None)

    out = evaluate(data, variants, windows)
    outdir = Path(args.out)
    outdir.mkdir(parents=True, exist_ok=True)
    out.to_csv(outdir / "filter_results.csv", index=False)

    pd.set_option("display.width", 320)
    pd.set_option("display.max_columns", 30)
    for wn in windows:
        print(f"\n=== {wn} ===")
        q = out[out.window == wn].sort_values("net", ascending=False)
        print(q[["variant", "trades", "win", "net", "pf", "dd", "streak"]].to_string(index=False))
    print(f"\nSaved to {outdir}")


if __name__ == "__main__":
    main()

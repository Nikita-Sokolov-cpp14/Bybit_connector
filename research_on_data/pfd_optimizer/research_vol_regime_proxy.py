#!/usr/bin/env python3
"""13-month 1-minute proxy for volatility-regime protection.

The 1s dataset is only 63 days long, so this script uses the 13-month
BTCUSDT_1m.csv to check whether the protective rules found on the short file
also behave sensibly across a longer, unseen period.

The strategy is a price-momentum proxy of PFD (pz only):
    tr   = p[i] / p[i-W] - 1
    sig  = std(1-bar returns over W) * sqrt(W)
    pz   = tr / sig
    long if pz >= sigma, short if pz <= -sigma, confirm on the previous bar.
Exits: TP/SL/hold, 16 bps per side, conservative intrabar.

This is NOT the exact PFD (no intz/flow, 1-minute resolution), so results are
indicative only. The point is to compare protective rules on the same proxy.

Usage:
    python research_vol_regime_proxy.py
"""
from __future__ import annotations

import argparse
from pathlib import Path

import numpy as np
import pandas as pd

YEAR_MIN = 365 * 24 * 60
FEE = 16.0 / 10000.0


def load_1m(path: str) -> pd.DataFrame:
    df = pd.read_csv(path, usecols=["ts", "open", "high", "low", "close", "volume"])
    df = df.sort_values("ts").drop_duplicates("ts").reset_index(drop=True)
    return df


def pz_signal(close: np.ndarray, window: int, sigma: float, confirm: int = 1) -> np.ndarray:
    n = len(close)
    p = pd.Series(close)
    tr = (p / p.shift(window) - 1.0).to_numpy()
    r = p.pct_change()
    sig = r.rolling(window, min_periods=window).std(ddof=1).to_numpy() * np.sqrt(window)
    with np.errstate(divide="ignore", invalid="ignore"):
        pz = np.where(sig > 0, tr / sig, 0.0)
    pz = np.nan_to_num(pz, nan=0.0, posinf=0.0, neginf=0.0)
    raw = np.zeros(n, dtype=np.int8)
    raw[pz >= sigma] = 1
    raw[pz <= -sigma] = -1
    if confirm > 0:
        confirmed = np.zeros_like(raw)
        confirmed[confirm:] = np.where(raw[confirm:] == raw[:-confirm], raw[confirm:], 0)
        raw = confirmed
    return raw


def rolling_vol(close: np.ndarray, bars: int) -> np.ndarray:
    r = np.zeros_like(close)
    r[1:] = np.log(close[1:] / close[:-1])
    s = pd.Series(r).rolling(bars, min_periods=bars // 4).std()
    return (s * np.sqrt(YEAR_MIN)).to_numpy(dtype=np.float64)


def sigma_1h(close: np.ndarray, bars: int = 60) -> np.ndarray:
    r = np.zeros_like(close)
    r[1:] = np.log(close[1:] / close[:-1])
    s = pd.Series(r).rolling(bars, min_periods=bars // 4).std()
    return (s * np.sqrt(bars)).to_numpy(dtype=np.float64)


def backtest(ts, high, low, close, sig, tp, sl_arr, hold_bars,
             vol=None, vol_cap=None, vol_mask=None, cooldown_losses=None,
             cooldown_bars=None, entry_from=None, entry_to=None):
    """Event-driven proxy backtest with optional vol cap / cooldown."""
    n = len(ts)
    last_exit = -1
    streak = 0
    cooldown_until = -1
    trades = []
    for i in range(n):
        d = int(sig[i])
        if d == 0:
            continue
        if entry_from is not None and ts[i] < entry_from:
            continue
        if entry_to is not None and ts[i] > entry_to:
            continue
        if i <= last_exit:
            continue
        if i < cooldown_until:
            continue
        if vol_cap is not None and np.isfinite(vol[i]) and vol[i] > vol_cap:
            continue
        if vol_mask is not None and not vol_mask[i]:
            continue
        e = float(close[i])
        if not np.isfinite(e) or e <= 0:
            continue
        j1 = min(i + 1 + hold_bars, n)
        if j1 <= i + 1:
            continue
        h = high[i + 1:j1]
        l = low[i + 1:j1]
        sl = float(sl_arr[i])
        if d == 1:
            tp_hit = h >= e * (1 + tp)
            sl_hit = l <= e * (1 - sl)
        else:
            tp_hit = l <= e * (1 - tp)
            sl_hit = h >= e * (1 + sl)
        if tp_hit.any() or sl_hit.any():
            i_tp = int(np.argmax(tp_hit)) if tp_hit.any() else 10**9
            i_sl = int(np.argmax(sl_hit)) if sl_hit.any() else 10**9
            if i_sl <= i_tp:  # conservative: same-bar SL first
                exit_i = i + 1 + i_sl
                px = e * (1 - sl) if d == 1 else e * (1 + sl)
                reason = "sl"
            else:
                exit_i = i + 1 + i_tp
                px = e * (1 + tp) if d == 1 else e * (1 - tp)
                reason = "tp"
        else:
            exit_i = j1 - 1
            px = float(close[exit_i])
            reason = "timeout"
        pnl = d * (px / e - 1.0) - 2 * FEE
        trades.append((ts[i], ts[exit_i], d, e, px, pnl * 100, reason))
        last_exit = exit_i
        if pnl < 0:
            streak += 1
            if cooldown_losses and streak >= cooldown_losses:
                cooldown_until = exit_i + int(cooldown_bars)
                streak = 0
        else:
            streak = 0
    return trades


def summarize(trades, ts_from, ts_to, sl_mean=None):
    if not trades:
        return dict(trades=0, win=0.0, net=0.0, pf=0.0, dd=0.0, streak=0, avg=0.0)
    t = pd.DataFrame(trades, columns=["entry", "exit", "side", "epx", "xpx", "pnl", "reason"])
    pnl = t["pnl"].to_numpy()
    eq = np.concatenate(([0.0], np.cumsum(pnl)))
    peak = np.maximum.accumulate(eq)
    dd = float(np.max(peak - eq))
    wins = pnl[pnl > 0].sum()
    losses = -pnl[pnl < 0].sum()
    pf = float(wins / losses) if losses > 0 else 999.0
    streak = cur = 0
    for x in pnl:
        cur = cur + 1 if x < 0 else 0
        streak = max(streak, cur)
    return dict(trades=len(pnl), win=float((pnl > 0).mean()), net=float(pnl.sum()),
                pf=pf, dd=dd, streak=streak, avg=float(pnl.mean()))


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--data", default="../multisymbol/BTCUSDT_1m.csv")
    p.add_argument("--window", type=int, default=120)
    p.add_argument("--sigma", type=float, default=3.0)
    p.add_argument("--hold-bars", type=int, default=1440)
    p.add_argument("--out", default="output/research/vol_regime_proxy")
    args = p.parse_args()

    df = load_1m(args.data)
    ts = df["ts"].to_numpy(np.int64)
    high = df["high"].to_numpy(np.float64)
    low = df["low"].to_numpy(np.float64)
    close = df["close"].to_numpy(np.float64)
    print("data", pd.to_datetime(ts[0], unit="ms"), "->", pd.to_datetime(ts[-1], unit="ms"), len(df), "bars")

    sig = pz_signal(close, args.window, args.sigma, confirm=1)
    vol24 = rolling_vol(close, 1440)
    s1h = sigma_1h(close, 60)
    sl_dyn = np.clip(4.0 * np.nan_to_num(s1h, nan=0.0), 0.005, 0.03)
    sl_fix = np.full(len(close), 0.005)

    ts_from, ts_to = int(ts[0]), int(ts[-1])
    ratio = np.where(vol24 > 0, rolling_vol(close, 60) / vol24, np.nan)
    runs = {
        "base_SL0.5": dict(sl_arr=sl_fix),
        "volspike1.5": dict(sl_arr=sl_fix, vol_mask=~(ratio > 1.5)),
        "volspike1.3": dict(sl_arr=sl_fix, vol_mask=~(ratio > 1.3)),
        "dynSL_4x1h": dict(sl_arr=sl_dyn),
        "volcap45": dict(sl_arr=sl_fix, vol_cap=0.45),
        "volcap50": dict(sl_arr=sl_fix, vol_cap=0.50),
        "volcap55": dict(sl_arr=sl_fix, vol_cap=0.55),
        "cooldown_3x6h": dict(sl_arr=sl_fix, cooldown_losses=3, cooldown_bars=360),
        "volcap50+dynSL": dict(sl_arr=sl_dyn, vol_cap=0.50),
    }
    rows = []
    for name, kw in runs.items():
        tr = backtest(ts, high, low, close, sig, 0.02, kw.pop("sl_arr"),
                      args.hold_bars, vol=vol24, **kw)
        for label, a, b in [
            ("all", ts_from, ts_to),
            ("2025-10..2026-04", ts_from, int(pd.Timestamp("2026-04-15", tz="UTC").timestamp() * 1000)),
            ("2026-04..2026-11", int(pd.Timestamp("2026-04-15", tz="UTC").timestamp() * 1000), ts_to),
        ]:
            tt = [x for x in tr if a <= x[0] < b]
            m = summarize(tt, a, b)
            rows.append(dict(variant=name, period=label, **m))

    out = pd.DataFrame(rows)
    outdir = Path(args.out)
    outdir.mkdir(parents=True, exist_ok=True)
    out.to_csv(outdir / "proxy_results.csv", index=False)

    # Vol regime occupancy on the whole 13-month file.
    v = vol24[np.isfinite(vol24)]
    print("\n24h vol distribution (annualized):")
    for q in [10, 25, 50, 75, 90, 95]:
        print(f"  p{q}: {np.percentile(v, q):.1%}")
    for thr in [0.40, 0.45, 0.50, 0.55]:
        print(f"  share of bars above {thr:.0%}: {np.mean(v > thr) * 100:.1f}%")

    pd.set_option("display.width", 320)
    print("\nproxy results:")
    print(out.round(3).to_string(index=False))
    print(f"\nSaved to {outdir}")


if __name__ == "__main__":
    main()

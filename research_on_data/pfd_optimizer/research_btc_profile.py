#!/usr/bin/env python3
"""Profile the fixed BTC pure-pz candidate: what does it actually deliver?

Full-history backtest (one position at a time), then trade distribution,
risk, concentration, monthly/yearly breakdown, buy&hold comparison,
fee sensitivity and a bootstrap CI for the mean trade.
"""
from __future__ import annotations

import argparse
from pathlib import Path

import numpy as np
import pandas as pd

from pfd_optimizer.data_loader import df_to_arrays, load_aggregated_1s
from pfd_optimizer.pfd_indicator import (
    aggregate_intervals, compute_pfd_components, compute_signals_from_components,
)
from pfd_optimizer.backtest import run_backtest

DAY_MS = 86_400_000
W, SIGMA, CONFIRM = 120, 3.0, 0
TP, SL, HOLD, FEE = 0.05, 0.01, 86400, 16.0


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", default="../data_loader/BTCUSDT/aggregate_1s.csv")
    ap.add_argument("--out", default="output/research/btc_profile")
    args = ap.parse_args()

    df1 = load_aggregated_1s(args.data)
    arrays = df_to_arrays(df1)
    dint = aggregate_intervals(df1, 60)
    comp = compute_pfd_components(dint, W, "vwap", max_gap_sec=3600.0)
    sig = compute_signals_from_components(
        dint, comp, SIGMA, signal_mode="momentum", confirm_intervals=CONFIRM,
        trend_ema_span=0, direction="both", pz_weight=1.0, intz_weight=0.0,
    )
    ts_int = dint["close_last_ts"].to_numpy(np.int64)
    px_int = dint["close_last"].to_numpy(np.float64)
    res = run_backtest(ts_int, sig, px_int, arrays, TP, SL, HOLD,
                       fee_bps=FEE, conservative_intrabar=True, max_gap_sec=3600.0)
    tr = res.to_frame()
    pnl = tr["pnl_pct"].to_numpy(float)
    n = len(pnl)
    gross = pnl + 2 * FEE / 100.0  # add back round-trip fee

    total_sec = (int(df1["ts"].max()) - int(df1["ts"].min())) / 1000.0
    years = total_sec / (365.25 * 86400)
    in_market = float(tr["hold_sec"].sum()) / total_sec
    entry_dt = pd.to_datetime(tr["entry_ts"], unit="ms")

    wins = pnl[pnl > 0]
    losses = pnl[pnl < 0]
    gp, gl = float(wins.sum()), -float(losses.sum())
    pf = gp / gl if gl > 1e-12 else float("inf")
    eq = np.concatenate(([0.0], np.cumsum(pnl)))
    peak = np.maximum.accumulate(eq)
    dd = peak - eq
    dd_max = float(dd.max())
    i_dd = int(np.argmax(dd))
    i_peak = int(np.argmax(eq[: i_dd + 1])) if i_dd > 0 else 0

    # streaks
    def streak(mask):
        best = cur = 0
        for x in mask:
            cur = cur + 1 if x else 0
            best = max(best, cur)
        return best
    max_loss_streak = streak(pnl < 0)
    max_win_streak = streak(pnl > 0)

    # concentration
    order = np.argsort(pnl)[::-1]
    top5 = float(pnl[order[:5]].sum())
    top1_share = float(pnl[order[0]] / pnl.sum()) if pnl.sum() != 0 else 0.0

    # t-stat and bootstrap CI
    tstat = float(pnl.mean() / (pnl.std(ddof=1) / np.sqrt(n))) if n > 1 and pnl.std(ddof=1) > 0 else 0.0
    rng = np.random.default_rng(0)
    boot = np.array([rng.choice(pnl, size=n, replace=True).mean() for _ in range(5000)])
    ci = np.percentile(boot, [2.5, 97.5])
    sharpe_trade_ann = (pnl.mean() / pnl.std(ddof=1) * np.sqrt(n / years)) if pnl.std(ddof=1) > 0 else 0.0

    # monthly / yearly
    mon = pd.Series(pnl, index=entry_dt).resample("ME").sum()
    yr = pd.Series(pnl, index=entry_dt).resample("YE").agg(["sum", "count"])

    # buy & hold
    p0, p1 = float(px_int[0]), float(px_int[-1])
    bh = (p1 / p0 - 1.0) * 100.0

    # fee sensitivity (same trades; only the fee changes)
    fee_rows = []
    for f in [0.0, 2.0, 4.0, 8.0, 16.0]:
        net = gross - 2 * f / 100.0
        fee_rows.append({"fee_bps_side": f, "total_net_pct": float(net.sum()),
                         "mean_trade_pct": float(net.mean()),
                         "win_rate": float((net > 0).mean())})

    out = Path(args.out); out.mkdir(parents=True, exist_ok=True)
    tr.to_csv(out / "trades.csv", index=False)
    pd.DataFrame(fee_rows).to_csv(out / "fee_sensitivity.csv", index=False)

    print(f"=== BTC fixed pure-pz profile (W{W}/s{SIGMA}/c{CONFIRM}/TP{TP}/SL{SL}/{HOLD//3600}h) ===")
    print(f"period: {entry_dt.min().date()} .. {entry_dt.max().date()}  years={years:.2f}")
    print(f"trades={n}  trades/month={n/(years*12):.2f}  trades/year={n/years:.1f}")
    print(f"time in market={in_market*100:.1f}%  avg hold={tr['hold_sec'].mean()/3600:.1f}h  "
          f"median hold={tr['hold_sec'].median()/3600:.1f}h")
    print(f"exit mix: {tr['exit_reason'].value_counts().to_dict()}")
    print(f"\nnet total={pnl.sum():+.2f}%  mean/trade={pnl.mean():+.3f}%  median={np.median(pnl):+.3f}%  "
          f"std={pnl.std(ddof=1):.2f}%")
    print(f"win rate={ (pnl>0).mean()*100:.1f}%  avg win={wins.mean() if len(wins) else 0:+.2f}%  "
          f"avg loss={losses.mean() if len(losses) else 0:+.2f}%  PF={pf:.2f}")
    print(f"best={pnl.max():+.2f}%  worst={pnl.min():+.2f}%  "
          f"top5 trades sum={top5:+.2f}% ({top5/pnl.sum()*100:.0f}% of total)  "
          f"largest trade={top1_share*100:.0f}% of total")
    print(f"\nmax DD={dd_max:.2f}%  max losing streak={max_loss_streak}  max winning streak={max_win_streak}")
    print(f"per-trade Sharpe (annualized)={sharpe_trade_ann:.2f}  t-stat={tstat:.2f}  "
          f"bootstrap 95% CI mean/trade=[{ci[0]:+.3f}%, {ci[1]:+.3f}%]")
    print(f"\nbuy & hold BTC over the same period={bh:+.1f}%  (strategy net={pnl.sum():+.2f}%)")
    print("\nper-year:")
    print(yr.round(2).to_string())
    print("\nmonthly net (%):")
    print(mon.round(2).to_string())
    print(f"\nmonths positive={int((mon>0).sum())}  negative={int((mon<0).sum())}  zero={int((mon==0).sum())}")
    print("\nfee sensitivity:")
    print(pd.DataFrame(fee_rows).round(3).to_string(index=False))
    print(f"\n-> {out}")


if __name__ == "__main__":
    main()

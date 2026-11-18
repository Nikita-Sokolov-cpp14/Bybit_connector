#!/usr/bin/env python3
"""Live monitoring + kill-switch for the fixed PFD pure-pz candidate.

Reads the C++ live logs (written by trade_manager / price_flow_divergence):
  log_files/trades.csv               closed trades (one row per trade)
  log_files/orders.csv               order events (latency, rejects)
  log_files/price_flow_divergence.csv indicator/signal log (feed health)

Computes rolling health metrics and applies a threshold state machine:
  OK    -> trade normally
  WARN  -> throttle size (advisory; writes WARN flag)
  HALT  -> stop new entries (writes HALT lock; requires manual --reset)

Important for a low-frequency strategy (~2.5 trades/month): statistical rules
need 10-20 trades (~4-8 months) and are therefore SLOW. The fast protections
are drawdown, consecutive losses, and data/execution integrity.

Thresholds are deliberately fixed from the research distribution of the
fixed pure-pz candidate; do not re-tune them on live data (that is overfitting).

Examples:
  # one-shot status (cron-friendly)
  python3 monitor_live.py --trades log_files/trades.csv \
      --orders log_files/orders.csv --pfd log_files/price_flow_divergence.csv \
      --out log_files/monitor --once

  # background loop every 5 min
  python3 monitor_live.py ... --loop --interval 300

  # clear a HALT lock after manual review
  python3 monitor_live.py ... --reset

  # self-test with synthetic trades (no files needed)
  python3 monitor_live.py --demo
"""
from __future__ import annotations

import argparse
import json
import time
from pathlib import Path

import numpy as np
import pandas as pd

TRADE_NUMERIC = [
    "open_time_ms", "close_time_ms", "hold_ms", "open_price", "close_price",
    "qty", "notional_usdt", "gross_pnl", "fees", "net_pnl", "net_pnl_pct",
    "total_net_pnl",
]

DEFAULT_THRESHOLDS = {
    # drawdown on the closed-trade equity curve, sum of net_pnl_pct
    "max_dd_warn_pct": 2.5,
    "max_dd_halt_pct": 4.0,
    # trailing consecutive losing trades
    "consec_loss_warn": 3,
    "consec_loss_halt": 5,
    # rolling trade window (statistical, slow)
    "roll_window": 20,
    "roll_min_trades": 10,
    "roll_expectancy_warn_pct": 0.0,
    "roll_expectancy_halt_pct": -0.20,
    "roll_winrate_warn": 0.30,
    "roll_winrate_halt": 0.20,
    # single-trade anomaly: beyond SL 1% + fees
    "single_loss_warn_pct": -1.5,
    # position held far beyond max_hold (24h) -> execution issue
    "hold_overshoot_sec": 3600,
    # feed health
    "stale_data_sec": 300,
    "signal_spike_mult": 5.0,
    # order quality
    "order_window": 20,
    "order_reject_warn_rate": 0.05,
    "order_reject_halt_rate": 0.15,
}


def _detect_sep(path: Path) -> str:
    with path.open("r", encoding="utf-8", errors="replace") as fh:
        first = fh.readline()
    if "\t" in first:
        return "\t"
    if ";" in first and "," not in first:
        return ";"
    return ","


def load_table(path: str | None) -> pd.DataFrame:
    if not path:
        return pd.DataFrame()
    p = Path(path)
    if not p.exists():
        return pd.DataFrame()
    sep = _detect_sep(p)
    df = pd.read_csv(p, sep=sep)
    df.columns = [str(c).strip() for c in df.columns]
    if df.shape[1] and df.columns[-1] == "":
        df = df.drop(columns=[df.columns[-1]])
    return df


def load_trades(path: str | None) -> pd.DataFrame:
    df = load_table(path)
    if df.empty:
        return df
    for c in TRADE_NUMERIC:
        if c in df.columns:
            df[c] = pd.to_numeric(df[c], errors="coerce")
    if "close_reason" in df.columns:
        df["close_reason"] = df["close_reason"].astype(str).str.strip()
    drop = [c for c in ["net_pnl_pct"] if c in df.columns]
    if drop:
        df = df.dropna(subset=drop)
    sort_key = "close_time_ms" if "close_time_ms" in df.columns else (
        "trade_number" if "trade_number" in df.columns else None)
    if sort_key:
        df = df.sort_values(sort_key).reset_index(drop=True)
    return df


def trade_metrics(trades: pd.DataFrame, th: dict) -> dict:
    if trades.empty or "net_pnl_pct" not in trades.columns:
        return {
            "num_trades": 0, "cum_net_pct": 0.0, "max_dd_pct": 0.0,
            "current_dd_pct": 0.0, "consec_losses": 0, "max_consec_losses": 0,
            "roll_n": 0, "roll_expectancy_pct": 0.0, "roll_winrate": 0.0,
            "win_rate": 0.0, "profit_factor": 0.0, "avg_hold_sec": 0.0,
            "last_trade_net_pct": 0.0, "max_hold_sec": 0.0,
            "exit_mix": {}, "last_close_ts": 0,
        }
    pnl = trades["net_pnl_pct"].to_numpy(dtype=float)
    n = len(pnl)
    eq = np.concatenate(([0.0], np.cumsum(pnl)))
    peak = np.maximum.accumulate(eq)
    dd = peak - eq
    max_dd = float(dd.max()) if len(dd) else 0.0
    cur_dd = float(dd[-1]) if len(dd) else 0.0

    streak = 0
    for x in pnl[::-1]:
        if x < 0:
            streak += 1
        else:
            break
    max_streak = 0
    cur = 0
    for x in pnl:
        if x < 0:
            cur += 1
            max_streak = max(max_streak, cur)
        else:
            cur = 0

    w = int(min(th.get("roll_window", 20), n))
    roll = pnl[-w:] if w else np.array([])
    wins = pnl[pnl > 0]
    losses = pnl[pnl < 0]
    gp = float(wins.sum())
    gl = -float(losses.sum())
    pf = gp / gl if gl > 1e-12 else (999.0 if gp > 0 else 0.0)

    exit_mix = {}
    if "close_reason" in trades.columns:
        exit_mix = {str(k): int(v) for k, v in trades["close_reason"].value_counts().items()}

    hold = trades["hold_ms"].to_numpy(dtype=float) / 1000.0 if "hold_ms" in trades.columns else np.array([0.0])
    last_close = float(trades["close_time_ms"].iloc[-1]) if "close_time_ms" in trades.columns else 0.0
    return {
        "num_trades": int(n),
        "cum_net_pct": float(pnl.sum()),
        "max_dd_pct": max_dd,
        "current_dd_pct": cur_dd,
        "consec_losses": int(streak),
        "max_consec_losses": int(max_streak),
        "roll_n": int(w),
        "roll_expectancy_pct": float(roll.mean()) if w else 0.0,
        "roll_winrate": float((roll > 0).mean()) if w else 0.0,
        "win_rate": float((pnl > 0).mean()) if n else 0.0,
        "profit_factor": float(pf),
        "avg_hold_sec": float(np.mean(hold)) if len(hold) else 0.0,
        "last_trade_net_pct": float(pnl[-1]) if n else 0.0,
        "max_hold_sec": float(np.max(hold)) if len(hold) else 0.0,
        "exit_mix": exit_mix,
        "last_close_ts": last_close,
    }


def order_metrics(orders: pd.DataFrame, th: dict) -> dict:
    if orders.empty:
        return {"orders": 0, "reject_rate": 0.0, "send_failed": 0, "latency_p50_us": 0.0, "latency_p95_us": 0.0}
    w = int(th.get("order_window", 20))
    tail = orders.tail(w)
    status = tail["status"].astype(str).str.strip() if "status" in tail.columns else pd.Series([], dtype=str)
    event = tail["event"].astype(str).str.strip() if "event" in tail.columns else pd.Series([], dtype=str)
    rejects = status.isin(["Rejected", "Expired", "Deactivated"]).sum() + event.eq("SEND_FAILED").sum()
    lat = pd.to_numeric(tail["latency_us"], errors="coerce").dropna() if "latency_us" in tail.columns else pd.Series([], dtype=float)
    return {
        "orders": int(len(tail)),
        "reject_rate": float(rejects / max(len(tail), 1)),
        "send_failed": int(event.eq("SEND_FAILED").sum()),
        "latency_p50_us": float(lat.quantile(0.5)) if len(lat) else 0.0,
        "latency_p95_us": float(lat.quantile(0.95)) if len(lat) else 0.0,
    }


def feed_metrics(pfd: pd.DataFrame, th: dict, now_ms: int) -> dict:
    if pfd.empty or "ts" not in pfd.columns:
        return {"feed_present": False, "data_age_sec": None, "signals_24h": 0,
                "signals_median_daily": 0.0, "indicator_stuck": False}
    ts = pd.to_numeric(pfd["ts"], errors="coerce").dropna().to_numpy(dtype=np.int64)
    if len(ts) == 0:
        return {"feed_present": False, "data_age_sec": None, "signals_24h": 0,
                "signals_median_daily": 0.0, "indicator_stuck": False}
    age_sec = max(0.0, (now_ms - int(ts[-1])) / 1000.0)
    signals_24h = 0
    median_daily = 0.0
    stuck = False
    if "signal" in pfd.columns:
        sig = pd.to_numeric(pfd["signal"], errors="coerce").fillna(0).to_numpy(dtype=float)
        recent = ts >= (now_ms - 24 * 3600 * 1000)
        signals_24h = int(np.sum(sig[recent] != 0))
        # median daily signal count over available history
        if len(ts) > 10:
            day = (ts // 86400000)
            counts = pd.Series(sig != 0).groupby(day).sum()
            median_daily = float(counts.median())
        # indicator stuck: last 50 rows have comb/sig_px all zero
        tail = pfd.tail(50)
        if "comb" in tail.columns and "sig_px" in tail.columns:
            comb = pd.to_numeric(tail["comb"], errors="coerce").fillna(0).to_numpy(dtype=float)
            spx = pd.to_numeric(tail["sig_px"], errors="coerce").fillna(0).to_numpy(dtype=float)
            stuck = bool(np.all(comb == 0.0) and np.all(spx == 0.0))
    return {"feed_present": True, "data_age_sec": age_sec, "signals_24h": signals_24h,
            "signals_median_daily": median_daily, "indicator_stuck": stuck}


def evaluate(tm: dict, om: dict, fm: dict, th: dict) -> tuple[str, list[str]]:
    reasons: list[str] = []
    state = "OK"

    def halt(msg):
        nonlocal state
        state = "HALT"
        reasons.append("HALT: " + msg)

    def warn(msg):
        nonlocal state
        if state != "HALT":
            state = "WARN"
        reasons.append("WARN: " + msg)

    # Drawdown: use CURRENT drawdown from the peak, not the all-time max.
    cur_dd = tm["current_dd_pct"]
    if cur_dd >= th["max_dd_halt_pct"]:
        halt(f"current drawdown {cur_dd:.2f}% >= {th['max_dd_halt_pct']}% (max {tm['max_dd_pct']:.2f}%)")
    elif cur_dd >= th["max_dd_warn_pct"]:
        warn(f"current drawdown {cur_dd:.2f}% >= {th['max_dd_warn_pct']}% (max {tm['max_dd_pct']:.2f}%)")

    # Consecutive losses
    if tm["consec_losses"] >= th["consec_loss_halt"]:
        halt(f"{tm['consec_losses']} consecutive losses >= {th['consec_loss_halt']}")
    elif tm["consec_losses"] >= th["consec_loss_warn"]:
        warn(f"{tm['consec_losses']} consecutive losses >= {th['consec_loss_warn']}")

    # Rolling expectancy / win rate (slow: needs min trades)
    if tm["roll_n"] >= th["roll_min_trades"]:
        if tm["roll_expectancy_pct"] <= th["roll_expectancy_halt_pct"]:
            halt(f"rolling expectancy {tm['roll_expectancy_pct']:.3f}% <= {th['roll_expectancy_halt_pct']}%")
        elif tm["roll_expectancy_pct"] < th["roll_expectancy_warn_pct"]:
            warn(f"rolling expectancy {tm['roll_expectancy_pct']:.3f}% < 0")
        if tm["roll_winrate"] <= th["roll_winrate_halt"]:
            halt(f"rolling win rate {tm['roll_winrate']:.1%} <= {th['roll_winrate_halt']:.0%}")
        elif tm["roll_winrate"] < th["roll_winrate_warn"]:
            warn(f"rolling win rate {tm['roll_winrate']:.1%} < {th['roll_winrate_warn']:.0%}")

    # Single-trade anomaly
    if tm["num_trades"] and tm["last_trade_net_pct"] <= th["single_loss_warn_pct"]:
        warn(f"last trade {tm['last_trade_net_pct']:.2f}% beyond expected stop")

    # Hold overshoot
    if tm["max_hold_sec"] > 86400 + th["hold_overshoot_sec"]:
        warn(f"max hold {tm['max_hold_sec']:.0f}s > 24h + {th['hold_overshoot_sec']}s")

    # Feed health
    if fm["feed_present"]:
        if fm["data_age_sec"] is not None and fm["data_age_sec"] > th["stale_data_sec"]:
            halt(f"stale indicator feed {fm['data_age_sec']:.0f}s > {th['stale_data_sec']}s")
        if fm["indicator_stuck"]:
            warn("indicator stuck (comb/sig_px all zero)")
        if fm["signals_median_daily"] > 0 and fm["signals_24h"] > th["signal_spike_mult"] * fm["signals_median_daily"]:
            warn(f"signal spike {fm['signals_24h']}/24h vs median {fm['signals_median_daily']:.1f}/day")
    elif tm["num_trades"] > 0:
        warn("indicator feed missing")

    # Order quality
    if om["orders"] > 0:
        if om["reject_rate"] >= th["order_reject_halt_rate"]:
            halt(f"order reject rate {om['reject_rate']:.0%} >= {th['order_reject_halt_rate']:.0%}")
        elif om["reject_rate"] >= th["order_reject_warn_rate"]:
            warn(f"order reject rate {om['reject_rate']:.0%} >= {th['order_reject_warn_rate']:.0%}")

    if not reasons:
        reasons.append("all checks OK")
    return state, reasons


def run_once(args, th) -> dict:
    outdir = Path(args.out)
    outdir.mkdir(parents=True, exist_ok=True)
    halt_lock = outdir / "HALT"
    warn_flag = outdir / "WARN"

    trades = load_trades(args.trades)
    orders = load_table(args.orders)
    pfd = load_table(args.pfd)
    now_ms = int(time.time() * 1000)

    tm = trade_metrics(trades, th)
    om = order_metrics(orders, th)
    fm = feed_metrics(pfd, th, now_ms)

    if halt_lock.exists() and not args.reset:
        state, reasons = "HALT", ["HALT: manual lock present (use --reset after review)"]
    else:
        if args.reset and halt_lock.exists():
            halt_lock.unlink()
        state, reasons = evaluate(tm, om, fm, th)
        if state == "HALT":
            halt_lock.write_text(json.dumps({"ts": now_ms, "reasons": reasons}, indent=2))
        if state == "WARN":
            warn_flag.write_text(json.dumps({"ts": now_ms, "reasons": reasons}, indent=2))
        elif warn_flag.exists():
            warn_flag.unlink()

    status = {
        "ts": now_ms,
        "state": state,
        "reasons": reasons,
        "trades": tm,
        "orders": om,
        "feed": fm,
        "thresholds": th,
    }
    (outdir / "monitor_status.json").write_text(json.dumps(status, indent=2))

    # append on state change
    loc = outdir / "last_state.txt"
    prev = loc.read_text().strip() if loc.exists() else ""
    if state != prev:
        loc.write_text(state)
        with (outdir / "alerts.log").open("a") as fh:
            fh.write(f"{now_ms}\t{state}\t{'; '.join(reasons)}\n")
    return status


def _benign_trades() -> pd.DataFrame:
    """A realistic fixed-candidate path without a long losing streak (demo)."""
    outcomes = [0.8, -0.4, 4.68, -1.32, 0.8, 0.8, -0.4, 4.68, -1.32, 0.8,
                -0.4, 0.8, 4.68, -1.32, 0.8, 0.8, -0.4, -1.32, 4.68, 0.8,
                -0.4, 0.8, -1.32, 0.8, 4.68, -0.4, 0.8, -1.32, 0.8, 0.8]
    reasons = ["tp" if x > 1.0 else "sl" if x < -1.0 else "timeout" for x in outcomes]
    n = len(outcomes)
    return pd.DataFrame({
        "trade_number": np.arange(1, n + 1),
        "close_reason": reasons,
        "net_pnl_pct": outcomes,
        "hold_ms": [3600000 + (i % 12) * 3600000 for i in range(n)],
        "close_time_ms": (np.arange(1, n + 1) * 86400000),
    })


def demo() -> None:
    """Synthetic self-test: a benign series, then a losing streak."""
    trades = _benign_trades()
    n = len(trades)
    th = dict(DEFAULT_THRESHOLDS)
    good_feed = {"feed_present": True, "data_age_sec": 5.0, "signals_24h": 1,
                 "signals_median_daily": 1.0, "indicator_stuck": False}
    print("=== demo: normal series (realistic fixed-candidate outcomes) ===")
    tm = trade_metrics(trades, th)
    state, reasons = evaluate(tm, order_metrics(pd.DataFrame(), th), good_feed, th)
    print(f"state={state} cum={tm['cum_net_pct']:.2f}% currentDD={tm['current_dd_pct']:.2f}% "
          f"maxDD={tm['max_dd_pct']:.2f}% streak={tm['consec_losses']} "
          f"roll_exp={tm['roll_expectancy_pct']:.3f}% roll_win={tm['roll_winrate']:.1%}")
    print("reasons:", reasons)

    # append 5 consecutive stop-losses
    bad = pd.DataFrame({
        "trade_number": np.arange(n + 1, n + 6),
        "close_reason": ["sl"] * 5,
        "net_pnl_pct": [-1.32] * 5,
        "hold_ms": [3600_000] * 5,
        "close_time_ms": (np.arange(n + 1, n + 6) * 86400000),
    })
    trades2 = pd.concat([trades, bad], ignore_index=True)
    print("\n=== demo: after 5 consecutive stop-losses ===")
    tm2 = trade_metrics(trades2, th)
    state2, reasons2 = evaluate(tm2, order_metrics(pd.DataFrame(), th), good_feed, th)
    print(f"state={state2} cum={tm2['cum_net_pct']:.2f}% currentDD={tm2['current_dd_pct']:.2f}% "
          f"maxDD={tm2['max_dd_pct']:.2f}% streak={tm2['consec_losses']} "
          f"roll_exp={tm2['roll_expectancy_pct']:.3f}% roll_win={tm2['roll_winrate']:.1%}")
    print("reasons:", reasons2)


def main() -> None:
    p = argparse.ArgumentParser(description="Live monitor / kill-switch for the fixed PFD candidate")
    p.add_argument("--trades", default="log_files/trades.csv")
    p.add_argument("--orders", default="log_files/orders.csv")
    p.add_argument("--pfd", default="log_files/price_flow_divergence.csv")
    p.add_argument("--out", default="log_files/monitor")
    p.add_argument("--once", action="store_true", help="single evaluation (default)")
    p.add_argument("--loop", action="store_true", help="run continuously")
    p.add_argument("--interval", type=int, default=300, help="loop interval, seconds")
    p.add_argument("--reset", action="store_true", help="clear a HALT lock after review")
    p.add_argument("--config", default=None, help="JSON file with threshold overrides")
    p.add_argument("--demo", action="store_true", help="run synthetic self-test and exit")
    args = p.parse_args()

    if args.demo:
        demo()
        return

    th = dict(DEFAULT_THRESHOLDS)
    if args.config:
        th.update(json.loads(Path(args.config).read_text()))

    if not args.loop:
        status = run_once(args, th)
        print(json.dumps({"state": status["state"], "reasons": status["reasons"],
                          "trades": status["trades"], "feed": status["feed"],
                          "orders": status["orders"]}, indent=2, default=str))
        return

    while True:
        status = run_once(args, th)
        print(f"[{time.strftime('%H:%M:%S')}] state={status['state']} "
              f"trades={status['trades']['num_trades']} "
              f"dd={status['trades']['max_dd_pct']:.2f}% "
              f"streak={status['trades']['consec_losses']} | "
              f"{'; '.join(status['reasons'])}", flush=True)
        time.sleep(max(10, args.interval))


if __name__ == "__main__":
    main()

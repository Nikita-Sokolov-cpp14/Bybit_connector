#!/usr/bin/env python3
"""Build self-contained reference files for the ema_20_100_c3 regime.

Reads the canonical inputs from the parent folder:
  ../daily_ohlc.csv
  ../daily_regimes_ema_20_100_c3.csv
  ../regime_periods_ema_20_100_c3.csv

Writes into this folder:
  daily_ohlc_input.csv   - input bars (date, open, high, low, close)
  reference_daily.csv    - features, conditions, state machine output
  regime_periods.csv     - snapshot of the period table
  test_window_2025.csv   - 2025-08-01 .. 2025-11-30 subset for quick checks

The script also asserts that the recomputed labels and periods match the
canonical files exactly.

Usage:
    PYTHONPATH=. python3 research/out/regime_lsfb/ema_20_100_c3/build_reference.py
"""
from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pandas as pd

HERE = Path(__file__).resolve().parent
PARENT = HERE.parent
sys.path.insert(0, str(PARENT))

import regime_lib as rl  # noqa: E402

VARIANT = "ema_20_100_c3"


def conditions(d: pd.DataFrame) -> pd.DataFrame:
    """The exact conditions used by classify_ema for this variant."""
    x = d.copy()
    c = x["close"]
    x["long_cond"] = ((c > x["ema100"]) & (x["ema20"] > x["ema100"]) &
                      (x["ema100_slope"] > 0) & (x["ret20"] > 0.04)).fillna(False)
    x["short_cond"] = ((c < x["ema100"]) & (x["ema20"] < x["ema100"]) &
                       (x["ema100_slope"] < 0) & (x["ret20"] < -0.04)).fillna(False)
    x["rebound_cond"] = ((x["reb20_atr"] > 2.0) | (c > x["ema20"])).fillna(False)
    return x


def main() -> None:
    d0 = rl.add_features(rl.load_daily(str(PARENT / "daily_ohlc.csv")))
    d = rl.add_regimes(d0, VARIANT)
    d = conditions(d)

    # --- checks against the canonical files ---
    ref = pd.read_csv(PARENT / f"daily_regimes_{VARIANT}.csv", parse_dates=["date"])
    assert (d["regime_close"].to_numpy() == ref["regime_close"].to_numpy()).all()
    assert (d["regime"].to_numpy() == ref["regime"].to_numpy()).all()
    assert np.nanmax(np.abs(d["ema100"] - ref["ema100"])) < 1e-8
    periods = rl.build_periods(d, VARIANT)
    pref = pd.read_csv(PARENT / f"regime_periods_{VARIANT}.csv")
    assert periods.reset_index(drop=True).astype(str).equals(pref.astype(str))
    print(f"canonical check OK: {len(d)} days, {len(periods)} periods")

    # --- inputs ---
    d[["date", "open", "high", "low", "close"]].to_csv(
        HERE / "daily_ohlc_input.csv", index=False)

    # --- reference with everything needed to debug a port ---
    cols = ["date", "open", "high", "low", "close",
            "ema20", "ema100", "ema100_slope", "ret20", "atr14", "ll20",
            "reb20", "reb20_atr", "long_cond", "short_cond", "rebound_cond",
            "warmup", "regime_close", "regime"]
    out = d[cols].copy()
    out["date"] = out["date"].dt.strftime("%Y-%m-%d")
    out.to_csv(HERE / "reference_daily.csv", index=False)

    periods.to_csv(HERE / "regime_periods.csv", index=False)

    win = out[(out["date"] >= "2025-08-01") & (out["date"] <= "2025-11-30")]
    win.to_csv(HERE / "test_window_2025.csv", index=False)

    print(f"wrote input={len(out)} rows, test window={len(win)} rows, "
          f"periods={len(periods)}")
    print(out.tail(3)[["date", "regime_close", "regime"]].to_string(index=False))


if __name__ == "__main__":
    main()

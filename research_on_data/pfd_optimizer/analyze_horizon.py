#!/usr/bin/env python3
"""Analyse the horizon experiment produced by research_horizon_2y.py."""
from __future__ import annotations

import argparse
from pathlib import Path

import numpy as np
import pandas as pd

DAY_MS = 86400000


def max_streak(x: np.ndarray) -> int:
    if len(x) == 0:
        return 0
    b = (x < 0).view(np.int8)
    if not b.any():
        return 0
    e = np.flatnonzero(np.diff(np.r_[0, b, 0]))
    return int((e[1::2] - e[0::2]).max())


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--dir", default="output/research/horizon_2y")
    args = p.parse_args()
    d = Path(args.dir)

    folds = pd.read_csv(d / "folds_all.csv")
    regime = pd.read_csv(d / "regime_labels.csv", parse_dates=["day"])
    folds["test_day"] = (folds["test_start"] // DAY_MS).astype(int)
    day_first = int((pd.Timestamp(regime["day"].iloc[0]).value // 10**6) // DAY_MS)
    reg_id = regime["regime"].to_numpy(np.int8)

    # Regime composition of every training window.
    matches, same_days, comps = [], [], []
    for _, r in folds.iterrows():
        idx0 = int(r["test_day"]) - day_first
        a = max(0, idx0 - int(r["H"]))
        seg = reg_id[a:idx0]
        cnt = np.bincount(seg, minlength=6)
        n = len(seg)
        same_days.append(int(cnt[int(r["regime"])]) if n else 0)
        matches.append(float(cnt[int(r["regime"])] / n) if n else 0.0)
        comps.append(cnt)
    folds["train_match_share"] = matches
    folds["train_same_regime_days"] = same_days
    for i in range(6):
        folds[f"train_days_r{i}"] = [int(c[i]) for c in comps]

    folds["period"] = pd.to_datetime(folds["test_start"], unit="ms").dt.strftime("%Y-H%m")
    folds["half"] = pd.to_datetime(folds["test_start"], unit="ms").dt.strftime("%Y-H%m").map(
        lambda s: s[:4] + ("H1" if int(s[-2:]) <= 6 else "H2")
    )

    rng = np.random.default_rng(7)

    def boot_ci(x, n=5000):
        x = np.asarray(x, dtype=float)
        if len(x) < 5:
            return (np.nan, np.nan)
        idx = rng.integers(0, len(x), size=(n, len(x)))
        m = x[idx].mean(axis=1)
        return (float(np.percentile(m, 2.5)), float(np.percentile(m, 97.5)))

    rows = []
    for H, q in folds.groupby("H"):
        for label in ["sel", "reg", "live", "oracle"]:
            net = q[f"{label}_test_net"].to_numpy(float)
            tr = q[f"{label}_test_trades"].to_numpy(float) if label != "oracle" else np.ones(len(q))
            wins = q[f"{label}_test_wins"].to_numpy(float) if label != "oracle" else np.zeros(len(q))
            ws = q[f"{label}_test_win_sum"].to_numpy(float) if label != "oracle" else np.zeros(len(q))
            ls = q[f"{label}_test_loss_sum"].to_numpy(float) if label != "oracle" else np.zeros(len(q))
            eq = np.cumsum(net)
            dd = float(np.max(np.maximum.accumulate(eq) - eq)) if len(eq) else 0.0
            rows.append(dict(
                H=H, variant=label, folds=len(q), trades=int(tr.sum()),
                mean_net=net.mean(), median_net=np.median(net), total=net.sum(),
                prof_folds=(net > 0).mean() * 100,
                win_rate=(wins.sum() / tr.sum() * 100) if tr.sum() else 0.0,
                pf=(ws.sum() / ls.sum()) if ls.sum() > 0 else np.nan,
                dd=dd, lose_streak=max_streak(net),
                trades_month=tr.sum() / (len(q) * 6 / 30),
                mean_ci_low=boot_ci(net)[0], mean_ci_high=boot_ci(net)[1],
                train_trades_median=float(q["train_trades"].median()) if "train_trades" in q else np.nan,
                train_trades_ge20=float((q["train_trades"] >= 20).mean() * 100) if "train_trades" in q else np.nan,
                train_trades_ge30=float((q["train_trades"] >= 30).mean() * 100) if "train_trades" in q else np.nan,
            ))
    summary = pd.DataFrame(rows)

    # Oracle capture: selected / oracle, and selection edge over the live config.
    sel = summary[summary.variant == "sel"].set_index("H")
    live = summary[summary.variant == "live"].set_index("H")
    ora = summary[summary.variant == "oracle"].set_index("H")
    cap = pd.DataFrame({
        "H": sel.index,
        "sel_mean": sel["mean_net"].values,
        "live_mean": live["mean_net"].values,
        "oracle_mean": ora["mean_net"].values,
        "capture_pct": (sel["mean_net"] / ora["mean_net"] * 100).values,
        "edge_vs_live": (sel["mean_net"] - live["mean_net"]).values,
        "sel_dd": sel["dd"].values,
        "sel_trades_month": sel["trades_month"].values,
        "no_trade_folds": folds[folds.pick_ci < 0].groupby("H").size().reindex(sel.index).fillna(0).astype(int).values,
    })

    # Regime composition match vs performance.
    match_rows = []
    for H, q in folds.groupby("H"):
        x = q["train_match_share"].to_numpy(float)
        y = q["sel_test_net"].to_numpy(float)
        corr = float(np.corrcoef(x, y)[0, 1]) if len(q) > 2 and np.std(x) > 0 else np.nan
        t1 = q[x <= np.median(x)]
        t2 = q[x > np.median(x)]
        match_rows.append(dict(
            H=H, mean_match=x.mean(),
            corr_match_net=corr,
            low_match_net=t1["sel_test_net"].mean(),
            high_match_net=t2["sel_test_net"].mean(),
            low_match_prof=(t1["sel_test_net"] > 0).mean() * 100,
            high_match_prof=(t2["sel_test_net"] > 0).mean() * 100,
        ))
    match = pd.DataFrame(match_rows)

    # Same-regime history vs total history.
    same_rows = []
    for H, q in folds.groupby("H"):
        for label, mask in [
            ("few_same_days", q["train_same_regime_days"] <= q["train_same_regime_days"].median()),
            ("many_same_days", q["train_same_regime_days"] > q["train_same_regime_days"].median()),
        ]:
            g = q[mask]
            same_rows.append(dict(H=H, bucket=label, folds=len(g),
                                  mean_net=g["sel_test_net"].mean(),
                                  prof=(g["sel_test_net"] > 0).mean() * 100))
    same = pd.DataFrame(same_rows).pivot(index="H", columns="bucket", values=["mean_net", "prof"])

    # Selection quality vs all configs on the same block (percentile of the
    # config chosen on train among all configs on test).
    tm_path = d / "test_matrix.npy"
    if tm_path.exists():
        from research_horizon_2y import build_grid, LIVE
        _, configs = build_grid()
        live_idx = next(
            ci for ci, c in enumerate(configs)
            if c["w"] == LIVE["w"] and c["sigma"] == LIVE["sigma"]
            and c["confirm"] == LIVE["confirm"] and c["trend"] == LIVE["trend"]
            and c["intz"] == LIVE["intz"] and c["vw"] == LIVE["vol_window"]
            and c["vmin"] == LIVE["vol_min"] and c["vmax"] == LIVE["vol_max"]
            and c["tp"] == LIVE["tp"] and c["sl"] == LIVE["sl"]
            and c["hold"] == LIVE["hold"]
        )
        mat = np.load(tm_path)
        pct_rows = []
        for H, q in folds.groupby("H"):
            sels, lives, meds, tops = [], [], [], []
            for _, r in q.iterrows():
                col = mat[:, int(r["block"]), 0]
                live_col = col[live_idx]
                sel_col = col[int(r["pick_ci"])] if int(r["pick_ci"]) >= 0 else np.nan
                sels.append(float(np.mean(col < sel_col)) * 100 if np.isfinite(sel_col) else np.nan)
                lives.append(float(np.mean(col < live_col)) * 100)
                meds.append(float(np.median(col)))
                tops.append(float(np.max(col)))
            pct_rows.append(dict(H=H, sel_percentile=np.nanmean(sels),
                                 live_percentile=np.nanmean(lives),
                                 median_config_net=np.mean(meds),
                                 best_config_net=np.mean(tops)))
        pct = pd.DataFrame(pct_rows)
        pct.to_csv(d / "selection_percentile.csv", index=False)

        # Ex-post best fixed config over the whole OOS period.
        total = mat[:, :, 0].sum(axis=1)
        order = np.argsort(total)[::-1]
        best_rows = []
        for rank, ci in enumerate(order[:20], start=1):
            c = configs[ci]
            net = mat[ci, :, 0]
            tr = mat[ci, :, 1].sum()
            ws = mat[ci, :, 3].sum()
            ls = mat[ci, :, 4].sum()
            eq = np.cumsum(net)
            best_rows.append(dict(
                rank=rank, total=float(total[ci]), mean=float(net.mean()),
                prof=(net > 0).mean() * 100, trades=int(tr),
                pf=(ws / ls) if ls > 0 else np.nan,
                dd=float(np.max(np.maximum.accumulate(eq) - eq)),
                w=c["w"], sigma=c["sigma"], confirm=c["confirm"],
                trend=c["trend"], intz=c["intz"], vw=c["vw"],
                vmin_=c["vmin"], vmax_=c["vmax"], tp=c["tp"], sl=c["sl"],
                hold=c["hold"],
            ))
        best_fixed = pd.DataFrame(best_rows)
        best_fixed.to_csv(d / "best_fixed_configs.csv", index=False)
        print("\n=== ex-post best fixed configs (whole OOS) ===")
        print(best_fixed.head(10).round(3).to_string(index=False))
        print(f"median config total: {np.median(total):.2f}% | "
              f"share positive: {(total > 0).mean() * 100:.1f}% | "
              f"live total: {total[live_idx]:.2f}%")
    else:
        pct = None

    # Parameter distributions.
    params = ["w", "sigma", "confirm", "trend", "intz", "vw", "vmin", "vmax", "tp", "sl", "hold"]
    dist_rows = []
    for H, q in folds.groupby("H"):
        for p in params:
            vc = q[p].value_counts()
            for val, cnt in vc.items():
                dist_rows.append(dict(H=H, param=p, value=val, count=int(cnt),
                                      share=cnt / len(q)))
    dist = pd.DataFrame(dist_rows)

    # Period breakdown.
    per_rows = []
    for (H, half), q in folds.groupby(["H", "half"]):
        per_rows.append(dict(H=H, half=half, folds=len(q),
                             sel=q["sel_test_net"].mean(),
                             live=q["live_test_net"].mean(),
                             oracle=q["oracle_test_net"].mean(),
                             prof=(q["sel_test_net"] > 0).mean() * 100))
    period = pd.DataFrame(per_rows)

    # Regime breakdown, aggregated across H.
    reg_rows = []
    for (H, name), q in folds.groupby(["H", "regime_name"]):
        reg_rows.append(dict(H=H, regime=name, folds=len(q),
                             sel=q["sel_test_net"].mean(),
                             reg=q["reg_test_net"].mean(),
                             live=q["live_test_net"].mean(),
                             oracle=q["oracle_test_net"].mean(),
                             prof=(q["sel_test_net"] > 0).mean() * 100))
    by_reg = pd.DataFrame(reg_rows)

    for name, df in [("summary_recomputed", summary), ("horizon_capture", cap),
                     ("regime_match", match), ("same_regime_days", same.reset_index()),
                     ("param_distribution", dist), ("period_breakdown", period),
                     ("regime_breakdown", by_reg)]:
        df.to_csv(d / f"{name}.csv", index=False)

    pd.set_option("display.width", 340)
    pd.set_option("display.max_columns", 40)
    print("=== horizon summary ===")
    print(summary.round(3).to_string(index=False))
    print("\n=== capture / edge ===")
    print(cap.round(3).to_string(index=False))
    if pct is not None:
        print("\n=== selection percentile on test ===")
        print(pct.round(3).to_string(index=False))
    print("\n=== regime match vs performance ===")
    print(match.round(3).to_string(index=False))
    print("\n=== same-regime history ===")
    print(same.round(3).to_string())
    print("\n=== period ===")
    print(period.round(3).to_string(index=False))
    print("\n=== regime ===")
    print(by_reg.round(3).to_string(index=False))


if __name__ == "__main__":
    main()

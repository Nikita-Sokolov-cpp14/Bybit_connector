#!/usr/bin/env python3
"""ML experiments for the PFD pure-pz swing strategy (BTC), purged walk-forward.

Three hypotheses:
  V1 raw ML      : features at every interval -> predict forward 24h return,
                   trade sign(pred) when |z|>threshold (no PFD signal used).
  V2 meta  (s3)  : existing pure-pz sigma=3.0 signals -> ML predicts per-signal
                   net PnL, keep signals with pred>0.
  V3 meta  (s2)  : relaxed pure-pz sigma=2.0 signals (many more) -> ML filter.

Controls:
  - baseline "all signals" for each sigma (no ML)
  - random filter keeping the same fraction of signals (average over seeds)

Rigor:
  - causal features only (data up to the signal interval);
  - purged walk-forward: train rows end at test_start - purge (24h), so no
    forward label overlaps the test window;
  - fixed modest hyperparameters (no per-fold tuning);
  - report test IC (Spearman pred vs realized) as a skill check.

Run (quick):  --recent-days 240 --initial-train 120 --test-len 30
Run (full):   (defaults) on the 2-year file
"""
from __future__ import annotations

import argparse
import time
from pathlib import Path

import numpy as np
import pandas as pd
from sklearn.ensemble import HistGradientBoostingRegressor
from scipy.stats import spearmanr

from pfd_optimizer.data_loader import df_to_arrays, load_aggregated_1s
from pfd_optimizer.pfd_indicator import (
    aggregate_intervals,
    compute_pfd_components,
    compute_regime_features,
    compute_signals_from_components,
)
from pfd_optimizer.backtest import run_backtest

DAY_MS = 86_400_000
W = 120
TP, SL, HOLD_SEC = 0.05, 0.01, 86400
FEE_BPS = 16.0
TARGET_H = 1440  # 24h in 60s intervals


def ema(x: np.ndarray, span: int) -> np.ndarray:
    return pd.Series(x).ewm(span=span, adjust=False).mean().to_numpy()


def build_features(dint: pd.DataFrame, comp: dict, vol_ratio: np.ndarray) -> tuple[np.ndarray, list[str]]:
    p = dint["vwap_last"].to_numpy(dtype=np.float64)
    flow = dint["flow"].to_numpy(dtype=np.float64)
    vol = (dint["buy_vol_acc"].to_numpy(dtype=np.float64)
           + dint["sell_vol_acc"].to_numpy(dtype=np.float64))
    s = pd.Series(p)
    r1 = s.pct_change()
    feats = {
        "pz": comp["pz"], "intz": comp["intz"],
        "comb": comp["pz"] - comp["intz"],
        "sig_px": comp["sig_px"], "std_flow": comp["std_flow"],
        "tr": comp["tr"], "flow": flow,
        "vol_ratio": vol_ratio,
        "ret1": r1.to_numpy(),
        "ret5": (s / s.shift(5) - 1.0).to_numpy(),
        "ret15": (s / s.shift(15) - 1.0).to_numpy(),
        "ret60": (s / s.shift(60) - 1.0).to_numpy(),
        "ret240": (s / s.shift(240) - 1.0).to_numpy(),
        "ret720": (s / s.shift(720) - 1.0).to_numpy(),
        "vol60": r1.rolling(60, min_periods=20).std().to_numpy(),
        "vol240": r1.rolling(240, min_periods=60).std().to_numpy(),
        "vol720": r1.rolling(720, min_periods=180).std().to_numpy(),
        "flow_mean60": pd.Series(flow).rolling(60, min_periods=20).mean().to_numpy(),
        "flow_std60": pd.Series(flow).rolling(60, min_periods=20).std().to_numpy(),
        "flow_mean240": pd.Series(flow).rolling(240, min_periods=60).mean().to_numpy(),
        "ema_d120": p / ema(p, 120) - 1.0,
        "ema_d360": p / ema(p, 360) - 1.0,
    }
    logvol = np.log1p(np.maximum(vol, 0.0))
    feats["logvol_ratio"] = (pd.Series(logvol)
                             - pd.Series(logvol).rolling(720, min_periods=180).median()).to_numpy()
    hour = (dint["ts_interval"].to_numpy(dtype=np.int64) // 3_600_000) % 24
    feats["hour_sin"] = np.sin(2 * np.pi * hour / 24.0)
    feats["hour_cos"] = np.cos(2 * np.pi * hour / 24.0)
    names = list(feats.keys())
    X = np.column_stack([np.asarray(feats[k], dtype=np.float64) for k in names]).astype(np.float32)
    return X, names


def forward_return(p: np.ndarray, h: int) -> np.ndarray:
    fwd = np.full(len(p), np.nan)
    fwd[:-h] = p[h:] / p[:-h] - 1.0
    return fwd


def label_signals(sig_idx, signal, ts_int, px_int, ts1, high1, low1, close1) -> np.ndarray:
    """Independent per-signal net PnL (no position blocking) for meta-labels."""
    out = np.full(len(sig_idx), np.nan)
    hold_ms = HOLD_SEC * 1000
    fee = FEE_BPS / 10000.0
    for j, i in enumerate(sig_idx):
        e_ts = int(ts_int[i]); e_px = float(px_int[i]); d = int(signal[i])
        if not np.isfinite(e_px) or e_px <= 0:
            continue
        e0 = int(np.searchsorted(ts1, e_ts, side="right"))
        e1 = int(np.searchsorted(ts1, e_ts + hold_ms, side="right"))
        if e0 >= e1:
            out[j] = (-2 * fee) * 100.0
            continue
        h = high1[e0:e1]; l = low1[e0:e1]
        if d == 1:
            tp = h >= e_px * (1 + TP); sl = l <= e_px * (1 - SL)
            tp_px, sl_px = e_px * (1 + TP), e_px * (1 - SL)
        else:
            tp = l <= e_px * (1 - TP); sl = h >= e_px * (1 + SL)
            tp_px, sl_px = e_px * (1 - TP), e_px * (1 + SL)
        itp = int(np.argmax(tp)) if tp.any() else -1
        isl = int(np.argmax(sl)) if sl.any() else -1
        if itp < 0 and isl < 0:
            exit_px = close1[e1 - 1]
        elif isl < 0 or (itp >= 0 and itp < isl):
            exit_px = tp_px
        else:
            exit_px = sl_px  # SL or same-bar conservative
        gross = d * (exit_px / e_px - 1.0)
        out[j] = (gross - 2 * fee) * 100.0
    return out


def net_metrics(trades_df: pd.DataFrame) -> dict:
    if trades_df is None or trades_df.empty:
        return {"n": 0, "net": 0.0, "mean": 0.0, "win": 0.0, "dd": 0.0}
    p = trades_df["pnl_pct"].to_numpy(float)
    eq = np.concatenate(([0.0], np.cumsum(p)))
    dd = np.maximum.accumulate(eq) - eq
    return {"n": int(len(p)), "net": float(p.sum()), "mean": float(p.mean()),
            "win": float((p > 0).mean()), "dd": float(dd.max())}


def make_folds(ts_min, ts_max, initial_train, test_len, step):
    d0, dmax = ts_min // DAY_MS, ts_max // DAY_MS
    folds, k = [], 0
    while True:
        sd = d0 + initial_train + k * step
        if sd * DAY_MS >= ts_max:
            break
        ed = min(dmax + 1, sd + test_len)
        folds.append((sd * DAY_MS, ed * DAY_MS - 1))
        k += 1
    return folds


def fit_predict(Xtr, ytr, Xte, seed=0):
    m = HistGradientBoostingRegressor(
        max_iter=200, max_depth=3, learning_rate=0.05, min_samples_leaf=80,
        l2_regularization=1.0, random_state=seed,
    )
    m.fit(Xtr, ytr)
    return m.predict(Xte)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", default="../data_loader/BTCUSDT/aggregate_1s.csv")
    ap.add_argument("--out", default="output/research/ml")
    ap.add_argument("--recent-days", type=int, default=0)
    ap.add_argument("--initial-train", type=int, default=365)
    ap.add_argument("--test-len", type=int, default=45)
    ap.add_argument("--step", type=int, default=45)
    ap.add_argument("--random-seeds", type=int, default=5)
    args = ap.parse_args()

    t0 = time.time()
    df1 = load_aggregated_1s(args.data)
    if args.recent_days:
        cutoff = int(df1["ts"].max()) - args.recent_days * DAY_MS
        df1 = df1[df1["ts"] >= cutoff].copy()
    arrays = df_to_arrays(df1)
    dint = aggregate_intervals(df1, 60)
    ts1 = arrays["ts"]; high1 = arrays["high"]; low1 = arrays["low"]; close1 = arrays["close"]
    ts_int = dint["close_last_ts"].to_numpy(dtype=np.int64)
    px_int = dint["vwap_last"].to_numpy(dtype=np.float64)
    p = px_int

    comp = compute_pfd_components(dint, W, "vwap", max_gap_sec=3600.0)
    vr = compute_regime_features(dint, comp, price_source="vwap", vol_window=720,
                                 max_gap_sec=3600.0)["vol_ratio"]
    X, names = build_features(dint, comp, vr)
    fwd = forward_return(p, TARGET_H)
    print(f"rows={len(df1):,} intervals={len(dint):,} features={len(names)} "
          f"({time.time()-t0:.0f}s)", flush=True)

    # signals
    sig3 = compute_signals_from_components(dint, comp, 3.0, signal_mode="momentum",
                                           confirm_intervals=0, trend_ema_span=0,
                                           direction="both", pz_weight=1.0, intz_weight=0.0)
    sig2 = compute_signals_from_components(dint, comp, 2.0, signal_mode="momentum",
                                           confirm_intervals=0, trend_ema_span=0,
                                           direction="both", pz_weight=1.0, intz_weight=0.0)
    print(f"signals: sigma3={int((sig3!=0).sum())} sigma2={int((sig2!=0).sum())}", flush=True)

    # independent labels for meta variants
    idx3 = np.flatnonzero(sig3 != 0)
    lab3 = label_signals(idx3, sig3, ts_int, px_int, ts1, high1, low1, close1)
    idx2 = np.flatnonzero(sig2 != 0)
    lab2 = label_signals(idx2, sig2, ts_int, px_int, ts1, high1, low1, close1)
    print(f"labels: sigma3={len(lab3)} sigma2={len(lab2)} ({time.time()-t0:.0f}s)", flush=True)

    folds = make_folds(int(df1["ts"].min()), int(df1["ts"].max()),
                       args.initial_train, args.test_len, args.step)
    print(f"folds={len(folds)}", flush=True)
    purge_ms = HOLD_SEC * 1000

    rows = []
    ic_rows = []

    def backtest_test(signal_test, ts_s, ts_e, name, fold):
        tmask = (ts_int >= ts_s) & (ts_int <= ts_e) & (signal_test != 0)
        idx = np.flatnonzero(tmask)
        if len(idx) == 0:
            return {"variant": name, "fold": fold, **net_metrics(pd.DataFrame())}
        res = run_backtest(ts_int[idx], signal_test[idx], px_int[idx], arrays,
                           TP, SL, HOLD_SEC, fee_bps=FEE_BPS, conservative_intrabar=True,
                           start_ts=ts_s, end_ts=ts_e, max_gap_sec=3600.0)
        return {"variant": name, "fold": fold, **net_metrics(res.to_frame())}

    for f, (ts_s, ts_e) in enumerate(folds, start=1):
        cutoff = ts_s - purge_ms
        tr = np.flatnonzero((ts_int < cutoff) & np.isfinite(fwd) & np.isfinite(X).all(axis=1))
        te = np.flatnonzero((ts_int >= ts_s) & (ts_int <= ts_e) & np.isfinite(X).all(axis=1))
        if len(tr) < 5000 or len(te) == 0:
            continue

        # ---- V1 raw ML (threshold from a chronological calibration slice) ----
        tr_sub = tr[::5]
        n_fit = int(len(tr_sub) * 0.8)
        fit_idx, cal_idx = tr_sub[:n_fit], tr_sub[n_fit:]
        pred_cal = fit_predict(X[fit_idx], fwd[fit_idx], X[cal_idx])
        thr = 3.0 * (float(np.std(pred_cal)) or 1.0)
        pred1 = fit_predict(X[tr_sub], fwd[tr_sub], X[te])
        sig1 = np.zeros(len(ts_int), dtype=np.int8)
        sig1[te[pred1 > thr]] = 1
        sig1[te[pred1 < -thr]] = -1
        rows.append(backtest_test(sig1, ts_s, ts_e, "V1_raw_ml", f))
        if len(te) > 10:
            ic_rows.append({"variant": "V1_raw_ml", "fold": f,
                            "ic": float(spearmanr(pred1, fwd[te]).correlation)})

        # ---- meta variants ----
        for tag, sig, idx_all, lab in [("V2_meta_s3", sig3, idx3, lab3),
                                       ("V3_meta_s2", sig2, idx2, lab2)]:
            times = ts_int[idx_all]
            pos_tr = np.flatnonzero(times < cutoff)
            pos_te = np.flatnonzero((times >= ts_s) & (times <= ts_e))
            if len(pos_tr) < 50 or len(pos_te) == 0:
                continue
            ytr = lab[pos_tr]
            Xtr = X[idx_all[pos_tr]]
            ok = np.isfinite(ytr) & np.isfinite(Xtr).all(axis=1)
            if ok.sum() < 50:
                continue
            predm = fit_predict(Xtr[ok], ytr[ok], X[idx_all[pos_te]])
            rows.append(backtest_test(sig, ts_s, ts_e, f"{tag}_all", f))
            keep = predm > 0.0
            sigf = np.zeros(len(ts_int), dtype=np.int8)
            te_idx = idx_all[pos_te[keep]]
            sigf[te_idx] = sig[te_idx]
            rows.append(backtest_test(sigf, ts_s, ts_e, f"{tag}_ml", f))
            keep_rate = float(keep.mean())
            rng = np.random.default_rng(f)
            for _ in range(args.random_seeds):
                pick = rng.random(len(pos_te)) < keep_rate
                sigr = np.zeros(len(ts_int), dtype=np.int8)
                ri = idx_all[pos_te[pick]]
                sigr[ri] = sig[ri]
                rows.append(backtest_test(sigr, ts_s, ts_e, f"{tag}_rand", f))
            realized = lab[pos_te]
            okr = np.isfinite(realized)
            if okr.sum() > 10:
                ic_rows.append({"variant": tag, "fold": f,
                                "ic": float(spearmanr(predm[okr], realized[okr]).correlation)})

        print(f"fold {f} done ({time.time()-t0:.0f}s)", flush=True)

    rdf = pd.DataFrame(rows)
    outdir = Path(args.out); outdir.mkdir(parents=True, exist_ok=True)
    rdf.to_csv(outdir / "per_fold.csv", index=False)

    # aggregate
    agg = []
    for v, g in rdf.groupby("variant"):
        nets = g["net"].to_numpy(float)
        agg.append({
            "variant": v, "folds": len(g), "total_net_pct": float(nets.sum()),
            "mean_fold_net_pct": float(nets.mean()) if len(nets) else 0.0,
            "pct_profitable_folds": float((nets > 0).mean() * 100) if len(nets) else 0.0,
            "total_trades": int(g["n"].sum()),
            "mean_trade_net_pct": float(g["net"].sum() / max(g["n"].sum(), 1)),
            "mean_win_rate": float(np.average(g["win"], weights=g["n"])) if g["n"].sum() else 0.0,
            "median_dd_pct": float(g["dd"].median()),
        })
    adf = pd.DataFrame(agg).sort_values("variant")
    adf.to_csv(outdir / "summary.csv", index=False)
    if ic_rows:
        pd.DataFrame(ic_rows).to_csv(outdir / "ic.csv", index=False)
        icdf = pd.DataFrame(ic_rows)
        print("\n=== test IC (Spearman pred vs realized) ===")
        print(icdf.groupby("variant")["ic"].agg(["mean", "median", "count"]).to_string())

    pd.set_option("display.width", 240)
    print("\n=== ML VARIANT COMPARISON (purged WF) ===")
    print(adf.to_string(index=False))
    print(f"\nelapsed {time.time()-t0:.0f}s -> {outdir}")


if __name__ == "__main__":
    main()

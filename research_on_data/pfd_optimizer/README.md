# PFD Hyperparameter Optimizer

Offline grid search + walk-forward for **Price-Flow Divergence (PFD)** on Bybit
1-second aggregated data.

Current live (since 2026-12-01): two PFD configs selected by the daily
`ema_20_100_c3` regime:

| Regime | Config | Direction | W | pz/intz | Confirm | RSI |
|---|---|---|---:|---|---:|---|
| short | S1 | short | 60 | 1 / 1 | 1 | 15m < 50 |
| flat | F1t3 | long | 360 | 0 / 1 | 0 | no |

Both: 300s, TP3%, SL0.75%, hold48h. No trades in long/rebound. C++ uses
`PfdConfig`, two `PriceFlowDivergence` instances, and per-config
direction/exits. Live variant derivation: [`LIVE_VARIANT.md`](LIVE_VARIANT.md).

Fixed S1 on the 2-year file (805 days, fee 16 bps):

| Variant | Trades | Net | PF | DD | 10x45d mean | Positive |
|---|---:|---:|---:|---:|---:|---:|
| S1 | 358 | -77.04% | 0.73 | 88.2% | -1.65% | 3/10 |
| S1 + RSI<50 15m | 313 | -46.95% | 0.80 | 60.8% | +0.16% | 5/10 |
| **S1 + RSI + short regime** | **52** | **+11.86%** | **1.33** | **8.0%** | **+1.67%** | **5/10** |

The regime filter is the main improvement: it removes most bad periods. Only
52 trades over two years, so the edge is thin; forward test is required.

> Historical: C1 was live on 2026-11-25..11-27 and was replaced by S1+RSI+regime.

C1 validation on its source file `data_loader/BTCUSDT_short_new`: 4 folds
train20/test8 give **+17.74%**, 40 trades, 4/4 profitable (median 4.85%/fold,
PF 2.50, DD 1.61%); full 52-day fixed window +12.14%, PF 1.51, DD 5.76%.
On a different 63-day feed the same C1 gives +1.80% on 4 folds and -6.46% on
the full window; over two years mean -15.33%/45d.

Short-only vs both/long with the same parameters:

| Dataset | short | both | long |
|---|---:|---:|---:|
| source file, full 52d | **+12.14%** | -27.40% | -43.22% |
| 2 years, mean net / 45d | **-15.33%** | -22.90% | -19.28% |

Short-only is clearly better, but still loses over two years. In C++ the
per-config `PfdDirection` blocks the wrong side in
`TradeManager::makeTrade`; the global `shortOnly` flag was removed.

Model/specification without tuned values (formulas, signal rules, filters and
the full parameter catalog): [`PFD_MODEL.md`](PFD_MODEL.md).

## Input

`research_on_data/aggregated_1s/aggregated_1s.csv`

Columns: `ts, open, high, low, close, buy_vol, sell_vol, trade_count, vwap`
- `ts` — UTC ms (start of second), int64
- prices/volumes float, `trade_count` int, `vwap` float

The loader detects tab/comma/semicolon, sorts by `ts`, removes duplicate
timestamps and drops unusable rows.

## Install

```bash
cd research_on_data/pfd_optimizer
pip install -r requirements.txt
```

## Run

```bash
python run_optimization.py \
  --config config.yaml \
  --data ../aggregated_1s/aggregated_1s.csv \
  --output output
```

Quick checks:
- `config_micro.yaml` — one configuration, smoke test.
- `config_small.yaml` — reduced grid.
- `config_accuracy.yaml` — direction/accuracy research grid (see below).

Directional-accuracy research without the full backtest:

```bash
python research_pfd.py --data ../aggregated_1s/aggregated_1s.csv   --interval 60 --window 360 --horizons 120,240,360   --intz-weights 0,0.5,1.0 --trend-emas 0,120,360 --out output/research
```

It writes `output/research/direction_accuracy.csv` with long/short accuracy,
mean net return after fees, and accuracy per chronological block (a cheap
stability check).

Early-exit research:

```bash
python research_exit.py --data ../aggregated_1s/aggregated_1s.csv \
  --thresholds none,0,0.5,1,1.5,2,2.5,3 --out output/research
```

It exits a position when the same `comb` score turns opposite (long:
`comb <= -T`, short: `comb >= +T`) and writes
`output/research/exit_test_summary.csv`. Result on the best 6-24h config:
**the opposite-PFD exit does not improve the strategy** - it cuts winners and
reduces net PnL/PF. Baseline: +0.383% mean PnL/trade, PF 2.13, +1.684%
mean net/fold. Best opposite-exit variant (T=3.0): +0.311%, PF 1.91, +1.493%.

Trailing-stop research:

```bash
python research_trailing.py --data ../aggregated_1s/aggregated_1s.csv \
  --out output/research
```

It starts trailing after `activation` profit and trails the best high/low by
`distance`, keeping the initial 0.5% stop before activation. Result: trailing
does **not** improve net PnL. A tight 0.5% trail after +0.25% raises win rate
to 60.7% and median Sharpe to 0.94 (baseline 0.51) and slightly lowers max DD,
but mean net/fold falls from +1.684% to +1.344%. Loose trails are equivalent
to the baseline. Details are in `PFD_REPORT.txt` section 4.9.

Volatility-adaptive TP research:

```bash
python research_adaptive_tp.py --data ../aggregated_1s/aggregated_1s.csv \
  --out output/research
```

It tests the rule "calm -> TP 1.5%, volatile -> TP 2.0%, SL 0.5%" using ATR
ratio and PFD `vol_ratio`. Best simple rule: `vol_ratio < 1.0 -> TP 1.5%,
else TP 2.0%`. On the 44-day file (7 folds):

| Variant | Trades | Win rate | Mean net/fold | Median net | Median Sharpe | Median DD |
|---|---:|---:|---:|---:|---:|---:|
| fixed TP 2% | 27 | 51.9% | +1.332% | +1.332% | 0.514 | 0.913% |
| fixed TP 1.5% | 28 | 57.1% | +1.093% | +1.540% | 0.340 | 0.820% |
| dynamic vol_ratio<1.0 | 27 | 55.6% | +1.371% | +2.383% | 0.925 | 0.820% |

The hypothesis is supported in aggregate: adaptive TP improves median net,
Sharpe and win rate, and slightly improves mean net. Details are in
`PFD_REPORT.txt` section 4.10.

However, a threshold-stability scan (`research_vol_thresholds.py`, section
4.11) shows that the improvement is concentrated in one fold: at T=1.00 fold 2
improves, fold 1 and fold 3 get worse, other folds are unchanged; the worst
fold is unchanged. The 0.95-1.05 range is a plateau, not a robust new edge.
If one threshold is needed, use T=1.00 as the centre of the plateau (or 0.95
for slightly higher mean), but treat adaptive TP as an unproven hypothesis.

## PFD logic (matches C++)

For each `interval_sec` bucket:
1. `buyAcc=sum(buy_vol)`, `sellAcc=sum(sell_vol)`,
   `flow=(buyAcc-sellAcc)/(buyAcc+sellAcc)` (0 if total < 1e-12).
2. `price_mid` = last second `vwap` or `close` (`price_source`).
3. Buffers `price_series`, `flow_series` have length `W+1`; no signal until full.
4. `tr = p[i]/p[i-W]-1`.
5. `rets = p[j]/p[j-1]-1`, `j=i-W+1..i`,
   `sigPx = std(rets, ddof=1) * sqrt(W)`.
6. `flow_window = flow[i-W:i]` (last **W**, not W+1),
   `intz = mean(flow_window) * sqrt(W) / std(flow_window, ddof=1)`.
7. `pz = tr / sigPx`, `comb = pz - intz`.
   Guard: `sigPx < 1e-9` or `stdFlow < 1e-9` -> neutral.
8. `comb >= sigma` -> Buy, `comb <= -sigma` -> Sell.

The implementation is fully vectorised (pandas rolling + NumPy) and is checked
against the C++/naive loop on synthetic data.

### Research extensions (optional, default = original spec)

Additional grid keys can be added to `params`:

| Key | Default | Meaning |
|---|---|---|
| `signal_mode` | `momentum` | `momentum` or `reversal` (opposite sign) |
| `confirm_intervals` | `0` | require N previous signals of the same side |
| `trend_ema_span` | `0` | EMA span in intervals; 0 = off |
| `trend_filter_mode` | `aligned` | `aligned` (Buy above EMA) or `against` |
| `direction` | `both` | `both`, `long`, `short` |
| `pz_weight` | `1.0` | weight of `pz` in the score |
| `intz_weight` | `1.0` | weight of `intz` in the score |
| `trend_strength_min` | `0.0` | min `|price/EMA-1|` for the trend filter |
| `autocorr_window` | `0` | rolling window for lag-1 return autocorrelation; 0 = off |
| `autocorr_mode` | `follow` | `follow` (only trade positive autocorr) or `fade` (flip in negative autocorr) |
| `autocorr_threshold` | `0.0` | min absolute autocorrelation |
| `vol_window` | `0` | rolling window for the volatility median; 0 = off |
| `vol_ratio_min` | `0.0` | min `sigPx / rolling_median(sigPx)` |
| `vol_ratio_max` | `1e9` | max `sigPx / rolling_median(sigPx)` |

The score is `pz_weight * pz - intz_weight * intz`. Setting
`intz_weight: 0` gives pure price momentum, which is a useful control and is
often better for 4–6h horizons than the default `comb`.

## Backtest

- One position at a time; signals while in position are ignored.
- Entry: close of the second in which the signal is produced
  (`close_last_ts` / `close_last`).
- Exit: first of TP, SL, timeout.
- TP/SL are checked on every 1s `high`/`low` of the holding period.
- Same 1s bar hits TP and SL -> SL wins when
  `conservative_intrabar: true`.
- Fees: `fee_bps` on **both** entry and exit (default 16 bps per side).
- Timeout closes at the last available 1s close before `max_hold_sec`.
- Short PnL is `-(exit/entry - 1)` (fixed; the old code used `entry/exit-1`).
- Trades are clipped to the fold boundary; positions still open at the test
  end are closed at the last available close.

Note: entry at the close of the signal second is what the specification asks
for, but it is slightly optimistic for live execution (the signal is only
known after that second closes). Add a realistic entry delay before trusting
absolute PnL numbers.

## Walk-forward

- Day-based splits. `train_days` / `test_days` can be set explicitly; when
  omitted, `block = total_days // (n_folds + 1)` and both are set to `block`.
- `walk_forward_mode`: `expanding` (train from the first day) or `rolling`
  (fixed-length train window).
- Indicator history is computed **causally on the full series** and then sliced.
  This gives the test fold a proper warm-up without leaking future data.
- Objective: `sharpe` (`sharpe_trades`), `profit_factor`, `net_pnl`
  (`net_pnl_pct`) or `calmar`. Aliases are normalised.
- `min_trades` / `min_win_rate` reject unreliable parameter sets.
- Risk constraints: `min_profit_factor`, `max_drawdown_pct`,
  `min_expectancy_pct`, and `min_total_trades` (used for the final top-10
  table). A train config that violates a constraint is never selected.
- Metrics are trade-based Sharpe `mean/std(ddof=1) * sqrt(N)` (not annualised),
  net PnL%, win rate (net of fees), gross win rate, profit factor, max drawdown
  on the closed-trade equity curve, avg hold, Buy/Sell signal counts,
  % time in position, Calmar, expectancy, and TP/SL/timeout breakdown.

## Outputs (`output/`)

- `results_per_fold.csv` — best train config per fold + train/test metrics.
- `aggregate_test.csv` — median/mean/std/min/max and % profitable folds.
- `all_configs_test_metrics.csv` — test metrics of **every** config on every fold.
- `all_configs_test_summary.csv` — per-config medians over folds.
- `top10_configs.csv` — top-10 by **median(test_sharpe)** across all test folds.
- `top10_expectancy.csv` — top-10 by **median(test_expectancy_pct)** with
  `min_total_trades`, `min_profit_factor` and `max_drawdown_pct` filters.
- `summary.json` — run metadata and elapsed time.

## Performance

The original implementation recomputed the indicator in Python loops and
rescanned every second for every interval (`O(n_intervals * max_hold)`).
The current version:

- vectorises interval aggregation and rolling statistics;
- computes raw PFD components once per `(interval, W, price_source)`;
- reuses signal arrays across all TP/SL/hold combinations;
- backtests with NumPy first-passage searches instead of pandas row iteration.

On this machine the full `config.yaml` grid (18,144 configs × 7 folds) over the
9.7-day file runs in ~4 minutes instead of ~2 hours. The reduced
`config_small.yaml` runs in ~1.5 seconds.

## Expectancy + risk-constrained search (6-24h)

`config_expectancy.yaml` runs a 6-24h grid with:

```yaml
objective: expectancy
min_trades: 3
min_profit_factor: 1.2
max_drawdown_pct: 2.0
min_expectancy_pct: 0.0
min_total_trades: 20
```

Result (10,368 configs, 51,840 backtests, ~95 s): best mean test expectancy
configuration is `interval=60s, W=120, sigma=3.0, confirm=1, intz_weight=1.0,
vol_window=720, vol_ratio>=0.8, TP=2%, SL=0.5%, hold=24h`:

- 22 test trades
- mean expectancy +0.432%/trade, median +0.266%
- mean net PnL +1.684%/fold, median +1.332%
- mean win rate 55.3%, median 60%
- median PF 1.81, median max DD 0.91%
- 80% profitable folds

It is saved in `config_expectancy_best.yaml`. This is an ex-post evaluation
on 36 days; fold 4 is negative and the sample is small, so out-of-sample
validation is required.

## Live-parameter audit and vol24/vol1h/volspike search (2026-11-18)

All signal/exit parameters from `trading_strategy/settings.h` are present in the
grid: `interval_sec`, `window_size`, `sigma`, `confirm_intervals`, `direction`,
`price_source`, `pz_weight`/`intz_weight`, `trend_ema_span`,
`trend_filter_mode`, `trend_strength_min`, `vol_window`, `vol_ratio_min/max`,
`vol24_max`, `take_profit`, `stop_loss`, `max_hold_sec`. Only position sizing
(`leverage`, `defaultQty`) and execution details (limit offsets, order
timeouts) are outside the grid. The hold timer is fixed from entry; a repeated
same-side signal is ignored and does not extend it.

Three realized-volatility gates were added to the optimizer:

```yaml
vol24_max: 0.0      # block entries when 24h annualized vol > x
vol1h_max: 0.0      # block entries when 1h annualized vol > x
volspike_max: 0.0   # block entries when vol1h / vol24 > x
```

`0` disables a gate. `compute_regime_features` now returns `vol24`, `vol1h`
and `volspike`; `compute_signals_from_components` applies the thresholds.
Old configs are unchanged (all gates default to off).

The current live S1 also uses two filters implemented in C++ outside this
optimizer grid: RSI(14) on 15m < 50, and the daily `ema_20_100_c3` regime
(trade only in `short`). The regime seed `resources/regime_daily.csv` covers
completed days since 2024-09-01; without it the regime warmup is 60 days. Refresh it with
`python3 resources/update_regime_daily.py` (Bybit kline API, log-file fallback;
it also appends the current partial day from the live log).

`config_vol_filters.yaml` varies the three gates on top of the fixed live
signal (256 configs). On the 61-day window the best in-sample combos reach
+14-15% with 24-32 trades and DD 1.7-5.5%, versus +6.13% / DD 4.95% for the
live config. Out of sample (train to Nov 1, test Nov 2-18) the average effect
is protective: vol24 cap 45% gives +0.38% versus -2.33% with the gate off;
vol1h 70% gives +0.09% versus -1.20%; volspike 1.5 gives +0.16% versus -1.01%.
However, automatic selection on train still did not pick the vol24 cap and
lost -3.80% on the test window, so the rule must be fixed in advance rather
than chosen per fold. Details: `PFD_REPORT.txt` 4.22, `LIVE_VARIANT.md` 9.

## Live check and 2-month re-optimization (2026-11-18; live updated 2026-11-20)

As of 2026-11-25 the live config is C1 (see `LIVE_VARIANT.md` and
`PFD_REPORT.txt` 4.26). The numbers below are historical, for the pre-C1
variants.

Updated 63-day file: 2026-09-17 ... 2026-11-18 (3.92M rows, one 31.7h gap).

The live variant (W120, sigma3, confirm1, intz1, TP2%/SL0.5%, hold24h) over the
last two months: 54 trades, win 38.9%, net **+6.134%**, PF 1.25, DD 4.95%,
max 7 consecutive losses, 27.4 trades/month. But the last two weeks are negative
(Nov 5-11 -1.718%, Nov 12-18 -2.370%) and Nov 15-17 alone is **-4.06%**.

Cause is a regime shift, not a broken TP/SL:
- 1h realized vol (annualized): 33.2% (Sep 20-Oct 31) -> 42.0% (Nov 1-11) ->
  **64.9%** (Nov 12-18);
- price 81,235 -> 64,038;
- last 14 days: longs 11 trades -6.52%, shorts 11 trades +2.43%;
- a 0.5% stop (~$320 at 64k) is below the 1-minute noise, hence repeated stops.

A fresh grid (13,824 configs: W, sigma, confirm, trend, intz, vol filter, TP/SL,
hold) on the last two months gives attractive in-sample configs:

| Config | Trades | Net | PF | DD | Streak |
|---|---:|---:|---:|---:|---:|
| current TP2/SL0.5 | 54 | +6.13% | 1.25 | 4.95% | 7 |
| A TP2/SL2 | 43 | +9.07% | 1.38 | 6.32% | 3 |
| B TP2/SL2 confirm1 | 39 | +11.04% | 1.54 | 6.40% | 3 |
| D W360 TP5/SL2 | 24 | +11.19% | 2.22 | 4.87% | 4 |

However, **none of it is portable**. Training on Sep 17-Nov 1 and testing on
Nov 2-18 (the problematic period): 0 of the top-20 configs by train expectancy
and 0 of the top-20 by train net were profitable out of sample (mean -4.9% and
-6.4%). Only 18.2% of all configs were positive in the test window; the best
test configs had train net of -6 to -7%. Train/test weighted-expectancy
correlation is +0.04. An 8-fold expanding walk-forward on the 63-day file
produced 2/8 profitable folds and ~1 trade per fold.

Conclusion: the November losses are a regime break; re-optimizing on the last
two months would just fit the November trajectory. Keep the live configuration
(or reduce size); if a softer risk profile is wanted, B (TP2/SL2) is the only
balanced candidate, but it also lost the last week (-3.59%) and needs a
demo/forward test. Next: pause after 3-4 consecutive losses, a volatility
kill-switch, a trend/direction filter tested out of sample, and new signals.

Files: `research_reopt_2m.py --part split|eval`,
`output/research/reopt_2m/`, report sections 4.19-4.20.

## Protective filters against the November loss cluster (2026-11-18)

Tested on the 63-day 1s file and on a 13-month BTCUSDT_1m proxy (same
price-momentum core, no flow, 1-minute resolution). The 2-year 1s file is no
longer available, so the proxy is indicative only.

| Rule | 63d full | Nov 12-18 | Nov 15-17 | DD | Streak | 13m proxy |
|---|---:|---:|---:|---:|---:|---|
| base TP2/SL0.5 | +6.13% | -2.37% | -4.46% | 4.95% | 7 | PF 1.24, DD 4.1% |
| vol24 cap 45% | **+12.72%** | 0 (no trades) | 0 | 1.73% | 3 | PF 1.61, DD 1.6% |
| vol24 cap 50% | +11.94% | -1.64% | -1.64% | 1.73% | 3 | PF 1.51, DD 1.6% |
| vol1h > 1.5x vol24 block | +8.47% | **+1.73%** | -0.36% | 1.80% | 3 | PF 1.40, DD 2.5% |
| cooldown 3 losses, 6h | +7.77% | -0.73% | -3.24% | 3.31% | 5 | PF 1.31, DD 3.3% |
| EMA72h trend only | +3.53% | +0.87% | -2.46% | - | - | - |
| ATR/vol stop 4x1h | +13.80% | +0.26% | -1.67% | 6.24% | 3 | **-5.44%, DD 9.7%** |

What works: a hard volatility kill-switch (`vol24 > 45-50%` annualized) removes
the November trades entirely and improves the calm period too; the softer
`vol1h > 1.5 x vol24` spike filter keeps trading and still cuts the loss 3-6x;
a 6h cooldown after 3 consecutive losses helps without touching the calm period.

What does not: a trend filter as the only rule destroys the calm-period edge
(+1.8% vs +6.1% over 61 days); ATR/volatility-scaled stops look good on 63 days
but lose on the 13-month proxy and multiply per-trade risk; the post-gap guard
has no effect (the gap was Nov 11-12, the losses Nov 15-18).

Caveat: the 45/50% and 1.5x thresholds come from 63 days plus the 1m proxy;
forward/paper test is required. The 50% cap means sitting out ~27% of the time
(45% -> ~36%). Details: `PFD_REPORT.txt` 4.21.

## Full 2-month rerun with volatility filters (2026-11-19)

> Historical: vol24 was live on 2026-11-20..11-25. It was replaced by C1 on
> 2026-11-25; C1 has all three vol gates off.

Full grid on the 63-day file, now including `vol24_max`, `vol1h_max` and
`volspike_max`: 186,624 configs (including redundant vol-window combinations).
Top in-sample results vs the live config:

| Config | Trades | Net | PF | DD | Streak | Last14d |
|---|---:|---:|---:|---:|---:|---:|
| live before vol24 | 54 | +6.13% | 1.25 | 4.95% | 7 | -4.09% |
| best net (TP2/SL1, vol caps) | 31 | +17.06% | 2.68 | 3.85% | 3 | +1.63% |
| best live exits (TP2/SL0.5 + caps) | 29 | +15.18% | 2.67 | 1.73% | 3 | +0.86% |
| best weighted exp (TP2/SL2) | 17 | +10.41% | 3.13 | 3.94% | 4 | +3.36% |

Minimal one-change variant (only an entry gate, exits untouched):

| Config | Trades | Net | PF | DD | Streak | Last14d | Last7d |
|---|---:|---:|---:|---:|---:|---:|---:|
| live | 54 | +6.13% | 1.25 | 4.95% | 7 | -4.09% | -2.37% |
| live + vol24<=45% | 33 | +14.40% | 2.24 | 1.73% | 3 | +0.90% | 0.00% |
| live + vol24<=50% | 36 | +11.94% | 1.85 | 1.73% | 3 | -0.74% | -1.64% |

All top configs use `vol24 <= 45%`. On the whole grid with live exits, the
vol24 cap moves the average 61-day result from -7.87% to -1.45% and the share
of profitable configs from 20% to 47-49%. In the losing days Nov 12-18 and
Nov 15-17 the filtered configs take **0 trades** (0.00%) while the live config
loses -2.37% and -4.46%.

Out of sample (train to Nov 1, test Nov 2-18) the average effect of the cap is
still positive (-1.34% -> +0.44% across the grid; with live exits -2.34% ->
-0.07%), but the config selected on train made 0 test trades. So the filter is
a defensive overlay, not extra alpha: it avoids the crash by not trading.

**This was the live variant on 2026-11-20..11-25.** It was replaced by C1
on 2026-11-25; C1 uses a different signal and has all vol gates off.
Details of the volatility study: `PFD_REPORT.txt` 4.21-4.25.

## F1 long-momentum in flat regime (2-year check, 2026-12-01)

`F1_long_mom_300s_w360_s2_tp5_sl0.75`: 300s / W360 / sigma2 /
`comb = -intz` / long-only / confirm0 / TP5% / SL0.75% / hold48h, no RSI,
trade only in the daily `ema_20_100_c3` **flat** regime.

| Variant | Trades | Net | PF | DD | Streak | 10x45d | Positive |
|---|---:|---:|---:|---:|---:|---:|---:|
| F1 all regimes | 224 | -15.57% | 0.91 | 30.5% | 15 | -1.61% | 3/10 |
| **F1 + flat** | **83** | **+16.72%** | **1.29** | **12.8%** | **12** | **+0.92%** | **4/10** |
| F1 + non-flat | 142 | -33.36% | 0.72 | 40.5% | 15 | -2.53% | 2/10 |
| **F1t3 + flat** | **86** | **+10.91%** | **1.19** | **12.8%** | **12** | **+0.78%** | **5/10** |

By year: F1 2025 +20.66% (54 trades), 2026 +1.62% (16); F1t3 2025 +10.15%
(57), 2026 **+3.42%** (16). F1t3 is better in 2026 and has more positive
blocks, but F1 has higher total net/PF. The flat filter is essential in both.
Combining with the live S1+RSI+short gives +28.58% (F1) or +22.77% (F1t3)
over two years, with 1 overlapping position. C++ is unchanged; research only.

## How much history should parameter selection use? (2-year test, 2026-11-19)

Walk-forward on the 805-day BTCUSDT 1s file, with the **same** 104 six-day
out-of-sample blocks for every training horizon (so the comparison is fair):

| H (days) | Mean net / 6d | 95% CI | Prof. folds | PF | Selected percentile |
|---:|---:|---|---:|---:|---:|
| 30 | -0.510% | [-0.839, -0.197] | 21.2% | 0.55 | 49.3 |
| 60 | -0.527% | [-0.955, -0.127] | 18.3% | 0.56 | 47.3 |
| 90 | -0.539% | [-0.874, -0.203] | 18.3% | 0.49 | 46.7 |
| 120 | -0.471% | [-0.879, -0.068] | 25.0% | 0.63 | 49.1 |
| 150 | -0.529% | [-0.918, -0.160] | 20.2% | 0.53 | 47.8 |
| 180 | -0.581% | [-0.973, -0.208] | 20.2% | 0.49 | 47.2 |

The live config on the same blocks: **-2.413%/fold**, PF 0.50. The median
config: -0.531%/fold. The selected config sits at the ~47-49th percentile
on test for every horizon: **selection has no skill from 1 to 6 months**.
At H=90 the same holds for other objectives: net -0.828%/47.6th pct,
PF -0.485%/47.6th, Sharpe -0.924%/44.2nd, top-5 ensemble -0.533%/47.8th.

The best ex-post fixed config over the whole OOS is pure-pz
(W120, sigma3, confirm0, intz0, TP5/SL1, hold24, vol>=0.8): +10.74% over
624 days (+0.103%/fold), 56 trades, PF 1.27, DD 8.3%. The median config loses
76%. The edge is thin and period-specific: the last 60 days give +19.2% for the
best fixed config and +12.5% for the live config (57% of all configs positive),
while 2026 YTD gives +26.5% best but -78.2% live and only 9% positive configs.

Regime matters more than volume. Best fixed parameters differ by 30-day trend
regime (bear/range/bull), selection is positive in bear at H=120-180 and
negative in bull at all H. Coarse regime-matched training (H=90) gives
-0.718%/fold for trend and -0.344%/fold for vol (percentile 47.2 / 50.9),
still close to random — regime labels are short-lived (median 2-7 days).

Conclusion: there is no optimal calendar window in 1-6 months; the 2-month
result is a favourable regime, not a good training length. Use a fixed baseline
and regime conditioning (persistent labels, 20-30 same-regime trades,
change-point reset, top-k ensemble). Details: `PFD_REPORT.txt` 4.23.

## Weekly adaptation v2 (3-month train, top-5, regime trigger)

`research_weekly_adaptation.py` tests a 90-day train / 7-day test, 52 weeks,
reduced grid (sigma x TP), min 20/30 train trades, top-5 ensemble, dwell
hysteresis and a regime-change trigger based on weekly vol/trend/autocorr/volume
z-scores.

Result: **no profitable adaptation**. All modes lose:
top1 -0.191%/week, top5 -0.206%/week, dwell2 -0.173%/week, regime-triggered
-0.188%/week. Only 3.8-5.8% of weeks are profitable. The min20/30 filter is so
strict that there are only 42 selection events in 52 weeks, and almost all are
after week 17; average selected configs per week 0.13-0.29. Regime changes were
detected (12/52), but switching did not help. Top-5 configs were nearly
identical (sigma3.5, TP2-5%). See `PFD_REPORT.txt` 4.18.

## Weekly rolling retraining (last ~400 days)

Hypothesis: every week, re-optimize on the previous 30 days and trade the next
week (52 weeks, train30/test7).

| Variant | Trades | Mean net/week | Profitable weeks | Zero-trade weeks | DD |
|---|---:|---:|---:|---:|---:|
| fixed current | 410 | -2.412% | 28.8% | 0 | 3.28% |
| weekly adaptive, min3 | 77 | -0.226% | 23.1% | 16 | 0.81% |
| weekly adaptive, min10 | 189 | -0.826% | 29.4% | 2 | 2.32% |

The hypothesis is **not supported**. Weekly retraining on a one-month window
overfits: selected configs often have only 3-18 train trades and do not work on
the next week. The min3 variant mostly stops trading; min10 is worse. Last 8
weeks: fixed current +0.756%, adaptive min3 -0.064%, min10 -0.193%.

Next ideas: longer training window (3-6 months), minimum 20-30 train trades,
parameter hysteresis, optimize only 1-2 parameters, or ensemble top-k configs.
Details: `PFD_REPORT.txt` 4.17.

## Last 3 months check (2026-08-15 ... 2026-11-14)

Current TP 2% / SL 0.5% on the last 90 days (train30/test10, 6 folds,
recency half-life 14 days):

- all 6 folds profitable (100%)
- mean net +2.201% per 10-day fold, median +1.247%
- 48 trades, win rate 47.1%, median Sharpe 0.387, median DD 1.640%
- last 3 folds: mean +1.308%, 100% profitable, 24 trades
- last fold (2026-11-04..11-13): 15 trades, win 33.3%, net +1.123%,
  PF 1.15, DD 2.538%

Comparison on the same window: C1 has higher mean (+3.034%) but only 13
trades; C2 has more trades (59) but lower median/PF and higher DD; C3 is worse
(50% profitable folds). The current variant remains the best balanced choice.
See `PFD_REPORT.txt` section 4.16.

## Recent-regime focus (last 180 days)

`recent_days: 180` + `recency_half_life_days: 30` focuses the search on the
last 6 months (train 60d, test 20d, 6 folds). The old live variant is still
unstable there: mean net -3.45%/20d, 50% profitable folds; only the last 3
folds are positive.

A 13,824-config grid found three recent-regime candidates:

| Config | Trades | Trades/mo | Mean net/20d | Median net | PF | Max losing streak | DD | Profitable folds |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| `config_recent_candidate.yaml` (C3) | 32 | ~8 | +1.544% | +1.456% | 1.41 | 2.0 | 1.16% | 83.3% |
| `config_recent_max_return.yaml` (C1) | 31 | ~8 | +2.487% | +2.846% | 2.91 | 2.5 | 1.50% | 66.7% |
| `config_recent_high_trades.yaml` (C2) | 114 | ~29 | +1.422% | +2.441% | 1.31 | 3.0 | 5.80% | 66.7% |

C3 is the best balance: pure `pz`, W120, sigma2.5, confirm1, vol>=0.8,
TP5%/SL2%/hold12h. It is a recent trend/drift capture (30/32 exits are
timeouts) and on the full 2 years it loses (mean -3.78%/45d, last 3 folds
positive). It must be treated as a regime-dependent strategy with periodic
re-optimization, not a universal edge. Details: `PFD_REPORT.txt` 4.15.

## 2-year validation (2024-09 ... 2026-11)

The 55M-row file (`research_on_data/data_loader/BTCUSDT/aggregate_1s.csv`)
shows that the old live variant W120/sigma3/intz1/TP2/SL0.5 is **not robust**:
560 test trades, mean net -16.13%/45-day fold, median -18.21%, only 20%
profitable folds. A 4,608-config search found no config with >=100 trades and
positive mean weighted expectancy.

A second exit-parameter refinement found a new candidate:

- `config_2y_candidate.yaml`: W=360, sigma=2.5, confirm=1, pure `pz`
  (`intz_weight=0`), vol filter off, TP=5%, SL=1%, hold=12h.
- 61 trades over 450 test days (~4.1/month), mean net +0.693%/fold,
  median +0.760%, mean weighted expectancy +0.107%/trade, median PF 1.18,
  median max losing streak 3.0, median DD 3.41%, 60% profitable folds.
- `config_2y_candidate_more_trades.yaml`: confirm=0, 73 trades (~5.1/month),
  mean net +0.122%/fold, median +0.796%, median PF 1.19, max losing streak 2.5.
- Adaptive TP on the old signal is still negative over 2 years (-14.5...-16.3%
  mean net/fold). It does not rescue a base without edge.

The new candidate is a paper/forward-test candidate, not a proven live
replacement. Details: `PFD_REPORT.txt` section 4.14.

## Data gaps

`max_gap_sec` (default 3600 in all configs) makes the research gap-aware:

- PFD components and volatility/autocorrelation regimes are reset at segments
  separated by gaps larger than `max_gap_sec`;
- the first W intervals after a gap are warmup again;
- a backtest position that reaches a data gap is closed at the last 1s close
  before the gap (reason `gap`);
- new entries after a gap are suppressed until warmup is complete.

On the 60-day file with a 31.7h gap (2026-11-11 -> 2026-11-12), the current
TP 2% / SL 0.5% variant gives 40 trades, mean net +1.036%, median +1.332%,
mean win 46.2%, 66.7% profitable folds, median Sharpe 0.514. Without gap
handling it would include one extra spurious post-gap trade (-0.82%) and show
mean +0.945%, median +1.110%, Sharpe 0.458. See `PFD_REPORT.txt` section 4.13.

## Re-optimization on the 51-day file (2026-11-06)

The expectancy grid was re-run with 8 rolling 6/6 folds (10,368 configs,
82,944 backtests, ~2m21s). The true per-fold train-selected walk-forward was
poor (mean net -0.345%/fold, 37.5% profitable folds), so the top-10 tables are
ex-post candidates, not a proven OOS edge.

- Current TP 2% / SL 0.5%: 28 trades, mean net +1.063%, median +1.221%,
  median Sharpe 0.486, 62.5% profitable folds.
- Best ex-post by mean: W=120, sigma=2.0, trend=360, intz_weight=0.5,
  TP 2% / SL 1.0%: mean +1.451%, median +0.805%, median Sharpe 0.274,
  DD 1.32%. More aggressive and less stable.
- Best ex-post by median expectancy: W=360, sigma=2.5, vol<=1.2,
  TP 1.5% / SL 1.0%: 34 trades, median net +1.004%, mean +0.344%,
  median Sharpe 0.554, but large losing folds.
- Adaptive TP on 51 days: T=0.95 gives mean +1.159%, median +1.858%,
  Sharpe 0.719 vs fixed TP2 +1.063% / 1.221% / 0.486, but the last two folds
  are unchanged (+0.027%) and the gain is still concentrated in old folds.

Conclusion: no variant that is both more robust and more profitable than the
current TP 2% / SL 0.5% has appeared. Candidate A and adaptive TP T=0.95-1.0
are forward-test candidates, not replacements. Details: `PFD_REPORT.txt`
section 4.12 and `output/research/reopt51/`.

## Regime-filter test results (original comb, intz_weight = 1.0)

A separate 5-fold rolling run on the 35-day file tested 62,208 configurations
with trend-strength, autocorrelation and volatility filters (311,040
backtests, ~9 min). The baseline without regime filters had **zero**
configurations with >=10 test trades and positive mean net PnL.

The volatility filter was the only one that helped systematically:

- `vol_window=720` (12h at 60s), `vol_ratio=0.8..1.2` selects normal-volatility
  periods.
- Best balanced config: `interval=60s, W=120, sigma=3.0, direction=both,
  TP=1%, SL=0.5%, hold=4h` -> 23 test trades, mean win rate 60.8%,
  mean net PnL +0.321%/fold, 80% profitable folds, median Sharpe 0.14.
  It is saved in `config_regime.yaml`.
- Best by median test Sharpe (`vol_ratio_min=0.8`, no upper cap,
  TP=1%, SL=0.75%): 29 trades, median Sharpe 0.23, mean net PnL +0.10%,
  60% profitable folds.
- Autocorrelation (`follow` or `fade`) and pure trend-strength filters did not
  produce a positive configuration with >=20 trades in this sample.

This is an improvement over the no-filter baseline, but it is still a modest
and regime-dependent edge, not a reliable 70% accuracy.

## Accuracy findings (35-day file, Sep–Oct 2026)

Directional accuracy was measured on forward returns (before TP/SL path) and
with the event-driven backtest.

- The default `comb = pz - intz` has only ~50–60% directional accuracy at
  1–4h horizons over the whole sample.
- `pz` alone (`intz_weight: 0`) is better for longer horizons: at
  `interval=60s, W=360`, 4h horizon, extreme `pz` + aligned EMA filter gives
  ~73–76% directional accuracy and positive return after 0.32% round-trip
  costs — **but only in trending regimes**.
- Those signals cluster in the two strong trend blocks of the sample. In the
  three middle weeks (range/reversal) the same rule gives 0–30% accuracy.
  Therefore 70% is not robust on this file; it is regime-dependent.
- In the walk-forward test, the best configs with at least 20 test trades have
  median test Sharpe ~0.2–0.6, median win rate ~50–60%, and are still fragile.
  Configs that show 70–78% win rate have only 7–11 test trades, which is not
  statistically meaningful.

Recommendations before trusting a 70% target:

1. Collect more history covering several trend/range/reversal regimes.
2. Prefer pure `pz` (`intz_weight = 0`) or a smaller `intz_weight` for 4–6h
   horizons; the `intz` term is mostly a short-horizon flow-exhaustion signal.
3. Use a regime filter (trend strength / autocorrelation / volatility) and
   report accuracy per regime, not only pooled.
4. Consider time exits at 4–6h with wider stops; 0.5–1% TP with 0.16% per-side
   cost needs either >70% accuracy (symmetric TP/SL) or a favourable TP/SL
   ratio.
5. Validate on out-of-sample data collected after the parameter search.

## Tests / sanity checks

There is no standalone test suite, but the following were checked manually:

- Python PFD components match a direct naive implementation of the C++ loops.
- C++ was synchronized with this reference on 2026-11-08: `publicTrade.ts`,
  last-second VWAP, fixed UTC intervals, previous-W flow and pandas-compatible
  volatility warmup. Synthetic (1300 minutes) and real-data replay (first
  200,000 1s bars) matched all PFD fields and signals within Logger precision.
- The NumPy backtester matches a row-by-row reference implementation on
  synthetic data (TP/SL/timeout, conservative same-bar rule, long/short PnL).
- Short PnL now uses the correct sign.

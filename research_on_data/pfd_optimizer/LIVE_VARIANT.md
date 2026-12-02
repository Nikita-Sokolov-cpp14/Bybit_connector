# LIVE_VARIANT — текущий live: S1 short + F1t3 flat

Дата: 2026-12-01
Статус: две PFD-конфигурации, выбор по дневному режиму `ema_20_100_c3`.
Синхронизировано с C++ (`PfdConfig` + два экземпляра `PriceFlowDivergence`).

> История: C1 (2026-11-25) -> S1 short (2026-11-27) -> S1 short + F1t3 flat
> (2026-12-01).

---

## 0. Конфигурации по режимам

| Параметр | S1_SHORT | F1T3_FLAT |
|---|---|---|
| Режим | `short` | `flat` |
| Направление | short | long |
| Окно W | 60 | 360 |
| Веса | pz=1, intz=1 | pz=0, intz=1 |
| Порог sigma | 2.0 | 2.0 |
| Confirm | 1 | 0 |
| RSI | 15m, 14, `< 50` | нет |
| Trend/vol | выкл. | выкл. |
| TP / SL / hold | 3% / 0.75% / 48ч | 3% / 0.75% / 48ч |

Общее:

| Параметр | Значение |
|---|---|
| Инструмент | BTCUSDT linear (Bybit) |
| Интервал | 300 секунд (5m, UTC) |
| Цена | VWAP последней секунды |
| Warmup режима | 60 дней (seed при старте) |
| Warmup RSI | 15 баров 15m (~3.75ч) |
| Seed режима | `resources/regime_daily.csv` |
| Позиция | одна одновременно |
| Плечо / объём | 50x / 0.01 BTC |
| Издержки research | 16 bps/сторона |
| Funding | не учитывается |

В `long` и `rebound` режимах не торгуем.

Файлы live-настроек:

- `trading_strategy/settings.h` — `S1_SHORT`, `F1T3_FLAT`
- `trading_strategy/indicators/price_flow_divergence/pfd_config.h`
- `trading_strategy/indicators/price_flow_divergence/price_flow_divergence.{h,cpp}`
- `trading_strategy/indicators/price_flow_divergence/rsi14.h`
- `trading_strategy/indicators/price_flow_divergence/regime_ema.h`
- `trading_strategy/imbalance_and_large/imbalance_and_large.cpp` — выбор конфигурации
- `trading_strategy/trade_manager/trade_manager.cpp` — direction/exits

---

## 1. Базовый индикатор

1s-сделки агрегируются в 5-минутные интервалы:

```
flow  = (buyAcc - sellAcc) / (buyAcc + sellAcc)
price = VWAP последней секунды интервала
```

Для `i >= W`:

```
tr     = price[i] / price[i-W] - 1
sigPx  = std(interval returns, ddof=1) * sqrt(W)
intz   = mean(flow[i-W:i]) * sqrt(W) / std(flow[i-W:i])
pz     = tr / sigPx
comb   = pz_weight*pz - intz_weight*intz
```

S1: `W=60`, `pz_weight=1`, `intz_weight=1`, `comb = pz + intz`.

Сигнал:

```
comb >= +2.0  -> Buy
comb <= -2.0  -> Sell
```

Confirm=1: предыдущий сырой сигнал должен совпадать.
`direction=short`: Buy отбрасывается конфигурацией, остаются только Sell.
(Глобального `shortOnly` больше нет — direction задаётся в PfdConfig.)

---

## 2. RSI(14) на 15m

Вход разрешён, только если RSI(14) на последнем **закрытом** 15m-баре
строго меньше 50.

### 2.1. Формула

```
delta = close[i] - close[i-1]
gain  = max(delta, 0)
loss  = max(-delta, 0)

avg_gain[1] = gain[1]      # seed от первого delta
avg_loss[1] = loss[1]
avg_gain[i] = avg_gain[i-1] + (gain[i] - avg_gain[i-1]) / 14
avg_loss[i] = avg_loss[i-1] + (loss[i] - avg_loss[i-1]) / 14

rsi = 100 - 100 / (1 + avg_gain/avg_loss)
```

Если `avg_loss == 0`: RSI=100 при `avg_gain>0`, иначе 50.
Готовность — после 14 delta (15 баров 15m).

### 2.2. Бары и выравнивание

- 15m-бар: `bar_start = (ts / 900000) * 900000`;
- close — цена закрытия последнего 5m-интервала в бине;
- используется последний бар с `bar_close <= signal_ts`;
- текущий незакрытый бар не используется;
- пока RSI не готов — вход запрещён.

В C++ RSI обновляется на каждом закрытии 15m-бара, сигнал читает
готовое значение. Валидация: unit-vector из `research_on_data/rsi`
совпал с точностью ~4e-11.

---

## 3. Режим ema_20_100_c3

Торгуем только когда действующий режим — `short`. В `long`, `flat`,
`rebound` сигналы игнорируются.

### 3.1. Дневные признаки

Дневные UTC-бары из 1s/5m данных:

```
ema20  = ewm(close, span=20,  adjust=False)
ema100 = ewm(close, span=100, adjust=False)
slope  = (ema100[t] - ema100[t-10]) / close[t]
ret20  = close[t] / close[t-20] - 1
ll20   = min(low[t-19..t])                  # min_periods=5
atr14  = mean(high-low, 14) / close[t]      # min_periods=5
reb20  = close[t] / ll20[t] - 1
rebAtr = reb20 / atr14
```

### 3.2. Условия

```
long  = close > ema100 and ema20 > ema100 and slope > 0 and ret20 > +0.04
short = close < ema100 and ema20 < ema100 and slope < 0 and ret20 < -0.04
reb   = rebAtr > 2.0 or close > ema20
```

### 3.3. Автомат

Состояния `flat/long/short/rebound`, `confirm=3`, `min_dwell=5`.
`short` липкий: держится, пока не появится `long` или `rebound`.
Метка `regime[t]` — состояние на закрытии `t-1`, известна в 00:00 UTC.

### 3.4. Warmup и seed

- Первые **60 дней** — warmup: `regime_close=flat`, `regime=flat`.
- Без seed live не торгует 60 дней.
- В `resources/regime_daily.csv` лежат завершённые дневные бары
  (2024-09-01 … последняя дата, обновляется скриптом). При старте C++
  загружает их, поэтому режим известен сразу.
- Обновление файла: `python3 resources/update_regime_daily.py`.
  Скрипт проверяет свежесть/дыры, догружает дни с Bybit kline API,
  при недоступности биржи берёт 1s-бары из `log_files/aggregated_1s.csv`,
  а если данных нет нигде — печатает ERROR.
- Текущий незавершённый день добавляется/обновляется из лога. C++ при
  старте: (а) строит режим по завершённым дням до вчера, (б) берёт
  сегодняшнюю partial-строку как начало дневного OHLC и далее дополняет
  её live-интервалами. Поэтому ждать 00:00 UTC не нужно, если скрипт
  запущен перед стартом бота.
- Если `regime_daily.csv` отсутствует/нечитаем или содержит <61
  завершённого дня, C++ завершает работу с FATAL-ошибкой (не торгует
  вслепую).
- Файл должен содержать все завершённые дни до вчера включительно.
  Если бот перезапускается позже, seed нужно обновить/дописать.
- Если старт не в 00:00 UTC, первый день будет неполным; для точного
  режима нужен seed и старт в 00:00 UTC (или догрузка OHLC текущего дня).

Валидация: C++ `RegimeEma` совпал с `reference_daily.csv` на всех
816 переходах (0 расхождений).

---

## 4. Проверка на 2 годах

Фиксированный S1 + RSI + short-режим, 805 дней, fee 16 bps:

| Вариант | Сделок | Net | PF | DD | Серия | 10×45д mean | Плюсовых |
|---|---:|---:|---:|---:|---:|---:|---:|
| S1 | 358 | −77.04% | 0.726 | 88.2% | 13 | −1.65% | 3/10 |
| S1 + RSI<50 15m | 313 | −46.95% | 0.802 | 60.8% | 13 | +0.16% | 5/10 |
| **S1 + RSI + short-режим** | **52** | **+11.86%** | **1.326** | **8.0%** | **5** | **+1.67%** | **5/10** |

То есть RSI сокращает убыток, а режимный фильтр убирает большую часть
плохих периодов. Итог на 2 годах — небольшой плюс при 52 сделках
(~2.2 сделки/мес). Это первый вариант, который на 2 годах положителен.

Оговорки:

- S1 выбирался на коротких short-окнах из этой же истории; полностью
  независимого holdout нет.
- 52 сделки — мало; +11.86% нельзя считать устойчивым edge.
- Funding и проскальзывание сверх 16 bps не учтены.

На 9 чужих short-окнах из `S1_rsi15_params.yaml`:
S1 без фильтра 50 сделок +5.74%, S1+RSI 43 сделки +13.23%,
PF 1.48, DD 6.95%.

### 4.1. F1t3 (flat, long)

Фиксированный F1t3: W360, pz=0/intz=1, confirm=0, long, TP3/SL0.75/48ч,
без RSI, только `flat`.

| Вариант | Сделок | Net | PF | DD | Серия | 10×45д mean | Плюсовых |
|---|---:|---:|---:|---:|---:|---:|---:|
| F1 все режимы (TP5) | 224 | −15.57% | 0.911 | 30.53% | 15 | −1.61% | 3/10 |
| F1 + flat (TP5) | 83 | +16.72% | 1.294 | 12.84% | 12 | +0.92% | 4/10 |
| **F1t3 + flat (TP3)** | **86** | **+10.91%** | **1.190** | **12.84%** | **12** | **+0.78%** | **5/10** |

По годам F1t3: 2025 +10.15% (57 сделок), 2026 +3.42% (16 сделок).
F1 TP5: 2025 +20.66%, 2026 +1.62%. То есть F1t3 ровнее в 2026,
F1 TP5 выше за 2 года.

Совмещение S1 short + F1t3 flat: 138 сделок, сумма +22.77%, PF 1.243,
DD 12.84%, 1 пересечение позиций (не точный портфельный расчет).
С F1 TP5: +28.58%, PF1.307.

---

## 5. C++: что реализовано

- `PfdConfig` (`pfd_config.h`) — полный набор параметров одной конфигурации,
  включая direction, RSI, regime gate, TP/SL/hold.
- `settings.h`: два экземпляра — `S1_SHORT` и `F1T3_FLAT`.
- `Rsi14`: точная рекурсия RSI(14), seed от первого delta, period из config.
- `RegimeEma`: дневные EMA20/100, условия, автомат, warmup 60, seed CSV.
- `PriceFlowDivergence` принимает `PfdConfig`:
  - свой W, веса, confirm, direction, RSI, regime gate;
  - RSI обновляется на закрытии 15m (каждый 3-й 5m бар);
  - дневной OHLC агрегируется из цен сделок, режим — на границе UTC-дня;
  - в `checkSignal` вход блокируется по direction/RSI/режиму.
- `ImbalanceAndLarge` держит два индикатора (`shortPfd_`, `flatPfd_`):
  - short-режим -> сигнал S1;
  - flat-режим -> сигнал F1t3;
  - long/rebound -> сигналов нет.
- `TradeManager::makeTrade(price, side, config)`:
  - проверяет direction конфигурации;
  - берет TP/SL/hold из конфигурации.

RSI и режим — только входные фильтры: открытая позиция не закрывается
при смене режима/RSI. Сборка `connector` проходит.

---

## 6. Открытые вопросы

1. Seed `regime_daily.csv` нужно обновлять ежедневно; иначе после
   перезапуска пропущенные дни исказят автомат.
2. Старт не в 00:00 UTC даёт неполный первый дневной бар.
3. 52 сделки на 2 годах — мало для статистической уверенности.
4. RSI/режим проверены на исторических данных; нужен forward/demo.
5. C++ не реализует autocorr/reversal/close/vol1h/volspike — текущий
   live их не использует.

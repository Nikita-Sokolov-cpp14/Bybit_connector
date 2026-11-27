# LIVE_VARIANT — текущий live-вариант PFD (C1)

Дата: 2026-11-25
Статус: live-конфигурация C1 из `C1_params.yaml`; синхронизирована с C++.

> Предыдущий live (TP2/SL0.5 + vol24<=45%) заменён на C1 2026-11-25.
> История исследований сохранена в `PFD_REPORT.txt`; этот файл описывает
> только текущий live.

---

## 0. Краткая карточка C1

| Параметр | Значение |
|---|---|
| Инструмент | BTCUSDT linear (Bybit) |
| Интервал сигнала | 60 секунд (фиксированные UTC-бакеты) |
| Окно индикатора W | 180 интервалов = 3 часа |
| Цена интервала | VWAP последней секунды |
| Формула score | `comb = pz_weight*pz - intz_weight*intz` |
| Веса | `pz_weight = 0`, `intz_weight = 1` → `comb = -intz` |
| Порог входа | `sigma = 2.0` |
| Подтверждение | `confirm_intervals = 0` |
| Направление | **short only** |
| Мастер-флаг | `shortOnly = true` |
| Trend-фильтр | EMA 180, режим `against` |
| Сила trend-фильтра | `trend_strength_min = 0` |
| Фильтр vol_ratio | окно 180, `sigPx / median >= 0.7`, верхняя граница off |
| vol24 / vol1h / volspike | выключены |
| Take profit | 1.5% |
| Stop loss | 0.75% |
| Максимальное удержание | 36 часов |
| Trailing stop | нет |
| Выход по противоположному сигналу | нет |
| Позиция | одна одновременно |
| Плечо | 50x |
| Объём | 0.01 BTC (TODO в коде: пока для BTC) |
| Издержки в research | 16 bps на сторону |
| Funding | не учитывается |

Файлы live-настроек:

- `trading_strategy/settings.h` — числовые параметры;
- `trading_strategy/indicators/price_flow_divergence/` — индикатор и фильтры;
- `trading_strategy/imbalance_and_large/imbalance_and_large.cpp` — вызов сигнала;
- `trading_strategy/trade_manager/` — исполнение, TP/SL, timeout.

---

## 1. Базовый индикатор

PFD сравнивает движение цены за окно W с нормированным потоком за то же окно.

### 1.1. Агрегация 1s -> 60s

```
buyAcc  = sum(buy_vol)
sellAcc = sum(sell_vol)
flow    = (buyAcc - sellAcc) / (buyAcc + sellAcc), если сумма > eps, иначе 0
price   = VWAP последней доступной секунды интервала
```

Интервалы — фиксированные UTC-бакеты; пустые интервалы не создаются.

### 1.2. Компоненты

Для `i >= W`:

```
tr     = price[i] / price[i-W] - 1
rets   = price[j] / price[j-1] - 1,  j = i-W+1 .. i
sigPx  = std(rets, ddof=1) * sqrt(W)

flowWindow = flow[i-W : i]          # W значений, текущий исключён
meanFlow   = mean(flowWindow)
stdFlow    = std(flowWindow, ddof=1)

pz   = tr / sigPx
intz = meanFlow * sqrt(W) / stdFlow
comb = pz_weight * pz - intz_weight * intz
```

C1: `pz_weight = 0`, `intz_weight = 1`, поэтому `comb = -intz`.

### 1.3. Сигнал

```
comb >= +sigma  -> Buy
comb <= -sigma  -> Sell
иначе           -> Neutral
```

Для C1:

- `comb = -intz`;
- Buy при `intz <= -2.0`;
- Sell при `intz >= +2.0`;
- `direction = short` → Buy отбрасывается, остаются только Sell.

Смысл C1: шортить сильный агрессивный поток покупок, когда цена выше
3-часовой EMA (контр-трендовый faded flow).

---

## 2. Фильтры C1

### 2.1. Confirm = 0

Подтверждение предыдущим интервалом не требуется.

### 2.2. Trend EMA 180, режим against

```
ema = EMA(price, span=180)
```

`against`:

- Buy разрешён, если `price <= ema`;
- Sell разрешён, если `price >= ema`.

C1 торгует только Sell, поэтому вход разрешён только когда цена выше EMA180.
`trend_strength_min = 0`, дополнительного удаления от EMA не требуется.

### 2.3. Volatility ratio

```
medianSigPx = median(sigPx, window=180)
volRatio    = sigPx / medianSigPx
вход разрешён, если volRatio >= 0.7
```

Верхняя граница отключена (`1e9`). Пока окно 180 не заполнено, входы запрещены.

### 2.4. vol24 / vol1h / volspike

В C1 выключены (`max = 0`). Код и параметры остаются в индикаторе, но
на текущий live не влияют.

### 2.5. Direction = short / shortOnly

После всех фильтров Buy-сигналы отбрасываются. Sell остаётся.

Дополнительно в `settings.h` есть мастер-флаг `shortOnly = true`:
он блокирует Buy уже на уровне `TradeManager::makeTrade` и
`ImbalanceAndLarge`, даже если сигнал каким-то образом прошёл индикатор.

---

## 3. Исполнение в C++

1. На новом сигнале стратегия вызывает `makeTrade`.
2. Вход — лимитный ордер у лучшей цены с минимальным отступом,
   с округлением к tick size.
3. Если лимит не исполнен за 5 секунд, он отменяется; рыночного
   fallback для входа нет.
4. TP/SL проверяются по mid price примерно каждые 20 мс.
5. Выход — TP 1.5%, SL 0.75% или timeout 36 часов.
6. Закрытие — лимит, при неисполнении за 5 секунд — market.
7. Повторный same-side сигнал перезапускает таймер удержания.
8. Противоположный сигнал позицию не закрывает.
9. `shortOnly = true`: `TradeManager::makeTrade` отклоняет `Side_Buy`;
   `ImbalanceAndLarge` не вызывает открытие long.

При плече 50x и объёме 0.01 BTC (около $640 notional при цене 64k):

- TP 1.5% ≈ $9.6 ≈ 75% маржи;
- SL 0.75% ≈ $4.8 ≈ 37.5% маржи.

---

## 4. Как получен C1

Источник: `C1_params.yaml`.

### 4.1. Данные и проверка автора

- датасет: `data/BTCUSDT_short_new/aggregate_1s.csv`;
- период: 2026-10-04 … 2026-11-24;
- fee 16 bps на сторону, conservative intrabar;
- walk-forward: rolling, train 20 дней, test 8 дней, 4 фолда;
- 40 сделок, time in position 35.9%;
- median net 4.85% на фолд, total 17.7% (сумма fold means);
- PF 2.50, max DD 1.61%, прибыльных фолдов 100%;
- fold totals: 15.2 / 15.9 / 17.7 / 14.9%.

### 4.2. Оговорка автора

C1 выбирался с использованием метрик test-окна. Честный walk-forward
перевыбор параметров на train даёт примерно 3–6% за те же 32 дня.
Поэтому 15–18% — верхняя граница, а не гарантия.

### 4.3. Воспроизведение на исходном файле

Файл: `data_loader/BTCUSDT_short_new/aggregate_1s.csv`
3 279 940 строк, 2026-10-04 … 2026-11-24, 52 дня, разрывов > 1ч нет.

C1, walk-forward 20/8, 4 фолда:

```
fold 1:  9 сделок, +4.54%, PF 2.79, DD 1.07%
fold 2:  9 сделок, +2.01%, PF 1.59, DD 2.14%
fold 3: 12 сделок, +5.16%, PF 2.21, DD 2.14%
fold 4: 10 сделок, +6.03%, PF 3.71, DD 1.07%
-----------------------------------------------
total +17.744%, 40 сделок, 4/4 прибыльных
median net 4.85%/фолд, median PF 2.496, median DD 1.605%
```

Это точное совпадение с `C1_params.yaml`: 40 сделок, median 4.85%,
total 17.7%, PF 2.50, DD 1.61%, 100% фолдов.

Полное 52-дневное окно (fixed, без walk-forward):

```
54 сделки, win 57.4%, net +12.137%, PF 1.51,
DD 5.76%, max 5 убытков подряд
TP/SL/timeout: 30 / 22 / 2
last14 +9.88% (16 сделок), last7 +4.83% (6 сделок)
```

То есть на исходном файле C1 действительно прибылен и в полном окне,
не только в тестовых фолдах. Все 40 сделок — short.

Проверка эффекта short-only (те же параметры, меняется только direction):

| Датасет | short | both | long |
|---|---:|---:|---:|
| исходный файл, full 52д | **+12.14%** | −27.40% | −43.22% |
| 2 года, mean net / 45д | **−15.33%** | −22.90% | −19.28% |

То есть short-only заметно лучше и на исходном файле, и на 2 годах,
но на 2 годах стратегия всё равно убыточна.

### 4.4. Проверка на другом 63-дневном файле

Тот же C1 на `aggregated_1s.csv` (2026-09-17 … 2026-11-18, другой фид):

```
4 фолда 20/8: +5.05 / -6.14 / +4.94 / -2.06%,
              total +1.80%, 34 сделки, 2/4 прибыльных
полное 61-дневное окно: -6.46%, 62 сделки, PF 0.82, DD 11.55%
2026-10-04 … 11-18: +2.84%, 47 сделок, PF 1.12
```

На исходном фиде за тот же период 2026-10-04 … 11-18 C1 даёт +7.31%
(48 сделок, PF 1.32, DD 5.76%). Разница между файлами — фид/агрегация,
а не параметры. Это важная оговорка: результат C1 чувствителен к данным.

2 года (805 дней, 10 блоков по 45 дней):

```
1019 сделок, net -267.1%, PF 0.609, max DD 278.8%
mean net / 45д  -15.33%
median net / 45д -16.55%
прибыльных 45д-блоков 1/10
```

Вывод: C1 — узкая режимная стратегия. На своём коротком окне она выглядит
сильно, но на 63 днях и 2 годах прибыльность не подтверждается.
Это надо учитывать при оценке live.

---

## 5. Проверки и метрики

### 5.1. Исходный файл C1 (52 дня)

- 4 фолда 20/8: +17.74%, 40 сделок, 4/4 прибыльных;
- полное 52-дневное окно: +12.14%, 54 сделки, PF 1.51, DD 5.76%;
- последние 14 дней: +9.88%, последние 7: +4.83%.

### 5.2. Другой 63-дневный файл

- 4 фолда 20/8: +1.80%, 34 сделки, 2/4 прибыльных;
- полное 61-дневное окно: -6.46%, 62 сделки, PF 0.82, DD 11.55%;
- 2026-10-04 … 11-18: +2.84%.

### 5.3. 2 года

См. 4.4: mean -15.33%/45д, 1/10 прибыльных блоков.

### 5.4. Ограничения

- C1 короткий: только short;
- зависит от режима сильного потока покупок и цены выше EMA;
- на 2 годах убыточен;
- тест на отдельном holdout ещё не проводился.

---

## 6. Vol-фильтры: исследование (в C1 выключены)

Ранее исследовались `vol24`, `vol1h`, `volspike`. На 63 днях и
13-месячном 1m proxy они улучшали риск-профиль, и vol24<=45% даже
включался в live с 2026-11-20. В C1 все три выключены.

Кратко:

- `vol24 <= 45%` убирал ноябрьские убытки, но сокращал торговлю;
- `vol1h <= 70%` и `volspike <= 2.0` давали меньший вклад;
- C1 использует другой сигнал (short flow fade), поэтому старые
  выводы к нему напрямую не применялись.

Полная история — `PFD_REPORT.txt` 4.21–4.25.

---

## 7. Файлы

Live:

```
trading_strategy/settings.h
trading_strategy/indicators/price_flow_divergence/price_flow_divergence.{h,cpp}
trading_strategy/imbalance_and_large/imbalance_and_large.cpp
trading_strategy/trade_manager/{trade_manager,trade}.{h,cpp}
```

Research:

```
C1_params.yaml                              # исходные параметры C1
config_expectancy_best.yaml                 # текущий live-конфиг
output/research/c1_source/                  # прогон C1 на исходном файле
PFD_MODEL.md                                # модель и каталог параметров
PFD_REPORT.txt                              # 4.26 — решение по C1
LIVE_VARIANT.md                             # этот файл
```

---

## 8. Открытые вопросы

1. C1 выбран на коротком окне и с использованием test-метрик; нужен
   независимый holdout/forward-тест.
2. На 2 годах C1 убыточен; нужен режимный фильтр или отдельная
   модель для неблагоприятных режимов.
3. C++ не реализует autocorr-фильтр, `signal_mode=reversal`,
   `price_source=close`, `vol1h`, `volspike` — для C1 они не нужны,
   но при будущих конфигах потребуют реализации.
4. Повторный same-side сигнал продлевает удержание; в бэктесте
   `max_hold` фиксирован. Это известное расхождение.

---

## 9. Аудит: live C1 vs сетка подбора

| Live (settings.h) | Параметр сетки | Статус |
|---|---|---|
| `pfdIntervalStep = 60s` | `interval_sec` | варьируется |
| `pfdWindowSize = 180` | `window_size` | варьируется |
| цена = VWAP последней секунды | `price_source` | варьируется |
| `pfdSigma = 2.0` | `sigma` | варьируется |
| `pfdPzWeight = 0.0` | `pz_weight` | варьируется |
| `pfdIntzWeight = 1.0` | `intz_weight` | варьируется |
| `pfdConfirmIntervals = 0` | `confirm_intervals` | варьируется |
| `PfdDirection::Short` | `direction` | варьируется |
| `shortOnly = true` | — (мастер-флаг) | фиксировано |
| `pfdTrendEmaSpan = 180` | `trend_ema_span` | варьируется |
| `PfdTrendMode::Against` | `trend_filter_mode` | варьируется |
| `pfdTrendStrengthMin = 0` | `trend_strength_min` | варьируется |
| `pfdVolWindowSize = 180` | `vol_window` | варьируется |
| `pfdVolRatioMin = 0.7` | `vol_ratio_min` | варьируется |
| `pfdVolRatioMax = 1e9` | `vol_ratio_max` | варьируется |
| `pfdVol24Max = 0` | `vol24_max` | варьируется (off) |
| `pfdVol1hMax` (нет) | `vol1h_max` | только research |
| `pfdVolspikeMax` (нет) | `volspike_max` | только research |
| `coefTakeProfit = 1.5%` | `take_profit` | варьируется |
| `coefStopLoss = 0.75%` | `stop_loss` | варьируется |
| `tradeTimeOut = 36h` | `max_hold_sec` | варьируется |
| `pfdVol24WindowSize/MinPeriods` | — | фиксировано |
| `leverage`, `defaultQty` | — | размер позиции |
| `spaceToLimitPrice`, wait 5s | — | исполнение |

C++ покрывает все параметры C1. Для параметров, которых нет в C1
(autocorr, reversal, close-price, vol1h, volspike), реализации в C++
нет — это не ошибки текущего live, а границы модели.

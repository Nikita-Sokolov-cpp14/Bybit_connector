# PFD — модель индикатора и параметров

Спецификация модели Price-Flow Divergence (PFD): входные данные, формулы,
правила сигнала, фильтры, модель сделки и полный каталог параметров.

В документе **намеренно нет оптимальных или рекомендованных значений**.
Все числа — только домены, ограничения и определения. Конкретные значения
задаются конфигом поиска или настройками live-сборки.

---

## 1. Назначение

PFD сравнивает, насколько сильно цена ушла за окно `W` с тем, какой
нормированный поток покупок/продаж был за это же окно.

Базовая идея:

```
comb = pz - intz
```

- `pz` — нормированный моментум цены за окно `W`;
- `intz` — t-статистика среднего потока за окно `W`.

Дальше `comb` сравнивается с порогом `sigma` и превращается в `Buy` / `Sell` /
`Neutral`. Опциональные фильтры могут запретить вход, не меняя расчёт самого
индикатора.

---

## 2. Входные данные

Ожидается таблица 1-секундных баров, отсортированная по времени:

| Колонка | Тип | Смысл |
|---|---|---|
| `ts` | int64 | UTC-время начала секунды, мс |
| `open` | float | цена открытия секунды |
| `high` | float | максимум секунды |
| `low` | float | минимум секунды |
| `close` | float | цена закрытия секунды |
| `buy_vol` | float | объём агрессивных покупок |
| `sell_vol` | float | объём агрессивных продаж |
| `trade_count` | int | число сделок |
| `vwap` | float | VWAP секунды |

Требования:

- `ts` уникален и монотонно возрастает;
- пропуски данных допускаются;
- пустые секунды не заполняются искусственно.

---

## 3. Агрегация в интервалы

Параметр: `interval_sec = I`.

Каждый 1s-бар относится к фиксированному UTC-бакету:

```
bucket(ts) = floor(ts / I) * I
```

Для каждого непустого бакета считаются:

```
buyAcc  = sum(buy_vol)
sellAcc = sum(sell_vol)
flow    = (buyAcc - sellAcc) / (buyAcc + sellAcc),  если buyAcc+sellAcc > eps
          0,                                        иначе

price   = vwap последней доступной секунды интервала   (price_source = vwap)
          или close последней секунды                  (price_source = close)

high    = max(high) внутри интервала
low     = min(low) внутри интервала
```

Пустые интервалы не создаются: следующий интервал — это следующий бакет,
в котором была хотя бы одна секунда данных.

---

## 4. Компоненты PFD

Обозначения:

- `p[i]` — цена интервала `i`;
- `flow[i]` — нормированный поток интервала `i`;
- `W` — окно в интервалах (`window_size`);
- `eps` — малое положительное число для защиты от деления на ноль.

Для `i >= W`:

### 4.1. Моментум цены

```
tr[i] = p[i] / p[i-W] - 1
```

### 4.2. Волатильность цены

```
r[j]   = p[j] / p[j-1] - 1,   j = i-W+1 .. i
sigPx[i] = std(r, ddof=1) * sqrt(W)
```

Используется выборочное СКО (`ddof=1`).

### 4.3. Статистика потока

Берутся `W` предыдущих значений потока, **без текущего интервала**:

```
flowWindow = flow[i-W : i]
meanFlow   = mean(flowWindow)
stdFlow    = std(flowWindow, ddof=1)
intz[i]    = meanFlow * sqrt(W) / stdFlow
```

### 4.4. Нормировки

```
pz[i]   = tr[i] / sigPx[i]
comb[i] = pz_weight * pz[i] - intz_weight * intz[i]
```

Частные случаи:

```
intz_weight = 0  -> comb = pz          (чистый моментум цены)
pz_weight   = 0  -> comb = -intz       (чистый поток)
```

Защита:

```
если sigPx < eps или stdFlow < eps:
    pz, intz, comb не определены -> сигнал Neutral
```

---

## 5. Базовый сигнал

Параметры: `sigma`, `signal_mode`, `direction`, `confirm_intervals`.

### 5.1. Порог

```
raw[i] = +1,  если comb[i] >= +sigma
         -1,  если comb[i] <= -sigma
          0,  иначе
```

### 5.2. Интерпретация

```
signal_mode = momentum  -> raw остаётся как есть
signal_mode = reversal  -> raw = -raw
```

`momentum`: цена обгоняет поток -> Buy, цена отстаёт -> Sell.

### 5.3. Подтверждение

`confirm_intervals = N`:

```
сигнал подтверждён, если N предыдущих сырых сигналов
совпадают с текущим.
N = 0 -> подтверждение не требуется.
```

Подтверждение применяется к `raw` до остальных фильтров.

### 5.4. Направление

```
direction = both   -> разрешены +1 и -1
direction = long   -> только +1
direction = short  -> только -1
```

---

## 6. Фильтры входа

Все фильтры ниже только **запрещают новые входы**. Они не меняют
`pz/intz/comb` и не закрывают уже открытую позицию.

### 6.1. Trend EMA

Параметры: `trend_ema_span`, `trend_filter_mode`, `trend_strength_min`.

```
ema[i] = EMA(price, span)[i]
```

Режимы:

```
aligned:  Buy разрешён, если price > ema
          Sell разрешён, если price < ema
against:  Buy разрешён, если price < ema
          Sell разрешён, если price > ema
```

Если `trend_strength_min = m > 0`, дополнительно требуется удаление цены
от EMA:

```
aligned:  Buy:  price >= ema * (1 + m)
          Sell: price <= ema * (1 - m)
against:  Buy:  price <= ema * (1 - m)
          Sell: price >= ema * (1 + m)
```

`span = 0` — фильтр выключен.

### 6.2. Autocorrelation

Параметры: `autocorr_window`, `autocorr_mode`, `autocorr_threshold`.

Считается lag-1 автокорреляция доходностей интервалов на окне
`autocorr_window`.

```
follow:  вход разрешён, если autocorr >= +threshold
fade:    вход разрешён, если autocorr <= -threshold;
         знак сигнала инвертируется
```

`window = 0` — фильтр выключен.

### 6.3. Volatility ratio (sigPx / median)

Параметры: `vol_window`, `vol_ratio_min`, `vol_ratio_max`.

```
medianSigPx[i] = median(sigPx[i-vol_window+1 .. i])
volRatio[i]    = sigPx[i] / medianSigPx[i]

вход разрешён, если vol_ratio_min <= volRatio <= vol_ratio_max
```

Пока окно медианы не заполнено, входы запрещены.
`vol_window = 0` — фильтр выключен.

### 6.4. Realized volatility за 24 часа: vol24

Параметры: `vol24_window`, `vol24_min_periods`, `vol24_max`.

Окно по умолчанию соответствует 24 часам:

```
vol24_window = 24 * 3600 / I
```

Лог-доходности цены интервалов:

```
lr[j] = log(p[j] / p[j-1])
```

```
vol24[i] = std(lr[i-vol24_window+1 .. i], ddof=1)
           * sqrt(365 * 24 * 3600 / I)
```

То есть annualized реализованная волатильность.

```
вход разрешён, если vol24 <= vol24_max
```

Если посчитано меньше `vol24_min_periods` доходностей, значение считается
неопределённым и вход запрещён.
`vol24_max = 0` — фильтр выключен.

### 6.5. Realized volatility за 1 час: vol1h

Параметры: `vol1h_window`, `vol1h_min_periods`, `vol1h_max`.

```
vol1h_window = 3600 / I
vol1h[i] = std(lr[i-vol1h_window+1 .. i], ddof=1)
           * sqrt(365 * 24 * 3600 / I)

вход разрешён, если vol1h <= vol1h_max
```

`vol1h_max = 0` — фильтр выключен.

### 6.6. Volatility spike: volspike

Параметр: `volspike_max`.

```
volspike[i] = vol1h[i] / vol24[i]

вход разрешён, если volspike <= volspike_max
```

Значение `> 1` означает, что краткосрочная волатильность выше
долгосрочной. `volspike_max = 0` — фильтр выключен.

---

## 7. Модель сделки

Параметры: `take_profit`, `stop_loss`, `max_hold_sec`.

Модель:

- одновременно открыта не более одной позиции;
- вход по цене интервала (research) или по лимитной цене (live);
- выход по первому из событий:

```
take_profit:  цена прошла TP в сторону позиции
stop_loss:    цена прошла SL против позиции
max_hold_sec: истекло максимальное время удержания
```

- при `conservative_intrabar = true`, если TP и SL задеты в одном баре,
  приоритет у SL;
- противоположный сигнал позицию не закрывает;
- trailing stop в базовой модели отсутствует.

### 7.1. Издержки

Параметр: `fee_bps`.

```
net_pnl = side * (exit_price / entry_price - 1) - 2 * fee_bps / 10000
```

Funding в базовой модели не учитывается.

### 7.2. Разрывы данных

Параметр: `max_gap_sec`.

Если внутри удержания позиции встречается разрыв данных больше
`max_gap_sec`, позиция закрывается по последней доступной цене перед
разрывом. Индикаторные окна после разрыва начинаются заново.

---

## 8. Каталог параметров

### 8.1. Данные и агрегация

| Параметр | Смысл | Домен | Варьируется |
|---|---|---|---|
| `interval_sec` | длина интервала в секундах | целое > 0 | да |
| `price_source` | цена интервала | `vwap`, `close` | да |
| `window_size` | окно PFD `W` в интервалах | целое >= 2 | да |

### 8.2. Сигнал

| Параметр | Смысл | Домен | Варьируется |
|---|---|---|---|
| `sigma` | порог на `comb` | вещественное > 0 | да |
| `signal_mode` | интерпретация score | `momentum`, `reversal` | да |
| `direction` | разрешённые стороны | `both`, `long`, `short` | да |
| `pz_weight` | вес `pz` в `comb` | вещественное | да |
| `intz_weight` | вес `intz` в `comb` | вещественное | да |
| `confirm_intervals` | число подтверждающих интервалов | целое >= 0 | да |

### 8.3. Trend-фильтр

| Параметр | Смысл | Домен | Варьируется |
|---|---|---|---|
| `trend_ema_span` | span EMA; 0 = off | целое >= 0 | да |
| `trend_filter_mode` | направление фильтра | `aligned`, `against` | да |
| `trend_strength_min` | минимальное удаление от EMA | вещественное >= 0 | да |

### 8.4. Autocorrelation-фильтр

| Параметр | Смысл | Домен | Варьируется |
|---|---|---|---|
| `autocorr_window` | окно автокорреляции; 0 = off | целое >= 0 | да |
| `autocorr_mode` | режим | `follow`, `fade` | да |
| `autocorr_threshold` | порог | вещественное | да |

### 8.5. Volatility-фильтры

| Параметр | Смысл | Домен | Варьируется |
|---|---|---|---|
| `vol_window` | окно медианы `sigPx`; 0 = off | целое >= 0 | да |
| `vol_ratio_min` | нижняя граница `sigPx / median` | вещественное >= 0 | да |
| `vol_ratio_max` | верхняя граница; `+inf` = off | вещественное >= 0 или `+inf` | да |
| `vol24_window` | окно vol24 в интервалах | целое > 0 | задаётся из `I` |
| `vol24_min_periods` | warmup vol24 | целое > 0 | да |
| `vol24_max` | верхняя граница vol24; 0 = off | `[0, 1]` | да |
| `vol1h_window` | окно vol1h в интервалах | целое > 0 | задаётся из `I` |
| `vol1h_min_periods` | warmup vol1h | целое > 0 | да |
| `vol1h_max` | верхняя граница vol1h; 0 = off | `[0, 1]` | да |
| `volspike_max` | верхняя граница `vol1h/vol24`; 0 = off | вещественное >= 0 | да |

### 8.6. Выход

| Параметр | Смысл | Домен | Варьируется |
|---|---|---|---|
| `take_profit` | TP в долях | `(0, 1)` | да |
| `stop_loss` | SL в долях | `(0, 1)` | да |
| `max_hold_sec` | максимальное удержание, сек | целое > 0 | да |

### 8.7. Параметры прогона (не индикатора)

| Параметр | Смысл | Домен |
|---|---|---|
| `fee_bps` | издержки на сторону, bps | вещественное >= 0 |
| `conservative_intrabar` | SL раньше TP в одном баре | `true`, `false` |
| `max_gap_sec` | порог разрыва данных | вещественное > 0 |
| `n_folds` | число фолдов | целое > 0 |
| `walk_forward_mode` | схема окон | `rolling`, `expanding` |
| `train_days` | длина обучения | целое > 0 |
| `test_days` | длина теста | целое > 0 |
| `objective` | целевая функция | `expectancy`, `weighted_expectancy`, `net_pnl`, `profit_factor`, `sharpe`, `calmar`, `low_losing_streak`, `composite` |
| `min_trades` | минимум train-сделок | целое >= 0 |
| `min_win_rate` | минимум win rate | `[0, 1]` |
| `min_profit_factor` | минимум PF | вещественное >= 0 |
| `max_drawdown_pct` | максимум DD, % | вещественное >= 0 или `null` |
| `min_expectancy_pct` | минимум expectancy, % | вещественное или `null` |
| `min_total_trades` | минимум test-сделок | целое >= 0 |
| `recency_half_life_days` | half-life весов свежести | вещественное > 0 или `null` |
| `recent_days` | ограничение истории | вещественное > 0 или `null` |

---

## 9. Поток вычислений

```
для каждого интервала i:
    обновить price, flow, high, low
    если warmup W не заполнен:
        signal = 0
        continue

    посчитать tr, sigPx, meanFlow, stdFlow
    pz = tr / sigPx
    intz = meanFlow * sqrt(W) / stdFlow
    comb = pz_weight * pz - intz_weight * intz

    raw = threshold(comb, sigma)
    raw = apply_mode(raw, signal_mode)
    raw = confirm(raw, confirm_intervals)

    если trend_filter включён:     raw = trend_gate(raw)
    если autocorr_filter включён:  raw = autocorr_gate(raw)
    если vol_ratio_filter включён: raw = vol_ratio_gate(raw)
    если vol24_max > 0:            raw = vol24_gate(raw)
    если vol1h_max > 0:            raw = vol1h_gate(raw)
    если volspike_max > 0:         raw = volspike_gate(raw)

    signal = direction_filter(raw)
```

Бэктест:

```
для каждого сигнала:
    если уже есть открытая позиция: пропустить
    открыть позицию
    выйти по TP / SL / max_hold / gap
    учесть fee
```

---

## 10. Warmup и causality

Все признаки причинные: значение на интервале `i` использует только данные
до `i` включительно.

Минимальные требования:

| Компонент | Что нужно |
|---|---|
| `pz` | `W + 1` цен |
| `intz` | `W` значений flow |
| `vol_ratio` | `vol_window` значений `sigPx` |
| `vol24` | `vol24_min_periods` лог-доходностей |
| `vol1h` | `vol1h_min_periods` лог-доходностей |
| `volspike` | одновременно валидные `vol1h` и `vol24` |

Если признак не определён (warmup, gap, деление на ноль), соответствующий
фильтр запрещает вход.

---

## 11. Метрики (для оценки модели)

- `net_pnl_pct` — сумма net PnL сделок;
- `expectancy_pct` — средний net PnL на сделку;
- `win_rate` — доля прибыльных сделок;
- `profit_factor` — сумма прибылей / сумма убытков;
- `max_drawdown_pct` — максимальная просадка по кривой PnL;
- `max_consecutive_losses` — максимальная серия убытков;
- `sharpe_trades` — Sharpe по сделкам;
- `trades_per_month` — число сделок в месяц;
- `weighted_*` — те же метрики с экспоненциальными весами по свежести.

---

## 12. Соответствие коду

Python research:

```
pfd_optimizer/pfd_indicator.py   — компоненты, сигнал, фильтры
pfd_optimizer/backtest.py        — event-driven бэктест
pfd_optimizer/walk_forward.py    — сетка и walk-forward
pfd_optimizer/data_loader.py     — загрузка 1s данных
```

C++ live:

```
trading_strategy/settings.h
trading_strategy/indicators/price_flow_divergence/
```

Модель описывает общую логику; конкретные значения параметров задаются
конфигом исследования или настройками live-сборки.

---

## 13. Что не входит в модель

PFD-модель ограничена ценой и агрегированным потоком. За её рамками
остаются:

- OBI (order book imbalance) и другие признаки стакана;
- TFI как отдельный индикатор (в PFD используется только `flow`);
- funding, open interest, liquidations;
- leverage и размер позиции (масштабируют PnL, но не меняют сигнал);
- задержка сети, очередь ордеров и market impact сверх `fee_bps`;
- асимметрия maker/taker комиссий.

Эти элементы могут добавляться как внешние фильтры или отдельные модели,
но в данную спецификацию не входят.

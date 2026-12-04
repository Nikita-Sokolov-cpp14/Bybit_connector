# Стратегия и сделки

## 1. Конвейер данных

```mermaid
flowchart LR
    A[publicTrade.BTCUSDT] -->|сделки| B[1-секундные бары<br/>price, buy/sell volume]
    B -->|фиксированные UTC-интервалы 300 с| C[интервальный бар<br/>VWAP последней секунды + flow]
    C --> D[PFD: pz, intz, comb]
    D --> E[фильтры:<br/>confirm, trend, vol, direction, RSI, режим]
    E --> F[Side Buy/Sell]
```

- `PriceFlowDivergence::setPublicTrade()` раскладывает сделки по 1-секундным
  агрегатам текущего интервала.
- `advanceTime(now)` закрывает интервал при переходе на следующую UTC-границу
  (`intervalSec`), считает признаки и сигнал.
- Цена интервала — VWAP последней секунды с сделками. Пустые интервалы не
  создаются.
- Пересчёт выполняется на каждом новом интервале; `signalVersion_` увеличивается,
  чтобы стратегия не реагировала на одно и то же значение повторно.

## 2. Индикатор Price-Flow Divergence

Для окна `W = config.windowSize`:

```
flow  = (buyVol - sellVol) / (buyVol + sellVol)        # нормированный поток интервала
price = VWAP последней секунды интервала

tr    = price[i] / price[i-W] - 1
sigPx = std(interval returns, ddof=1) * sqrt(W)
intz  = mean(flow[i-W:i]) * sqrt(W) / std(flow[i-W:i])
pz    = tr / sigPx

comb  = pzWeight * pz - intzWeight * intz
```

Сигнал:

```
comb >= +sigma  -> Buy
comb <= -sigma  -> Sell
```

Далее сигнал проходит фильтры (в порядке `checkSignal()`):

1. **confirm** — последние `confirmIntervals` сырых сигналов должны совпадать;
2. **trend** — EMA-фильтр (в текущих live-конфигурациях выключен);
3. **vol** — отношение короткой/длинной волатильности (выключено);
4. **vol24** — запрет входа при `vol24 > vol24Max` (в live `vol24Max = 0`);
5. **direction** — конфигурация разрешает только long или только short;
6. **RSI(14)** на настраиваемом таймфрейме (`[RSI].timeframeMs`; для BTC
   по умолчанию 15m, для других пар можно 5m) — если включён, вход только при
   `RSI < rsiThreshold`;
7. **regimeGate** — конфигурация активна только в своём дневном режиме.

Если фильтр не пройден, сигнал становится `Side_Unknown`.

## 3. RSI(14) и дневной режим

**RSI** (`rsi14.h`) — RSI Уайлдера на закрытых 15-минутных барах:

```
avg_gain = avg_gain + (gain - avg_gain) / 14
avg_loss = avg_loss + (loss - avg_loss) / 14
RSI = 100 - 100 / (1 + avg_gain / avg_loss)
```

Первое delta задаёт seed; значение готово после 14 delta (15 баров). Текущий
незакрытый бар не используется.

**Режим ema_20_100_c3** (`regime_ema.h`) — по завершённым дневным UTC-барам:

```
ema20  = EMA(close, span=20)
ema100 = EMA(close, span=100)
slope  = (ema100[t] - ema100[t-10]) / close[t]
ret20  = close[t] / close[t-20] - 1
atr14  = mean(high - low, 14) / close[t]
reb20  = close[t] / min(low[t-19..t]) - 1
rebAtr = reb20 / atr14

long  = close > ema100 and ema20 > ema100 and slope > 0 and ret20 > +0.04
short = close < ema100 and ema20 < ema100 and slope < 0 and ret20 < -0.04
reb   = rebAtr > 2.0 or close > ema20
```

Конечный автомат `flat/long/short/rebound` с `confirm=3`, `min_dwell=5`; `short`
липкий, пока не появится `long` или `rebound`. Метка режима на день — состояние
на закрытии предыдущего дня. Первые 60 дней — warmup (`flat`).

Seed завершённых дней лежит в `resources/regime/<SYMBOL>.csv` (путь задаётся
в `resources/app.ini` и `<SYMBOL>.ini`) и загружается при старте. Если файла
нет или в нём меньше 61 завершённого дня, этот символ пропускается с
предупреждением, остальные пары продолжают работать.
Обновление: `python3 resources/update_regime_daily.py --symbol <SYMBOL>`.

## 4. Live-конфигурации

Конфигурации описаны в `resources/symbols/<SYMBOL>.ini` (секции `[PFD_*]`);
один экземпляр `PriceFlowDivergence` обслуживает одну конфигурацию. Для BTC
используются `PFD_S1_SHORT` и `PFD_F1T3_FLAT`; для других пар можно добавлять
профили с `regimeGate=long` и `regimeGate=rebound`.

| Параметр | `S1_SHORT` | `F1T3_FLAT` |
|---|---|---|
| Режим (`regimeGate`) | `Short` | `Flat` |
| Направление | `Short` | `Long` |
| Интервал | 300 с | 300 с |
| Окно `W` | 60 | 360 |
| Веса | `pz=1`, `intz=1` | `pz=0`, `intz=1` |
| `sigma` | 2.0 | 2.0 |
| `confirm` | 1 | 0 |
| RSI | 14, `timeframeMs` (BTC: 15m), `< 50` | выключен |
| Trend / vol / vol24 | выключены | выключены |
| TP / SL / hold | 3% / 0.75% / 48 ч | 3% / 0.75% / 48 ч |
| Лог | `pfd_s1_short.csv` | `pfd_f1t3_flat.csv` |

Выбор в `ImbalanceAndLarge::onMarketUpdate()` для каждого символа:

- профиль активен, если его `regimeGate` совпадает с текущим дневным режимом;
- `none` разрешает вход в любом режиме;
- поддерживаются `short`, `flat`, `long`, `rebound`;
- если активных профилей несколько, используется первый, выдавший сигнал.

`TradeManager::makeTrade()` дополнительно проверяет `direction` конфигурации,
поэтому, например, `Buy` для `S1_SHORT` отбрасывается.

## 5. Жизненный цикл сделки

```mermaid
stateDiagram-v2
    [*] --> Idle
    Idle --> OpenLimit: makeTrade()
    OpenLimit --> Open: Filled
    OpenLimit --> OpenMarket: 5 c без исполнения
    OpenMarket --> Open: Filled
    OpenLimit --> Idle: Rejected/Cancelled
    Open --> CloseLimit: TP / SL / timeout / inverse
    CloseLimit --> Closed: Filled
    CloseLimit --> CloseMarket: 5 c без исполнения
    CloseMarket --> Closed: Filled
    Closed --> Idle: finishTrade()
```

Детали:

- **Вход.** Лимитный ордер по цене `CalcLimitPrice()`: сдвиг на
  `spaceToLimitPrice` в сторону исполнения и округление к `priceTickSize`.
  Если за `waitOpenLimitOrderTime` (5 с) ордер не исполнен — отмена и
  рыночный фолбэк.
- **Выход.** По TP/SL/таймауту сначала выставляется лимитный ордер; если он не
  исполнился за `waitCloseLimitOrderTime` (5 с) — отмена и маркет.
- **Частичные исполнения.** Учитываются `cumExecQty`, `leavesQty`,
  `closePartiallyFilledQty`; остаток позиции добивается рынком.
- **Повторные отмены.** Если подтверждение отмены не пришло, отмена повторяется
  по таймауту.
- **TP/SL** считаются от средней цены входа (`avgPrice`) в
  `Trade::calcSLTP()`; проверяются по текущей средней цене стакана
  (`checkCurrentPrice(midPrice)`).
- **Таймаут удержания** — `tradeTimeOut` (48 ч), фиксируется от входа.
  Повторный сигнал в ту же сторону не продлевает удержание.
- **PnL** считается в `finishTrade()`: gross по `openPrice/closePrice` и
  объёму, минус `entryFee + exitFee`; результат пишется в `trades.csv`.

## 6. Параметры (`resources/symbols/<SYMBOL>.ini`)

| Параметр | Значение по умолчанию (BTCUSDT) |
|---|---|
| `[Instrument].defaultQty` | 0.005 BTC |
| `[Instrument].leverage` | 50 |
| `[PFD_*].takeProfit` / `stopLoss` | 3% / 0.75% |
| `[PFD_*].maxHoldMs` | 48 ч |
| `[Trade].spaceToLimitPrice` | 0.0001% от цены |
| `[Instrument].priceTickSize` | 0.1 (BTCUSDT linear) |
| `[Trade].waitOpenLimitOrderMs` / `waitCloseLimitOrderMs` | 5 с |
| `[Strategy].historyMidPriceSize` / `historyPublicTradeSize` | 50 |

Параметры OBI/TFI оставлены compile-time константами в своих `.cpp`: старые
индикаторы в текущей live-стратегии не используются (код закомментирован).

## 7. Ограничения стратегии

- Одна открытая позиция; новый сигнал в ту же сторону игнорируется,
  таймаут не продлевается.
- Противоположный сигнал не закрывает позицию (вызов `checkInverseSignal()`
  закомментирован), выход — только TP/SL/таймаут.
- Funding, проскальзывание сверх заложенного и частичные филлы по цене
  моделируются упрощённо.
- Режим и RSI — только входные фильтры: открытая позиция не закрывается при
  смене режима.
- Seed `resources/regime/<SYMBOL>.csv` нужно обновлять перед каждым запуском,
  иначе режим после простоя будет неверным.

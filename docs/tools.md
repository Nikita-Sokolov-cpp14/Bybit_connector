# Утилиты, логи и research

## 1. Исполняемые файлы

После сборки в `build/`:

| Файл | Назначение |
|---|---|
| `connector` | Основной торговый робот |
| `aggregate_public_trades/aggregate_public_trades` | Долгоживущий сборщик 1-секундных баров из public trades |
| `check_place_orders/check_place_orders` | Проверка постановки и отмены лимитного ордера на счёте |

`p999_latency` и `check_parsing` — статические библиотеки. Они содержат тестовые
JSON-сообщения и функции `checkLatency()` / `checkParsing()`, которые вызываются
из `main.cpp` (сейчас закомментированы).

## 2. aggregate_public_trades

Собирает `publicTrade.<SYMBOL>` по всем парам из `resources/app.ini` и
дописывает 1-секундные бары в `../log_files/<SYMBOL>/aggregated_1s.csv`
(относительно рабочей директории). Существующие файлы не перезаписываются:
используется режим append, заголовок пишется только в новый/пустой файл.

```bash
cd build
./aggregate_public_trades/aggregate_public_trades
# Ctrl+C — корректно сбросить незаписанные бары и выйти
```

Устройство:

- `AggregationStrategy` наследует `BaseTradingStrategy`, но игнорирует стакан,
  ордера и позиции;
- на каждый символ создаётся свой `PublicTradeAggregator` и свой CSV-логгер;
- `PublicTradeAggregator` группирует сделки по секунде UTC;
- по `SIGINT`/`SIGTERM` выставляется флаг остановки, после выхода из цикла
  вызывается `flushAll()`.

Формат CSV (tab-separated):

```
ts  open  high  low  close  buy_vol  sell_vol  trade_count  vwap
```

`ts` — начало секунды в UTC, миллисекунды. `vwap` считается по всем сделкам
секунды.

Особенности standalone-сборки: `aggregate_public_trades/CMakeLists.txt` умеет
собираться и отдельно (`cmake ..` из `aggregate_public_trades/build`). В этом
режиме пути к конфигам и логу задаются абсолютными от корня проекта; при обычной
сборке используются относительные `../resources/...` и `../log_files/...`.

## 3. check_place_orders

Проверяет полный цикл лимитного ордера на реальном/demo-счёте:

1. отправляет безопасные лимитные ордера далеко от рынка
   (`Buy @ 60000`, `Sell @ 150000`);
2. ждёт `order.create` и статус `Created`/`New`;
3. отправляет `order.cancel`;
4. ждёт статус `Cancelled` и завершает работу.

```bash
cd build
./check_place_orders/check_place_orders
```

Требует валидные ключи в `resources/auth.ini`. Это проверка инфраструктуры, а не
торговой логики; ордера не должны исполняться.

## 4. Замер задержек и парсинга

`p999_latency/check_latency.{h,cpp}`:

- `checkLatency(BaseJsonParser&, message)` прогоняет сообщение `SAMPLES` раз и
  печатает P50…P99.99 в микросекундах;
- `checkLatency()` использует встроенные snapshot/delta ордербука и public trade;
- макросы `LATENCY_MEASURE_START/END` включаются флагом `MEASURE_LATENCY`
  (в `check_latency.h` закомментирован). В текущем виде замеры в клиентах
  отключены, чтобы не добавлять overhead.

`check_parsing/check_parsing.{h,cpp}` — набор представительных сообщений Bybit
(orderbook snapshot/delta, publicTrade, order, position, wallet, execution,
order.create/cancel/amend), которые парсятся и проверяются без сети. Удобно при
изменении парсеров.

Запуск вручную — раскомментировать в `main.cpp`:

```cpp
// checkLatency();
// checkParsing();
```

## 5. CSV-логи

Все файлы — tab-separated, лежат в `log_files/` (gitignored). Заголовок
пишется только в новый/пустой файл.

### `trades.csv`

| Колонка | Смысл |
|---|---|
| `trade_number` | Номер сделки |
| `side` | `Buy` / `Sell` |
| `open_time_ms`, `close_time_ms`, `hold_ms` | Время входа/выхода и удержание |
| `entry_type` | `limit` / `market` |
| `close_reason` | `TakeProfit`, `StopLoss`, `Timeout`, `InverseSignal`, `Manual` |
| `open_price`, `close_price`, `qty`, `notional_usdt` | Параметры позиции |
| `gross_pnl`, `fees`, `net_pnl`, `net_pnl_pct`, `total_net_pnl` | Результат |

### `orders.csv`

События отправки (`SENT`, `SEND_FAILED`) и обновления (`UPDATE`) ордеров:
`ts_local_ms`, `trade_number`, `event`, `role`, `order_link_id`,
`exchange_order_id`, `side`, `order_type`, `status`, `requested_price`, `qty`,
`avg_fill_price`, `cum_exec_qty`, `leaves_qty`, `cum_fee`, `exchange_updated_ms`,
`local_recv_ms`, `latency_us`.

`latency_us` — оценка `local_recv_ms - exchange_updated_ms` (в микросекундах),
округлённая до мс.

### `pfd_s1_short.csv`, `pfd_f1t3_flat.csv`

Фичи индикатора по закрытым интервалам:
`ts`, `mid_price` (VWAP последней секунды), `pz`, `intz`, `comb`, `tr`, `sig_px`,
`std_flow`, `vol_ratio`, `vol24`, `rsi`, `regime`, `signal`.

`signal`: `0` — Unknown, `1` — Buy, `2` — Sell.

### `total_signals.csv`

`ts`, `mid_price`, `signal_combined` — итоговый сигнал стратегии.

## 6. Python: decoder/

Скрипты для офлайн-анализа логов (не входят в C++ сборку):

| Скрипт | Что делает |
|---|---|
| `decoder_full.py` | Анализ `total_signals.csv`: распределения, корреляции, форвардные доходности |
| `decoder_PFD.py` | Валидация PFD по логу фич: корреляции, пороги, grid-search, HTML-дашборд |
| `decoder_OBI.py`, `decoder_TFI.py`, `decoder_LTFI.py` | Анализ старых логов OBI/TFI |

Запуск из `decoder/`, пути к логам по умолчанию — `../log_files`. Нужны
`pandas`, `numpy`, `scipy`, `matplotlib`, `seaborn`.

## 7. Python: research_on_data/

| Каталог/файл | Назначение |
|---|---|
| `aggregate_1s.py` | Агрегация `public_trade_data.csv` в 1s-бары |
| `data_loader/` | Загрузка исторических сделок/свечей с Bybit |
| `pfd_optimizer/` | Grid search, walk-forward, бэктест, метрики, отчёты по PFD |
| `regime/ema_20_100_c3/` | Эталонная реализация дневного режима и сверка с C++ |
| `rsi/` | Эталон RSI(14) на 15m и сверка с C++ |
| `multisymbol/` | Минутные данные по BTC/ETH/BNB/SOL/XRP |
| `research_on_data/pfd_optimizer/README.md` | Подробности по данным, запуску и параметрам оптимизатора |

Основной вход оптимизатора:

```bash
cd research_on_data/pfd_optimizer
python3 run_optimization.py --help
```

Исторические данные и результаты (`cache_2y/`, `output/`) не коммитятся —
см. `.gitignore`.

Синхронизация C++ и research:

- формулы PFD, RSI и режима должны совпадать с Python-эталонами;
- изменения параметров переносятся в `resources/symbols/<SYMBOL>.ini`
  (секции `[PFD_*]`, например `PFD_S1_SHORT`, `PFD_F1T3_FLAT`);
- после изменения индикатора имеет смысл прогнать `decoder_PFD.py` на новом
  логе и сверить `signal`/`comb` с Python.

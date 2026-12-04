# HFT — торговый робот для Bybit

Низколатентный коннектор и торговый робот для линейных USDT-фьючерсов Bybit.
Поддерживает несколько торговых пар одновременно; список задаётся в
`resources/app.ini`.
Принимает стакан и публичные сделки по WebSocket, сам разбирает JSON, считает сигналы
стратегии и выставляет/сопровождает ордера через приватный WebSocket.

Отдельно в репозитории живёт Python-контур для исследования данных: агрегация сделок
в 1-секундные бары, бэктест, walk-forward оптимизация параметров и разбор логов.

> **Осторожно.** Робот торгует реальными средствами. Перед запуском проверьте логику
> на demo-счёте Bybit и убедитесь, что понимаете настройки в
> `resources/symbols/<SYMBOL>.ini`.

## Что делает

- **Рыночные данные.** Три независимых WebSocket-соединения (публичные данные,
  приватные данные, отправка ордеров) на Boost.Asio/Beast, каждое со своим
  `io_context` и потоком.
- **Разбор JSON.** Собственный парсер без сторонних JSON-библиотек (`string_view`,
  `std::from_chars`), структуры данных в `data_structures/`.
- **Стратегия.** Price-Flow Divergence на 5-минутных UTC-интервалах. Для каждой
  пары можно задать несколько PFD-профилей (`PFD_*`) с привязкой к режимам
  `short/flat/long/rebound`; фильтры RSI(14) на настраиваемом таймфрейме
  (для BTC — 15m) и направления; TP/SL/максимальное время удержания.
- **Сделки.** Лимитный вход с фолбэком в маркет, лимитное закрытие с фолбэком,
  обработка частичных исполнений, повторные отмены, учёт комиссий и PnL.
- **Логирование.** CSV-логи сигналов, фич индикатора, ордеров и сделок в `log_files/`.
- **Метрики.** Замер задержек обработки сообщений (P999/P9999), проверка парсинга.
- **Исследования.** Python-скрипты: 1s-бары из public trades, бэктест, оптимизация,
  декодеры логов.

## Архитектура

```mermaid
flowchart LR
    subgraph Bybit
        PUB[Public WS<br/>orderbook.50 + publicTrade]
        PRIV[Private WS<br/>order / execution / position / wallet]
        TRADE[Trade WS<br/>order.create / cancel / amend]
    end

    subgraph C++["connector"]
        PDH[PublicDataHandler]
        PRH[PrivateDataHandler]
        OS[OrderSender]
        CM[ConnectionManager]
        DS[(OrderBook / PublicTrade /<br/>Order / Position / Wallet)]
        ST[ImbalanceAndLarge]
        TM[TradeManager]
        LOG[(log_files/*.csv)]
    end

    PUB --> PDH --> CM
    PRIV --> PRH --> CM
    CM --> DS
    CM -->|setOrderbook / setPublicTradeData / setOrder| ST
    ST --> TM
    TM -->|OrderRequest| CM
    CM --> OS --> TRADE
    TM --> LOG
    ST --> LOG
```

Подробнее: [docs/architecture.md](docs/architecture.md) — потоки, владение данными,
жизненный цикл соединений и ордеров.

## Требования

- Компилятор с C++23 (`g++` 13+ / Clang 17+)
- CMake ≥ 3.16
- Boost: `asio`, `beast`, `system`, `locale`, `circular_buffer`, `lockfree`
- OpenSSL
- Python 3 + `pandas`, `numpy`, `scipy`, `scikit-learn` — только для research-скриптов

Ubuntu/Debian:

```bash
sudo apt install build-essential cmake libboost-all-dev libssl-dev
```

## Сборка

```bash
mkdir -p build
cd build
cmake ..
make -j"$(nproc)"
```

В `build/` появятся цели `connector`, `aggregate_public_trades`,
`check_place_orders` (две последние — в одноимённых подкаталогах `build/`).

Кросс-компиляция под Windows (MinGW):

```bash
cmake -DCMAKE_TOOLCHAIN_FILE=../toolchain-mingw64.cmake -DCMAKE_CROSSCOMPILING=ON ..
make
```

## Настройка

1. **Ключи API.** Создайте `resources/auth.ini` по образцу `resources/auth_disable.ini`:

   ```ini
   [Auth]
   api_key=...
   api_secret=...
   ```

   Файл `resources/auth.ini` не попадает в git — не коммитьте ключи.

2. **Подключение.** `resources/connection.ini` — хост, порт и пути WebSocket
   (`/v5/public/linear`, `/v5/private`, `/v5/trade`). Для demo-счёта используются
   `stream-demo.bybit.com` (места в коде помечены комментариями).

3. **Торговая пара.** `resources/app.ini` задаёт активную пару и базовые
   каталоги. Конфиг пары — `<config_dir>/<SYMBOL>.ini`, логи —
   `<log_dir>/<SYMBOL>/`, seed режима — `<regime_dir>/<SYMBOL>.csv`.

4. **Режим рынка.** `resources/regime/<SYMBOL>.csv` — seed завершённых дневных
   баров для `ema_20_100_c3`. Перед запуском обновляйте:

   ```bash
   python3 resources/update_regime_daily.py --symbol BTCUSDT
   ```

5. **Параметры стратегии.** `resources/symbols/<SYMBOL>.ini`: параметры
   инструмента (`priceTickSize`, объём, плечо), PFD-профили, RSI и режим.
   Читаются через `config_reader/`.

## Запуск

Запускать нужно из `build/`: пути к конфигам и логам заданы относительно рабочей
директории (`../resources/...`, `../log_files/...`).

```bash
cd build
./connector
```

`main.cpp` подключает WebSocket-соединения, ждёт 10 секунд (прогрев данных) и
запускает поток стратегии. Остановка — Enter в консоли.

Служебные утилиты:

```bash
./aggregate_public_trades/aggregate_public_trades   # пишет ../log_files/<SYMBOL>/aggregated_1s.csv
./check_place_orders/check_place_orders             # проверка жизненного цикла ордера
```

`p999_latency` и `check_parsing` — библиотеки; их вызовы (`checkLatency()`,
`checkParsing()`) есть в `main.cpp` в закомментированном виде.

## Структура репозитория

| Путь | Назначение |
|---|---|
| `main.cpp` | Точка входа: стратегия + `ConnectionManager` |
| `websocket_client/` | WebSocket-клиенты: public, private, отправка ордеров |
| `connection_manager/` | Владеет соединениями и связывает их со стратегией |
| `data_structures/` | `OrderBook`, `PublicTrade`, `Order`, `Position`, `Wallet`, `OrderRequest` |
| `json_parser/` | Разбор сообщений Bybit в структуры |
| `trading_strategy/` | Базовая стратегия, `ImbalanceAndLarge`, индикаторы, `TradeManager` |
| `config_reader/` | Чтение `app.ini` и per-symbol конфигов |
| `resources/symbols/` | `<SYMBOL>.ini`: инструмент, PFD, RSI, режим |
| `loger/` | Запись CSV |
| `utils/` | Чтение INI-конфигов auth/connection |
| `limits/` | Пути к конфигам (header-only) |
| `p999_latency/`, `check_parsing/` | Замер задержек и проверка парсинга |
| `check_place_orders/` | Проверка постановки/отмены ордеров |
| `aggregate_public_trades/` | Отдельное приложение: 1s-бары из public trades |
| `research_on_data/` | Python: данные, бэктест, оптимизация, режимы, RSI |
| `decoder/` | Python-декодеры CSV-логов |
| `resources/` | `auth.ini`, `connection.ini`, seed режима |

## Документация

- [docs/](docs/) — индекс документации
- [docs/architecture.md](docs/architecture.md) — компоненты, потоки, передача данных
- [docs/classes.md](docs/classes.md) — диаграммы классов и последовательностей
- [docs/strategy.md](docs/strategy.md) — индикатор PFD, фильтры, конфигурации, жизненный цикл сделки
- [docs/tools.md](docs/tools.md) — утилиты, форматы логов, research-скрипты

## Ограничения

- Один символ может иметь одну открытую позицию; несколько символов торгуются
  независимыми `TradeManager` в одном потоке стратегии.
- Общий портфельный риск-контроль пока не реализован (TODO: лимит числа
  позиций, суммарная маржа/экспозиция).
- Funding и проскальзывание сверх заложенных издержек не моделируются.
- Очередь ордеров `OrderSender` не переживает переподключение (помечено TODO).
- Проект исследовательский: результаты на истории не гарантируют прибыль в live.

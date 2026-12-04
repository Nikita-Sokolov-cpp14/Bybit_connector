# Архитектура

## 1. Общая картина

Проект — одно приложение `connector`, собранное из статических библиотек. Верхний
уровень: `ConnectionManager` владеет тремя WebSocket-клиентами и связывает их с
`BaseTradingStrategy`. Стратегия (`ImbalanceAndLarge`) считает сигналы и передаёт
решения `TradeManager`, который управляет жизненным циклом сделки. Ордера уходят
обратно через `ConnectionManager::placeOrder()` в `OrderSender`.

```mermaid
flowchart TB
    subgraph app["connector (main.cpp)"]
        direction TB
        ST[ImbalanceAndLarge<br/>BaseTradingStrategy]
        TM[TradeManager]
        CM[ConnectionManager]
        ST --> TM
        TM -->|OrderRequest| CM
        CM -->|setOrderbook / setPublicTradeData /<br/>setOrder / setOrderRequestResult| ST
    end

    subgraph ws["WebSocket-клиенты"]
        PDH[PublicDataHandler]
        PRH[PrivateDataHandler]
        OS[OrderSender]
    end

    subgraph infra["Инфраструктура"]
        DS[data_structures]
        JP[json_parser]
        LG[loger]
        CFG[utils / limits]
    end

    PDH --> JP --> DS
    PRH --> JP
    OS --> JP
    CM --> PDH
    CM --> PRH
    CM --> OS
    CM --> DS
    ST --> LG
    TM --> LG
    CM --> CFG
```

Направление зависимостей: `websocket_client` → `json_parser` → `data_structures`;
`connection_manager` → `websocket_client` + `trading_strategy`; `trading_strategy` →
`data_structures` + `loger`. Циклических зависимостей на уровне CMake-таргетов нет.

## 2. Компоненты

| Компонент | Ответственность |
|---|---|
| `main.cpp` | Создаёт `ImbalanceAndLarge` и `ConnectionManager`, подписывает стратегию, запускает соединения; через 10 с стартует поток стратегии |
| `ConnectionManager` | Владеет `io_context` и клиентами, хранит разделяемые структуры данных, маршрутизирует колбэки, переподключения, `placeOrder()` |
| `BaseWebSocketClient` | Асинхронная цепочка resolve → TCP → SSL → WebSocket handshake, подписка, чтение, ping/pong, переподключение |
| `PublicDataHandler` | Подписка `orderbook.50.<SYMBOL>`, `publicTrade.<SYMBOL>`; разбор и колбэки |
| `PrivateDataHandler` | Аутентификация; подписки `order`, `execution.fast`, `position`, `wallet` |
| `OrderSender` | Аутентификация; подписки; отправка `order.create` / `order.cancel` / `order.amend` через lock-free очереди |
| `json_parser` | Ручной разбор JSON в структуры (`string_view` + `from_chars`) |
| `config_reader` | `app.ini` + `<SYMBOL>.ini`: инструмент, PFD, RSI, режим, пути логов |
| `BaseTradingStrategy` | Поток стратегии, condition variable, виртуальные `set*`/`onMarketUpdate()` |
| `ImbalanceAndLarge` | Per-symbol PFD-профили, выбор по режиму, сигналы, вызовы `TradeManager` |
| `TradeManager` | Состояние сделки, лимит/маркет вход и выход, TP/SL/таймаут, PnL, CSV-логи |
| `Logger` | Построчная запись TSV/CSV с опциональным flush |

## 3. Потоки выполнения

`ConnectionManager::connect()` создаёт `std::jthread` на каждый `io_context`:

| Поток | Что выполняет |
|---|---|
| `publicThread_` | `publicIoc_.run()` — чтение orderbook/publicTrade, парсинг, колбэки в стратегию |
| `privateThread_` | `privateIoc_.run()` — приватные стримы, вызовы `setOrder()`/`setPosition()` |
| `orderSenderThread_` | `orderSenderIoc_.run()` — отправка ордеров, ответы `order.create` и т.п. |
| поток стратегии | Создаётся `BaseTradingStrategy::start()`; ждёт `dataCV_`, вызывает `onMarketUpdate()` |

```mermaid
flowchart LR
    subgraph io["I/O-потоки"]
        P[public io_context]
        R[private io_context]
        O[orders io_context]
    end
    subgraph logic["Логика"]
        S[strategy thread<br/>onMarketUpdate]
    end
    P -->|setOrderbook / setPublicTradeData| S
    R -->|setOrder| S
    O -->|setOrderRequestResult| S
    S -->|placeOrder| O
```

Стратегия не работает в I/O-потоке: I/O-поток только копирует/агрегирует входные
данные и будит поток стратегии через `notifyNewData()`. Тяжёлая логика (расчёт
интервалов, сигналы, `TradeManager`) выполняется в одном потоке — это упрощает
согласованность состояния сделки.

## 4. Старт приложения

```mermaid
sequenceDiagram
    participant Main
    participant ST as ImbalanceAndLarge
    participant CM as ConnectionManager
    participant Pub as PublicDataHandler
    participant Priv as PrivateDataHandler
    participant Ord as OrderSender

    Main->>ST: создать
    Main->>CM: создать (читает auth.ini/connection.ini)
    Main->>CM: subscribeStrategy(&ST)
    CM->>ST: setOrderSender(lambda -> placeOrder)
    Main->>CM: connect()
    CM->>Pub: connect(public)
    CM->>Priv: connect(private)
    CM->>Ord: connect(trade)
    Note over CM: 3 × jthread на io_context
    Main->>Main: sleep 10 s (прогрев)
    Main->>ST: start()
    Note over ST: поток стратегии ждёт данные
    Main->>Main: cin.get() — ожидание Enter
    Main->>ST: stop()
    Note over CM: деструктор останавливает io_context и join потоков
```

## 5. Путь рыночных данных

```mermaid
sequenceDiagram
    participant WS as Bybit public WS
    participant B as BaseWebSocketClient
    participant P as PublicDataHandler
    participant J as *JsonParser
    participant CM as ConnectionManager
    participant ST as ImbalanceAndLarge
    participant PFD as PriceFlowDivergence

    WS-->>B: frame
    B->>P: onRead(ec, bytes)
    P->>P: message_ = buffers_to_string(buffer_)
    P->>J: setString(messageView_) + parse()
    J-->>P: заполнены OrderBook / PublicTrade
    P->>CM: orderbookCallback_() / tradeCallback_()
    CM->>CM: lock(orderBook_.mt / publicTrade_.mt)
    CM->>ST: setOrderbook() / setPublicTradeData()
    ST->>PFD: setPublicTrade() / advanceTime()
    ST->>ST: notifyNewData()
    Note over ST: поток стратегии просыпается
    ST->>ST: onMarketUpdate()
```

Особенности:

- **Нет сторонней JSON-библиотеки.** Парсеры ищут поля по ключам и конвертируют
  числа через `std::from_chars`.
- **`string_view` живут до конца колбэка.** `message_` перезаписывается на
  следующем кадре, поэтому стратегия обязана скопировать нужные значения сразу.
  Для ордеров это сделано явно: `setOrder()` формирует владеющий `OrderEvent`.
- **Мьютексы структур.** `OrderBook::mt`, `PublicTrade::mt`, `Order::mt`,
  `Position::mt` защищают запись парсером и чтение из `ConnectionManager`.
  В коде отмечено TODO: заменить на более эффективную схему.
- **PFD-агрегация.** `PriceFlowDivergence::setPublicTrade()` и `advanceTime()`
  могут вызываться из разных потоков (торговый и public), поэтому внутри
  используется `aggregationMutex_`.
- **Цена для PFD** берётся только из public trades (VWAP последней секунды
  интервала); из стакана в индикатор передаются лишь часы (`advanceTime`).

## 6. Путь приватных данных

`PrivateDataHandler` после аутентификации подписывается на `order`,
`execution.fast`, `position`, `wallet` и разбирает сообщения в:

- `OrderHFT` → колбэк → `ConnectionManager::notifyOrderUpdate()` →
  `ImbalanceAndLarge::setOrder()` → владеющий `OrderEvent` в очередь
  `orderQueue_` → `TradeManager::setOrder()`;
- `PositionHFT` → `notifyPositionUpdate()` (сейчас `setPosition` в стратегии
  закомментирован);
- `ExecutionFast` и `WalletHFT` обновляются, но в торговой логике напрямую не
  используются.

Очередь ордеров (`orderQueueMutex_`) нужна, чтобы `onMarketUpdate()` и приём
обновлений ордеров не гонялись за состояние `TradeManager`: I/O-поток только
складывает события, торговый поток их вычитывает (`drainOrderUpdates()`).

## 7. Путь ордера

```mermaid
sequenceDiagram
    participant ST as ImbalanceAndLarge
    participant TM as TradeManager
    participant T as Trade
    participant CM as ConnectionManager
    participant OS as OrderSender
    participant WS as Bybit trade WS
    participant PR as PrivateDataHandler

    ST->>TM: makeTrade(price, side, config)
    TM->>T: makeTradeByLimitOrder(price, side)
    T->>CM: orderSender(OrderRequest)
    CM->>OS: placeOrder(request)
    OS->>OS: push в lock-free queue
    OS->>WS: order.create (JSON)
    WS-->>OS: ответ op=order.create
    OS->>CM: orderResultCallback(result)
    CM->>ST: setOrderRequestResult(result)
    WS-->>PR: topic=order (Created/New/Filled/...)
    PR->>CM: notifyOrderUpdate()
    CM->>ST: setOrder(OrderHFT)
    ST->>TM: OrderEvent
    TM->>TM: handleOpenLimitOrder / handleCloseLimitOrder
```

- `OrderSender` держит три `boost::lockfree::queue` фиксированного размера:
  новые, замены и отмены. `placeOrder()` только кладёт запрос в очередь;
  отправка идёт из `orderSenderIoc_`.
- Ответ на запрос приходит отдельным сообщением (`op=order.create` и т.п.) и
  разбирается в `OrderRequestResult`. Жизненным циклом управляют статусы из
  `order`-стрима; `onOrderRequestResult()` обрабатывает только отказы — по ним
  `TradeManager` сбрасывает ожидание или сразу переходит на маркет-фолбэк.

## 8. Переподключение

`BaseWebSocketClient` при ошибке чтения/записи планирует переподключение через
`reconnectTimer_` (5 с) и вызывает `reconnectCallback_`.

`ConnectionManager` на этот колбэк:

1. создаёт **новый** экземпляр клиента (старый отпускается по `shared_ptr`);
2. заново навешивает колбэки данных;
3. подключается к тому же хосту/таргету.

Для `OrderSender` очередь не переносится — в коде стоит TODO. То есть
неподтверждённые ордера в момент разрыва могут потеряться; `TradeManager`
обрабатывает такие ситуации через таймауты и повторные отмены/фолбэк в маркет.

Ping: клиент отправляет ping, ждёт pong; при отсутствии ответа инициируется
переподключение. Задержка ping/pong учитывается в `measureLatency()`.

## 9. Синхронизация и владение

| Объект | Владелец | Примечание |
|---|---|---|
| `OrderBook`, `PublicTrade`, `StatusMessage` | `ConnectionManager` | указатели передаются в `PublicDataHandler` |
| `PositionHFT`, `ExecutionFast`, `OrderHFT`, `WalletHFT` | `ConnectionManager` | передаются в `PrivateDataHandler::Messages` |
| `PublicDataHandler`, `PrivateDataHandler` | `ConnectionManager` (`shared_ptr`) | пересоздаются при реконнекте |
| `OrderSender` | `ConnectionManager` (`shared_ptr` + `orderSenderMutex_`) | защищён мьютексом из-за реконнекта |
| `BaseTradingStrategy*` | `ConnectionManager` (`atomic` указатель) | стратегия живёт в `main` |
| `TradeManager`, `Trade` | `BaseTradingStrategy` | доступ только из потока стратегии |

`TradeManager` не потокобезопасен: все его методы вызываются из потока стратегии.
Исключение — `setOrderSender()` при старте, до запуска потока.

## 10. Логи и метрики

Все логи пишутся относительно рабочей директории (обычно `build/`):

| Файл | Кто пишет | Содержимое |
|---|---|---|
| `log_files/<SYMBOL>/total_signals.csv` | `ImbalanceAndLarge` | `ts`, `mid_price`, `signal_combined` |
| `log_files/<SYMBOL>/pfd_s1_short.csv` | `PriceFlowDivergence` (S1) | фичи S1: `pz`, `intz`, `comb`, `tr`, RSI, режим, сигнал |
| `log_files/<SYMBOL>/pfd_f1t3_flat.csv` | `PriceFlowDivergence` (F1) | то же для flat-конфигурации |
| `log_files/<SYMBOL>/orders.csv` | `TradeManager` | отправка и обновления ордеров, задержка `latency_us` |
| `log_files/<SYMBOL>/trades.csv` | `TradeManager` | закрытые сделки, PnL, комиссии, причина закрытия |
| `log_files/<SYMBOL>/aggregated_1s.csv` | `aggregate_public_trades` | 1s-бары public trades |

`p999_latency` измеряет время обработки сообщения и печатает перцентили
(P50…P99.99). Макросы включаются флагом `MEASURE_LATENCY` (в `check_latency.h`
закомментирован).

## 11. Ограничения архитектуры

- Несколько символов обслуживаются одним потоком стратегии; у каждого символа
  свой `TradeManager`, PFD-профили, настройки и логи. Одна позиция на символ.
- Общий портфельный риск-контроль пока не реализован (TODO).
- Нет restore состояния после падения: открытая позиция и ордера не
  восстанавливаются из биржи при старте.
- `position`-стрим не влияет на торговый цикл (закомментирован).
- Очередь ордеров теряется при реконнекте `OrderSender`.
- Стакан и сделки обновляют общие структуры под мьютексом; для HFT это точка
  дальнейшей оптимизации (lock-free snapshot / double buffering).

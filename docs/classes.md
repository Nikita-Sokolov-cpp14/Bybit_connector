# Классы и взаимодействия

## 1. Диаграмма классов

```mermaid
classDiagram
    direction LR

    class ConnectionManager {
        -AuthConfig authConfig_
        -ConnectionConfig connectionConfig_
        -io_context publicIoc_
        -io_context privateIoc_
        -io_context orderSenderIoc_
        -OrderBook orderBook_
        -PublicTrade publicTrade_
        -OrderHFT orderHFT_
        -PositionHFT positionHFT_
        -WalletHFT walletHFT_
        -BaseTradingStrategy* tradingStrategy_ (atomic)
        +connect()
        +subscribeStrategy(BaseTradingStrategy*)
        +placeOrder(OrderRequest) bool
        +isOrderSenderReady() bool
        -notifyOrderbookUpdate()
        -notifyTradeUpdate()
        -notifyOrderUpdate()
        -reconnectPublicHandler()
        -reconnectPrivateHandler()
        -reconnectOrderSender()
    }

    class BaseWebSocketClient {
        #io_context& ioc_
        #websocket ws_
        #steady_timer reconnectTimer_
        #steady_timer pingTimer_
        #flat_buffer buffer_
        #string message_
        +connect(host, port, target)
        +setReconnectCallback(fn)
        #startPing()
        #scheduleReconnect()
        #measureLatency(t)
    }

    class PublicDataHandler {
        -OrderbookJsonParser orderbookParser_
        -PublicTradeJsonParser publicTradeJsonParser_
        +setDataCallbacks(ob, trade)
    }

    class PrivateConnector {
        #StatusMessage statusMessage_
        #atomic~bool~ authenticated_
        #authenticate()
    }

    class PrivateDataHandler {
        -OrderJsonParser orderJsonParser_
        -PositionJsonParser positionJsonParser_
        -WalletJsonParser walletJsonParser_
        -ExecutionFastJsonParser executionFastJsonParser_
        +setDataCallbacks(order, position)
    }

    class OrderSender {
        -lockfree::queue order_queue_new_
        -lockfree::queue order_queue_replace_
        -lockfree::queue order_queue_cancel_
        +placeOrder(OrderRequest) bool
        +setOrderResultCallback(fn)
        +isAuthenticated() bool
    }

    class BaseTradingStrategy {
        #TradeManager tradeManager_
        #condition_variable dataCV_
        #atomic~bool~ newData_
        +start()
        +stop()
        +setOrderSender(fn)
        +setOrderbook(OrderBook)
        +setPublicTradeData(PublicTrade)
        +setOrder(OrderHFT)
        +setOrderRequestResult(OrderRequestResult)
        #onMarketUpdate()*
    }

    class ImbalanceAndLarge {
        -PriceFlowDivergence shortPfd_
        -PriceFlowDivergence flatPfd_
        -atomic~double~ currentMidPrice_
        -vector~OrderEvent~ orderQueue_
        -Logger loger_
        +setOrderbook(OrderBook)
        +setPublicTradeData(PublicTrade)
        +setOrder(OrderHFT)
        +setOrderRequestResult(OrderRequestResult)
        #onMarketUpdate()
    }

    class PriceFlowDivergence {
        -PfdConfig config_
        -map secondBars_
        -circular_buffer priceSeries_
        -circular_buffer flowSeries_
        -Rsi14 rsi15_
        -RegimeEma regime_
        +setPublicTrade(PublicTrade)
        +advanceTime(now)
        +getSignal() Side
        +getSignalVersion() uint64
        +isRegimeShort() bool
        +isRegimeFlat() bool
    }

    class TradeManager {
        -optional~Side~ currentTradeSide_
        -Trade currentTrade_
        -bool tradeIsOpen_
        -bool waitOpenLimitOrder_
        -bool waitCloseLimitOrder_
        -double openPrice
        -double totalProfit
        +makeTrade(price, side, config)
        +setOrder(OrderEvent)
        +onOrderRequestResult(result)
        +checkCurrentPrice(price)
        +closeTrade(reason)
        +hasOpenTrade() bool
    }

    class Trade {
        +OrderRequest openLimitOrder
        +OrderRequest openMarketOrder
        +OrderRequest closeLimitOrder
        +OrderRequest closeMarketOrder
        +OrderRequest orderCancel
        +OrderSender orderSender
        +makeTradeByLimitOrder()
        +makeTradeByMarketOrder()
        +makeCloseLimitOrder()
        +makeCloseMarketOrder()
        +calcSLTP()
        +cancelOrder()
        +replaceLimitOpenOrder()
    }

    ConnectionManager o-- PublicDataHandler
    ConnectionManager o-- PrivateDataHandler
    ConnectionManager o-- OrderSender
    ConnectionManager --> BaseTradingStrategy : указатель
    BaseWebSocketClient <|-- PublicDataHandler
    BaseWebSocketClient <|-- PrivateConnector
    PrivateConnector <|-- PrivateDataHandler
    PrivateConnector <|-- OrderSender
    BaseTradingStrategy <|-- ImbalanceAndLarge
    BaseTradingStrategy o-- TradeManager
    ImbalanceAndLarge o-- PriceFlowDivergence
    TradeManager o-- Trade
```

## 2. Зоны ответственности

| Класс | Что делает | Чего не делает |
|---|---|---|
| `ConnectionManager` | Владеет соединениями и общими структурами, маршрутизирует колбэки и ордера | Не содержит торговой логики |
| `BaseWebSocketClient` | Соединение, handshake, ping, чтение, реконнект | Не знает формата сообщений |
| `PublicDataHandler` | Парсит публичные сообщения и вызывает колбэки | Не хранит историю |
| `PrivateDataHandler` | Парсит приватные сообщения (order/position/wallet/execution) | Не меняет ордера |
| `OrderSender` | Очередь и отправка `order.create/cancel/amend` | Не следит за статусами |
| `BaseTradingStrategy` | Поток и цикл ожидания данных | Не знает, откуда данные |
| `ImbalanceAndLarge` | Агрегация сигналов, выбор конфигурации, вызов сделки | Не отправляет ордера напрямую |
| `PriceFlowDivergence` | Один индикатор + RSI + режим по своей конфигурации | Не управляет позицией |
| `TradeManager` | Состояние сделки, вход/выход, TP/SL/таймаут, PnL | Не парсит сообщения |
| `Trade` | Формирование `OrderRequest` и подпись на отправку | Не хранит состояние позиции |
| `Logger` | Запись строк CSV/TSV | Не форматирует бизнес-поля |

## 3. Открытие сделки по сигналу

```mermaid
sequenceDiagram
    participant PFD as PriceFlowDivergence
    participant ST as ImbalanceAndLarge
    participant TM as TradeManager
    participant T as Trade
    participant CM as ConnectionManager

    ST->>PFD: advanceTime(now)  (из setOrderbook, public-поток)
    PFD->>PFD: rollInterval(): закрыть 5m интервал,<br/>посчитать pz/intz/comb, RSI, режим
    PFD-->>ST: signalVersion++ / getSignal()
    Note over ST: далее в потоке стратегии, onMarketUpdate()
    ST->>ST: выбрать конфиг по режиму (short/flat)
    ST->>TM: makeTrade(bestAsk/bestBid, side, config)
    TM->>TM: проверить direction, hasOpenTrade()
    TM->>T: makeTradeByLimitOrder(CalcLimitPrice(...), side)
    T->>CM: orderSender(OrderRequest)
    CM-->>T: bool (поставлено в очередь)
    TM->>TM: waitOpenLimitOrder_ = true
```

`CalcLimitPrice()` сдвигает цену на `settings::spaceToLimitPrice` в сторону
исполнения (buy — ниже, sell — выше) и округляет к `priceTickSize`.

## 4. Обработка событий ордера

```mermaid
sequenceDiagram
    participant PR as PrivateDataHandler
    participant CM as ConnectionManager
    participant ST as ImbalanceAndLarge
    participant TM as TradeManager
    participant T as Trade

    PR->>CM: orderCallback_()
    CM->>ST: setOrder(OrderHFT)
    ST->>ST: скопировать в OrderEvent,<br/>push orderQueue_
    ST->>ST: notifyNewData()
    Note over ST: в onMarketUpdate()
    ST->>TM: drainOrderUpdates() -> setOrder(OrderEvent)
    TM->>T: getOrderType(orderLinkId)
    alt open limit
        TM->>TM: handleOpenLimitOrder()
        TM->>TM: Filled -> enterTrade()
        TM->>TM: Rejected/Cancelled -> reset
    else close limit
        TM->>TM: handleCloseLimitOrder()
        TM->>TM: закрытие -> finishTrade()
    else market
        TM->>TM: handleOpenMarketOrder() / handleCloseMarketOrder()
    end
```

Логика обработки статусов:

- `Created`, `New`, `PartiallyFilled` — обновляют накопленные объёмы и комиссии;
- `Filled` — открывает/закрывает сделку, при частичном закрытии ждёт остаток;
- `Rejected`, `Cancelled`, `Expired`, `Deactivated` — сбрасывают ожидание и
  запускают повторную попытку или фолбэк в маркет.

## 5. Состояние `TradeManager`

```mermaid
stateDiagram-v2
    [*] --> Idle
    Idle --> OpenLimitPending: makeTrade()
    OpenLimitPending --> Open: order Filled (enterTrade)
    OpenLimitPending --> OpenMarketPending: 5 c без исполнения
    OpenMarketPending --> Open: order Filled
    OpenLimitPending --> Idle: Rejected / Cancelled
    Open --> ClosingLimitPending: TP / SL / timeout / inverse
    ClosingLimitPending --> Idle: Filled (finishTrade)
    ClosingLimitPending --> ClosingMarketPending: 5 c без исполнения
    ClosingMarketPending --> Idle: Filled
    Idle --> [*]
```

Состояние хранится набором флагов (`waitOpenLimitOrder_`, `waitCloseLimitOrder_`,
`tradeIsOpen_`, `isCloseInProgress()`), а не отдельным enum. Таймауты проверяются
в `checkCurrentPrice()`, который вызывается из `onMarketUpdate()` на каждом
обновлении стакана (~каждые 20 мс).

## 6. Переподключение

```mermaid
sequenceDiagram
    participant B as BaseWebSocketClient
    participant CM as ConnectionManager
    participant N as новый handler
    participant S as Strategy

    B->>B: onRead/onWrite error
    B->>B: scheduleReconnect() через 5 c
    B->>CM: reconnectCallback_()
    CM->>CM: net::post(io_context, ...)
    CM->>N: make_shared<...>(...)
    CM->>CM: заменить shared_ptr
    CM->>N: setReconnectCallback / setDataCallbacks
    CM->>N: connect(host, port, target)
    N-->>S: данные продолжают приходить
```

Старый экземпляр уничтожается, когда на него не остаётся `shared_ptr`. Для
`OrderSender` это означает потерю неотправленных запросов (TODO в коде).

## 7. Владение и время жизни

- `main()` создаёт стратегию раньше `ConnectionManager`; порядок разрушения
  обратный, поэтому менеджер не обращается к уже уничтоженной стратегии.
- `ConnectionManager::subscribeStrategy()` сохраняет сырой указатель в `atomic`;
  стратегия должна жить дольше менеджера.
- `PublicDataHandler`/`PrivateDataHandler` держат указатели на структуры внутри
  `ConnectionManager` (`OrderBook*`, `PublicTrade*`, `Messages`), поэтому
  пересоздаются вместе с менеджером.
- `TradeManager` и `Trade` — члены стратегии; их методы вызываются только из
  потока стратегии.
- `Logger` открывает файл в конструкторе; `TradeManager` создаёт логгеры при
  `enableLogs = true`.

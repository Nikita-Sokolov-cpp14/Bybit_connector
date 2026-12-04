#include "imbalance_and_large.h"

#include <chrono>
#include <iostream>
#include <stdexcept>
#include <utility>

#include "data_structures/public_trade.h"

ImbalanceAndLarge::ImbalanceAndLarge(std::vector<SymbolConfig> configs) {
    for (SymbolConfig &config : configs) {
        auto runtime = std::make_unique<SymbolRuntime>();
        runtime->config = std::move(config);
        const std::string symbol = runtime->config.symbol;

        try {
            if (runtime->config.pfdProfiles.empty()) {
                throw std::runtime_error("no [PFD_*] profiles");
            }

            runtime->pfds.reserve(runtime->config.pfdProfiles.size());
            for (const PfdConfig &pfdConfig : runtime->config.pfdProfiles) {
                PfdRuntime pfdRuntime;
                pfdRuntime.config = pfdConfig;
                pfdRuntime.pfd = std::make_unique<PriceFlowDivergence>(pfdConfig,
                        runtime->config.regime.dataPath);
                runtime->pfds.push_back(std::move(pfdRuntime));
            }

            runtime->tradeManager = std::make_unique<TradeManager>(runtime->config, true);

            runtime->totalLogger = std::make_unique<Logger>(runtime->config.totalSignalsLogPath);
            runtime->totalLogger->recordValue("ts");
            runtime->totalLogger->recordValue("mid_price");
            runtime->totalLogger->recordValue("signal_combined");
            runtime->totalLogger->endStr();
        } catch (const std::exception &e) {
            //! Изоляция ошибок: один символ с плохим seed/конфигом не должен
            //! останавливать остальные пары.
            std::cerr << "WARNING: symbol " << symbol << " skipped: " << e.what() << std::endl;
            continue;
        }

        activeConfigs_.push_back(runtime->config);
        runtimes_.emplace(symbol, std::move(runtime));
    }

    if (runtimes_.empty()) {
        std::cerr << "WARNING: no symbols initialized" << std::endl;
    }
}

ImbalanceAndLarge::~ImbalanceAndLarge() {
    stop();
}

ImbalanceAndLarge::SymbolRuntime *ImbalanceAndLarge::findRuntime(const std::string &symbol) {
    const auto it = runtimes_.find(symbol);
    return it == runtimes_.end() ? nullptr : it->second.get();
}

void ImbalanceAndLarge::setOrderbook(const std::string &symbol, const OrderBook &orderbook) {
    SymbolRuntime *runtime = findRuntime(symbol);
    if (runtime == nullptr || orderbook.asks.empty() || orderbook.bids.empty()) {
        return;
    }

    runtime->midPrice.store((orderbook.asks.begin()->first + orderbook.bids.begin()->first) / 2.0);
    runtime->bestAsk.store(orderbook.asks.begin()->first);
    runtime->bestBid.store(orderbook.bids.begin()->first);

    const uint64_t now = std::chrono::duration_cast<std::chrono::milliseconds>(
            std::chrono::system_clock::now().time_since_epoch())
                                 .count();
    for (PfdRuntime &pfdRuntime : runtime->pfds) {
        pfdRuntime.pfd->advanceTime(now);
    }

    notifyNewData();
}

void ImbalanceAndLarge::setPublicTradeData(const std::string &symbol,
        const PublicTrade &publicTrade) {
    SymbolRuntime *runtime = findRuntime(symbol);
    if (runtime == nullptr) {
        return;
    }

    for (PfdRuntime &pfdRuntime : runtime->pfds) {
        pfdRuntime.pfd->setPublicTrade(publicTrade);
    }

    notifyNewData();
}

void ImbalanceAndLarge::setOrder(const std::string &symbol, const OrderHFT &order) {
    OrderEvent orderEvent;
    orderEvent.symbol = symbol.empty() ? std::string(order.symbol) : symbol;
    orderEvent.orderLinkId = std::string(order.orderLinkId);
    orderEvent.orderId = std::string(order.orderId);
    orderEvent.side = order.side;
    orderEvent.status = order.orderStatus;
    orderEvent.price = order.price;
    orderEvent.qty = order.qty;
    orderEvent.avgPrice = order.avgPrice;
    orderEvent.cumExecQty = order.cumExecQty;
    orderEvent.cumExecFee = order.cumExecFee;
    orderEvent.leavesQty = order.leavesQty;
    orderEvent.updatedTime = order.updatedTime;
    orderEvent.recvTimeMs = std::chrono::duration_cast<std::chrono::milliseconds>(
            std::chrono::system_clock::now().time_since_epoch())
                                    .count();

    {
        std::lock_guard lock(orderQueueMutex_);
        orderQueue_.push_back(std::move(orderEvent));
    }

    notifyNewData();
}

void ImbalanceAndLarge::setPosition(const std::string &symbol, const PositionHFT &position) {
    //! TODO: позиции пока не используются в торговой логике.
    (void)symbol;
    (void)position;
}

void ImbalanceAndLarge::setOrderRequestResult(const OrderRequestResult &result) {
    {
        std::lock_guard lock(orderQueueMutex_);
        orderRequestResults_.push_back(result);
    }

    notifyNewData();
}

void ImbalanceAndLarge::setOrderSender(Trade::OrderSender orderSender) {
    for (auto &[symbol, runtime] : runtimes_) {
        (void)symbol;
        runtime->tradeManager->setOrderSender(orderSender);
    }
}

void ImbalanceAndLarge::drainOrderRequestResults() {
    std::vector<OrderRequestResult> results;
    {
        std::lock_guard lock(orderQueueMutex_);
        results.swap(orderRequestResults_);
    }

    for (const OrderRequestResult &result : results) {
        const std::string symbol(result.request.symbol);
        SymbolRuntime *runtime = findRuntime(symbol);
        if (runtime == nullptr) {
            std::cerr << "WARNING: order result for inactive symbol " << symbol << std::endl;
            continue;
        }
        runtime->tradeManager->onOrderRequestResult(result);
    }
}

void ImbalanceAndLarge::drainOrderUpdates() {
    std::vector<OrderEvent> events;
    {
        std::lock_guard lock(orderQueueMutex_);
        events.swap(orderQueue_);
    }

    for (const OrderEvent &event : events) {
        SymbolRuntime *runtime = findRuntime(event.symbol);
        if (runtime == nullptr) {
            std::cerr << "WARNING: order update for inactive symbol " << event.symbol << std::endl;
            continue;
        }
        runtime->tradeManager->setOrder(event);
    }
}

void ImbalanceAndLarge::onMarketUpdate() {
    //! Сначала применяем подтверждения ордеров, затем проверяем TP/SL и только
    //! после этого рассматриваем новые сигналы. Так checkCurrentPrice() реально
    //! вызывается на каждом обновлении стакана.
    drainOrderRequestResults();
    drainOrderUpdates();

    for (auto &[symbol, runtimePtr] : runtimes_) {
        (void)symbol;
        SymbolRuntime &runtime = *runtimePtr;

        const double midPrice = runtime.midPrice.load();
        if (midPrice > 0.0) {
            runtime.tradeManager->checkCurrentPrice(midPrice);
        }

        const double bestBid = runtime.bestBid.load();
        const double bestAsk = runtime.bestAsk.load();
        if (bestBid <= 0.0 || bestAsk <= 0.0) {
            continue;
        }

        //! PFD хранит последний сигнал до следующего пересчёта интервала.
        //! Проверяем версию, чтобы не обрабатывать один и тот же сигнал на
        //! каждом обновлении стакана.
        for (PfdRuntime &pfdRuntime : runtime.pfds) {
            const uint64_t version = pfdRuntime.pfd->getSignalVersion();
            if (version == pfdRuntime.lastSignalVersion) {
                continue;
            }
            pfdRuntime.lastSignalVersion = version;

            if (!pfdRuntime.pfd->isRegimeAllowed()) {
                continue;
            }

            const Side signal = pfdRuntime.pfd->getSignal();
            if (signal != Side_Unknown && runtime.totalLogger) {
                runtime.totalLogger->recordValue(
                        std::chrono::duration_cast<std::chrono::milliseconds>(
                                std::chrono::system_clock::now().time_since_epoch())
                                .count());
                runtime.totalLogger->recordValue(midPrice);
                runtime.totalLogger->recordValue(signal);
                runtime.totalLogger->endStr();
            }

            if (signal == Side_Buy) {
                runtime.tradeManager->makeTrade(bestAsk, Side_Buy, pfdRuntime.pfd->config());
                break;
            }
            if (signal == Side_Sell) {
                runtime.tradeManager->makeTrade(bestBid, Side_Sell, pfdRuntime.pfd->config());
                break;
            }
        }
    }
}

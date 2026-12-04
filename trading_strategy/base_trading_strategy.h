#pragma once

#include "data_structures/orderbook.h"
#include "data_structures/public_trade.h"
#include "data_structures/order_request.h"
#include "data_structures/order.h"
#include "data_structures/position.h"
#include "trade_manager/trade.h"

#include <atomic>
#include <condition_variable>
#include <functional>
#include <iostream>
#include <memory>
#include <mutex>
#include <string>
#include <thread>

class BaseTradingStrategy {
public:
    BaseTradingStrategy() = default;

    virtual ~BaseTradingStrategy();

    //! Символ передаётся явно: один экземпляр стратегии обслуживает
    //! несколько торговых пар, и IO-поток должен адресовать событие.
    virtual void setOrderbook(const std::string &symbol, const OrderBook &orderbook) {
        (void)symbol;
        (void)orderbook;
    }
    virtual void setPublicTradeData(const std::string &symbol, const PublicTrade &publicTrade) {
        (void)symbol;
        (void)publicTrade;
    }
    virtual void setOrder(const std::string &symbol, const OrderHFT &order) {
        (void)symbol;
        (void)order;
    }
    virtual void setPosition(const std::string &symbol, const PositionHFT &position) {
        (void)symbol;
        (void)position;
    }
    virtual void setOrderRequestResult(const OrderRequestResult &result) {
        (void)result;
    }

    // Управление жизненным циклом
    void start();
    void stop();
    bool isRunning() const {
        return running_;
    }

    virtual void setOrderSender(Trade::OrderSender orderSender) {
        (void)orderSender;
    }

protected:
    std::condition_variable dataCV_;
    std::atomic<bool> newData_ {false};

    // Чисто виртуальный метод - торговая логика
    virtual void onMarketUpdate() {
        std::cout << "BaseTradingStrategy::onMarketUpdate" << std::endl;
    }

    /**
     * @brief Разбудить поток стратегии.
     * @details Флаг newData_ меняется под dataMutex_, чтобы не потерять notify
     * между проверкой предиката и входом в wait.
     */
    void notifyNewData();

private:
    // Данные
    mutable std::mutex dataMutex_;
    std::atomic<bool> running_ {false};
    std::unique_ptr<std::jthread> strategyThread_;

    void work(); // Главный цикл стратегии
};

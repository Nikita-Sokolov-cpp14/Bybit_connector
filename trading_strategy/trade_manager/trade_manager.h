#pragma once

#include <cstdint>
#include <iostream>
#include <functional>
#include <memory>
#include <optional>
#include <string>

#include "data_structures/order_request.h"
#include "data_structures/order.h"
#include "data_structures/position.h"
#include "loger/loger.h"
#include "trade.h"
#include "config_reader/config_reader.h"
#include "trading_strategy/indicators/price_flow_divergence/pfd_config.h"

/**
 * @brief Снимок обновления ордера, который передаётся из IO-потока в поток стратегии.
 * @details Все строковые поля являются владеющими: исходный message_ перезаписывается
 * сразу после разбора, поэтому хранить string_view из OrderHFT нельзя.
 */
struct OrderEvent {
    std::string symbol;
    std::string orderLinkId;
    std::string orderId;
    Side side = Side_Unknown;
    OrderStatus status = OrderStatus_Unknown;
    double price = 0.0;
    double qty = 0.0;
    double avgPrice = 0.0;
    double cumExecQty = 0.0;
    double cumExecFee = 0.0;
    double leavesQty = 0.0;
    uint64_t updatedTime = 0;
    uint64_t recvTimeMs = 0;
};

enum CloseReason {
    CloseReason_None = 0,
    CloseReason_TakeProfit,
    CloseReason_StopLoss,
    CloseReason_Timeout,
    CloseReason_InverseSignal,
    CloseReason_Manual
};

class TradeManager {
public:
    explicit TradeManager(const SymbolConfig &config, bool enableLogs = true);

    void setOrderSender(Trade::OrderSender orderSender);
    void setOrder(const OrderEvent &order);
    void onOrderRequestResult(const OrderRequestResult &result);
    void setPosition(const PositionHFT &position);

    void makeTrade(const double price, const Side &side, const PfdConfig &config);

    bool hasOpenBuyTrade() const;
    bool hasOpenSellTrade() const;

    void closeTrade(CloseReason reason = CloseReason_Manual);

    // Проверить - не противоположный ли сигнал?
    void checkInverseSignal(const Side &side);

    bool hasOpenTrade() const;

    void checkCurrentPrice(const double price);

private:
    const SymbolConfig config_;

    double takeProfitCoef_ = 0.0;
    double stopLossCoef_ = 0.0;
    std::chrono::milliseconds tradeTimeout_ {0};

    //! Статистика ведётся на экземпляр TradeManager, чтобы при переходе
    //! к нескольким парам в одном процессе символы не смешивались.
    double totalProfit_ = 0.0;
    double totalProfitPercent_ = 0.0;
    int totalCount_ = 0;
    int countPositive_ = 0;
    int stopLossCount_ = 0;
    int takeProfitCount_ = 0;
    int inverseSignalCount_ = 0;
    int timeoutCount_ = 0;
    int countLimitOpenMiss_ = 0;
    int countLimitOpenFilled_ = 0;
    int countMarketOpenFilled_ = 0;
    int countLimitCloseMiss_ = 0;
    int countLimitCloseFilled_ = 0;
    int countCloseMarket_ = 0;

    std::optional<Side> currentTradeSide_;
    Trade currentTrade_;

    double openPrice = 0.0;
    double closePrice = 0.0;
    double currentPrice = 0.0;
    double openQty = 0.0;
    double closeQty = 0.0;
    double pendingCloseQty = 0.0;
    double closePartiallyFilledQty = 0.0;
    double closeNotional = 0.0;
    double entryFee = 0.0;
    double exitFee = 0.0;

    uint64_t openFillTimeMs = 0;
    uint64_t closeFillTimeMs = 0;

    std::chrono::steady_clock::time_point startTrade_;
    std::chrono::steady_clock::time_point timePlaceOpenOrder_;
    std::chrono::steady_clock::time_point timePlaceOpenMarketOrder_;
    std::chrono::steady_clock::time_point timePlaceCloseOrder_;

    bool waitOpenLimitOrder_ = false;
    bool waitOpenMarketOrder_ = false;
    bool waitCancelOpenLimitOrder_ = false;
    bool waitCloseLimitOrder_ = false;
    bool waitCloseMarketOrder_ = false;
    bool waitCancelCloseLimitOrder_ = false;
    bool tradeIsOpen_ = false;

    CloseReason closeReason_ = CloseReason_None;
    bool openByMarket_ = false;

    std::unique_ptr<Logger> ordersLoger_;
    std::unique_ptr<Logger> tradesLoger_;

    void handleOpenLimitOrder(const OrderEvent &order);
    void handleOpenMarketOrder(const OrderEvent &order);
    void handleCloseLimitOrder(const OrderEvent &order);
    void handleCloseMarketOrder(const OrderEvent &order);

    void enterTrade(const OrderEvent &order, bool byMarket);
    void sendOpenMarketFallback();
    void sendCloseMarket(double qty);

    void checkSLTP();
    void retryClose();

    void finishTrade();

    void cancelOpenLimitOrder();
    void cancelCloseLimitOrder();

    bool sideIsEqual(const Side &side) const;
    bool isCloseInProgress() const;
    bool isTerminalStatus(OrderStatus status) const;

    void moveOpenOrderToPrice();

    bool checkProfit() const;

    void resetTradeState();

    void logOrderSent(const OrderRequest &order, const char *role, bool success);
    void logOrderUpdate(const OrderEvent &order, Trade::OrderType orderType);
    void logTradeResult(double grossPnl, double fees, double netPnl, double netPnlPercent);
};

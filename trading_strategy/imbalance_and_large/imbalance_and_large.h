#pragma once

#include "base_trading_strategy.h"
#include "config_reader/config_reader.h"
#include "trade_manager/trade_manager.h"
#include "indicators/price_flow_divergence/price_flow_divergence.h"

#include <atomic>
#include <cstdint>
#include <memory>
#include <mutex>
#include <string>
#include <unordered_map>
#include <vector>

//! TODO: Добавить общий портфельный риск-контроль: лимит числа одновременных
//! позиций, суммарная маржа/экспозиция, корреляционные и корректирующие
//! лимиты по всем символам. Сейчас каждый TradeManager работает независимо.

/**
 * @brief Мультисимвольная стратегия.
 *
 * @details Один экземпляр обслуживает все пары в одном потоке стратегии.
 * Для каждого символа хранится собственный набор PFD-профилей, TradeManager,
 * настройки, логгеры и текущие best bid/ask. Символы с некорректным seed
 * режима пропускаются с предупреждением, не останавливая остальные пары.
 */
class ImbalanceAndLarge : public BaseTradingStrategy {
public:
    explicit ImbalanceAndLarge(std::vector<SymbolConfig> configs);
    ~ImbalanceAndLarge() override;

    void setOrderbook(const std::string &symbol, const OrderBook &orderbook) override;
    void setPublicTradeData(const std::string &symbol, const PublicTrade &publicTrade) override;
    void setOrder(const std::string &symbol, const OrderHFT &order) override;
    void setPosition(const std::string &symbol, const PositionHFT &position) override;
    void setOrderRequestResult(const OrderRequestResult &result) override;
    void setOrderSender(Trade::OrderSender orderSender) override;

    //! Символы, которые успешно инициализированы и участвуют в торговле.
    const std::vector<SymbolConfig> &activeConfigs() const {
        return activeConfigs_;
    }

protected:
    void onMarketUpdate() override;

private:
    struct PfdRuntime {
        PfdConfig config;
        std::unique_ptr<PriceFlowDivergence> pfd;
        uint64_t lastSignalVersion = 0;
    };

    struct SymbolRuntime {
        SymbolConfig config;
        std::unique_ptr<TradeManager> tradeManager;
        std::unique_ptr<Logger> totalLogger;
        std::vector<PfdRuntime> pfds;
        std::atomic<double> bestBid {0.0};
        std::atomic<double> bestAsk {0.0};
        std::atomic<double> midPrice {0.0};
    };

    std::unordered_map<std::string, std::unique_ptr<SymbolRuntime> > runtimes_;
    std::vector<SymbolConfig> activeConfigs_;

    //! Обновления ордеров приходят из IO-потока. Копим их и обрабатываем
    //! в потоке стратегии, чтобы не было гонок с checkCurrentPrice()/makeTrade().
    std::mutex orderQueueMutex_;
    std::vector<OrderEvent> orderQueue_;
    std::vector<OrderRequestResult> orderRequestResults_;

    SymbolRuntime *findRuntime(const std::string &symbol);

    void drainOrderUpdates();
    void drainOrderRequestResults();
};

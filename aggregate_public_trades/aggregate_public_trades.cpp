#include "aggregate_public_trades.h"

#include "connection_manager/connection_manager.h"
#include "config_reader/config_reader.h"
#include "loger/loger.h"
#include "trading_strategy/base_trading_strategy.h"
#include "data_structures/public_trade.h"

#include <algorithm>
#include <atomic>
#include <cctype>
#include <chrono>
#include <cmath>
#include <csignal>
#include <cstdio>
#include <iostream>
#include <map>
#include <mutex>
#include <string>
#include <string_view>
#include <thread>
#include <vector>

namespace {

constexpr uint64_t lateGraceMs = 1000;
constexpr auto mainLoopStep = std::chrono::milliseconds(200);

std::atomic<bool> stopRequested {false};

void handleSignal(int) {
    stopRequested.store(true);
}

std::string_view trim(std::string_view value) {
    while (!value.empty() && std::isspace(static_cast<unsigned char>(value.front()))) {
        value.remove_prefix(1);
    }
    while (!value.empty() && std::isspace(static_cast<unsigned char>(value.back()))) {
        value.remove_suffix(1);
    }
    return value;
}

bool equalsIgnoreCase(std::string_view lhs, std::string_view rhs) {
    if (lhs.size() != rhs.size()) {
        return false;
    }
    for (size_t i = 0; i < lhs.size(); ++i) {
        if (std::tolower(static_cast<unsigned char>(lhs[i])) !=
                std::tolower(static_cast<unsigned char>(rhs[i]))) {
            return false;
        }
    }
    return true;
}

Side getTradeSide(const PublicTrade::Data &trade) {
    const std::string_view side = trim(trade.S);
    if (equalsIgnoreCase(side, "Buy")) {
        return Side_Buy;
    }
    if (equalsIgnoreCase(side, "Sell")) {
        return Side_Sell;
    }

    if (trade.L == PublicTrade::TickDirection_PlusTick ||
            trade.L == PublicTrade::TickDirection_ZeroPlusTick) {
        return Side_Buy;
    }
    if (trade.L == PublicTrade::TickDirection_MinusTick ||
            trade.L == PublicTrade::TickDirection_ZeroMinusTick) {
        return Side_Sell;
    }
    return Side_Unknown;
}

std::string formatDecimal(double value) {
    char buffer[64] = {};
    std::snprintf(buffer, sizeof(buffer), "%.10f", value);
    std::string result(buffer);
    const auto dot = result.find('.');
    if (dot != std::string::npos) {
        while (!result.empty() && result.back() == '0') {
            result.pop_back();
        }
        if (!result.empty() && result.back() == '.') {
            result.pop_back();
        }
    }
    return result;
}

struct SecondBar {
    bool hasTrades = false;
    double open = 0.0;
    double high = 0.0;
    double low = 0.0;
    double close = 0.0;
    double buyVolume = 0.0;
    double sellVolume = 0.0;
    double volume = 0.0;
    double priceVolume = 0.0;
    uint64_t tradeCount = 0;

    void add(double price, double volumeValue, Side side) {
        if (!hasTrades) {
            open = high = low = close = price;
            hasTrades = true;
        } else {
            high = std::max(high, price);
            low = std::min(low, price);
            close = price;
        }

        if (side == Side_Buy) {
            buyVolume += volumeValue;
        } else if (side == Side_Sell) {
            sellVolume += volumeValue;
        }

        volume += volumeValue;
        priceVolume += price * volumeValue;
        ++tradeCount;
    }
};

class PublicTradeAggregator {
public:
    explicit PublicTradeAggregator(const std::string &path) :
    loger_(path, true, true) {
        if (loger_.isEmptyAtOpen()) {
            loger_.recordValue("ts");
            loger_.recordValue("open");
            loger_.recordValue("high");
            loger_.recordValue("low");
            loger_.recordValue("close");
            loger_.recordValue("buy_vol");
            loger_.recordValue("sell_vol");
            loger_.recordValue("trade_count");
            loger_.recordValue("vwap");
            loger_.endStr();
        }
    }

    ~PublicTradeAggregator() {
        flushAll();
    }

    void add(const PublicTrade &publicTrade) {
        if (publicTrade.ts == 0 || publicTrade.data.empty()) {
            return;
        }

        const uint64_t secondStart = (publicTrade.ts / 1000) * 1000;

        std::lock_guard lock(mutex_);
        if (hasFlushedSecond_ && secondStart <= lastFlushedSecond_) {
            return;
        }

        const uint64_t flushBoundary = secondStart > lateGraceMs ? secondStart - lateGraceMs : 0;
        flushBefore(flushBoundary);

        SecondBar &bar = bars_[secondStart];
        for (const PublicTrade::Data &trade : publicTrade.data) {
            if (!std::isfinite(trade.p) || !std::isfinite(trade.v) || trade.p <= 0.0 ||
                    trade.v < 0.0) {
                continue;
            }
            bar.add(trade.p, trade.v, getTradeSide(trade));
        }
    }

    void flushAll() {
        std::lock_guard lock(mutex_);
        for (auto it = bars_.begin(); it != bars_.end();) {
            writeBar(it->first, it->second);
            lastFlushedSecond_ = it->first;
            hasFlushedSecond_ = true;
            it = bars_.erase(it);
        }
    }

private:
    Logger loger_;
    std::mutex mutex_;
    std::map<uint64_t, SecondBar> bars_;
    uint64_t lastFlushedSecond_ = 0;
    bool hasFlushedSecond_ = false;

    //! Вызывается под mutex_.
    void flushBefore(uint64_t boundary) {
        for (auto it = bars_.begin(); it != bars_.end() && it->first < boundary;) {
            writeBar(it->first, it->second);
            lastFlushedSecond_ = it->first;
            hasFlushedSecond_ = true;
            it = bars_.erase(it);
        }
    }

    //! Вызывается под mutex_.
    void writeBar(uint64_t ts, const SecondBar &bar) {
        if (!bar.hasTrades) {
            return;
        }

        const double vwap = bar.volume > 0.0 ? bar.priceVolume / bar.volume : 0.0;

        loger_.recordValue(ts);
        loger_.recordValue(formatDecimal(bar.open));
        loger_.recordValue(formatDecimal(bar.high));
        loger_.recordValue(formatDecimal(bar.low));
        loger_.recordValue(formatDecimal(bar.close));
        loger_.recordValue(formatDecimal(bar.buyVolume));
        loger_.recordValue(formatDecimal(bar.sellVolume));
        loger_.recordValue(bar.tradeCount);
        loger_.recordValue(formatDecimal(vwap));
        loger_.endStr();
    }
};

class AggregationStrategy : public BaseTradingStrategy {
public:
    explicit AggregationStrategy(const std::string &logPath) :
    aggregator_(logPath) {
    }

    void setOrderbook(const std::string &, const OrderBook &) override {
    }

    void setPublicTradeData(const std::string &, const PublicTrade &publicTrade) override {
        aggregator_.add(publicTrade);
    }

    void setOrder(const std::string &, const OrderHFT &) override {
    }

    void setPosition(const std::string &, const PositionHFT &) override {
    }

    void setOrderRequestResult(const OrderRequestResult &) override {
    }

    void flush() {
        aggregator_.flushAll();
    }

private:
    PublicTradeAggregator aggregator_;
};

} // namespace

int runAggregatePublicTrades() {
    std::cout << "=== aggregate_public_trades: 1s bars logger ===" << std::endl;

    std::signal(SIGINT, handleSignal);
#ifdef SIGTERM
    std::signal(SIGTERM, handleSignal);
#endif

    const TradingConfig config = readTradingConfig();
    std::cout << "Trading symbol: " << config.symbol.symbol << std::endl;

    AggregationStrategy strategy(config.symbol.aggregated1sLogPath);
    const std::vector<SymbolConfig> configs {config.symbol};
    {
        ConnectionManager connectionManager(configs);
        connectionManager.subscribeStrategy(&strategy);
        connectionManager.connect();

        std::cout << "Logging public trades to " << config.symbol.aggregated1sLogPath << std::endl;
        std::cout << "Press Ctrl+C to stop." << std::endl;

        while (!stopRequested.load()) {
            std::this_thread::sleep_for(mainLoopStep);
        }
    }

    //! ConnectionManager уже остановил IO-потоки. Сбрасываем оставшиеся бары.
    strategy.flush();

    std::cout << "Stopped." << std::endl;
    return 0;
}

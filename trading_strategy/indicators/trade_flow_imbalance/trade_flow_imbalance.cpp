#include "trade_flow_imbalance.h"

#include <chrono>
#include <iostream>
#include <cmath>

namespace {

//! Параметры неактивного TFI. При включении индикатора их следует вынести
//! в SymbolConfig, как сделано для PFD.
constexpr auto shortTime = std::chrono::milliseconds(180 * 1000);
constexpr auto baseTime = std::chrono::milliseconds(900 * 1000);
constexpr double tradeFlowCountSigmaBuy = 0.65;
constexpr double tradeFlowCountSigmaSell = -0.65;

// шаг выборки, мс
const size_t step = 1000;
const size_t countIntervals = baseTime.count() / step;

const size_t shortStep = 5000; // 5 секунд
const size_t shortIntervals = shortTime.count() / shortStep;

const double minSigma = 0.15;
const double maxSigma = 1.5;
// const size_t maxShortWinSize = 200;
// const size_t minShortWinSize = 0;
const double minVolume = 0.05;

const size_t nEff = 60;
const double alpha = 2.0 / (nEff + 1.0);

} // namespace

TradeFlowImbalance::TradeFlowImbalance() :
signal_(Side_Unknown),
netFlowShort_(0.0),
mu_(0.0),
sigma_(0.0),
sumVolBuy_(),
sumVolSell_(),
midPrice_(0.0),
zScore_(0.0),
lastCalcTime_(0),
loger_("../log_files/trade_flow.csv") {
    loger_.recordValue("ts");
    loger_.recordValue("mid_price");
    loger_.recordValue("netFlow");
    loger_.recordValue("mu");
    loger_.recordValue("sigma");
    loger_.recordValue("z_score");
    loger_.recordValue("signal");
    loger_.recordValue("shortWin");
    loger_.recordValue("baseWin");
    loger_.recordValue("dataSize");
    loger_.endStr();
}

void TradeFlowImbalance::setPublicTrade(const PublicTrade &publicTrade) {
    for (const auto &trade : publicTrade.data) {
        SmallTradeData tradeData;
        tradeData.BT = trade.BT;
        tradeData.L = trade.L;
        tradeData.p = trade.p;
        tradeData.RPI = trade.RPI;
        tradeData.seq = trade.seq;
        tradeData.T = trade.T;
        tradeData.v = trade.v;
        // std::cout << "TradeFlowImbalance::setPublicTrade " << tradeData.T << " "
        //           << std::chrono::duration_cast<std::chrono::milliseconds>(
        //                      std::chrono::system_clock::now().time_since_epoch()).count()
        //           << std::endl;

        if (tradeData.v < minVolume) {
            continue;
        }

        shortWindow_.push_back(tradeData);
        baseWindow_.push_back(tradeData);
    }

    uint64_t now = std::chrono::duration_cast<std::chrono::milliseconds>(
            std::chrono::system_clock::now().time_since_epoch())
                           .count();
    if (now - lastCalcTime_ >= step) {
        checkActualityTime();

        calculateShort();
        calculateBase();
        checkSignal();

        logData();
        lastCalcTime_ = now;
    }
}

bool TradeFlowImbalance::hasSignal() {
    if (signal_.load() != Side_Unknown) {
        return true;
    }

    return false;
}

Side TradeFlowImbalance::getSignal() {
    return signal_.load();
}

void TradeFlowImbalance::setMidPrice(double price) {
    midPrice_.store(price);
}

void TradeFlowImbalance::checkActualityTime() {
    auto now = std::chrono::duration_cast<std::chrono::milliseconds>(
            std::chrono::system_clock::now().time_since_epoch());

    for (auto it = shortWindow_.begin(); it != shortWindow_.end();) {
        if ((*it).T < (now - shortTime).count()) {
            it = shortWindow_.erase(it);
        } else {
            ++it;
        }
    }

    for (auto it = baseWindow_.begin(); it != baseWindow_.end();) {
        if ((*it).T < (now - baseTime).count()) {
            it = baseWindow_.erase(it);
        } else {
            ++it;
        }
    }
}

void TradeFlowImbalance::calculateShort() {
    uint64_t now = std::chrono::duration_cast<std::chrono::milliseconds>(
            std::chrono::system_clock::now().time_since_epoch())
                           .count();

    std::array<double, shortIntervals> shortIntervalData {};
    std::array<double, shortIntervals> sumVolBuy {};
    std::array<double, shortIntervals> sumVolSell {};

    for (const auto &trade : shortWindow_) {
        int index = (trade.T - (now - shortTime.count())) / shortStep;
        if (index >= 0 && index < shortIntervals) {
            if (isBuy(trade)) {
                sumVolBuy[index] += trade.v;
            } else {
                sumVolSell[index] += trade.v;
            }
        }
    }

    for (int i = 0; i < shortIntervals; ++i) {
        double total = sumVolBuy[i] + sumVolSell[i];
        shortIntervalData[i] = (total < 1e-10) ? 0 : (sumVolBuy[i] - sumVolSell[i]) / total;
    }

    double avgNetFlow = 0.0;
    if (!shortIntervalData.empty()) {
        double sumNetFlow =
                std::accumulate(shortIntervalData.begin(), shortIntervalData.end(), 0.0);
        avgNetFlow = sumNetFlow / shortIntervalData.size();
    }

    netFlowShort_ = alpha * avgNetFlow + (1 - alpha) * netFlowShort_;
}

void TradeFlowImbalance::calculateBase() {
    uint64_t now = std::chrono::duration_cast<std::chrono::milliseconds>(
            std::chrono::system_clock::now().time_since_epoch())
                           .count();

    netFlowIntervalData_.clear();
    netFlowIntervalData_.resize(countIntervals, 0.0);
    sumVolBuy_.clear();
    sumVolBuy_.resize(countIntervals, 0.0);
    sumVolSell_.clear();
    sumVolSell_.resize(countIntervals, 0.0);

    for (const auto &trade : baseWindow_) {
        int index = (trade.T - (now - baseTime.count())) / step;
        if (index >= 0 && index < countIntervals) {
            if (isBuy(trade)) {
                sumVolBuy_[index] += trade.v;
            } else {
                sumVolSell_[index] += trade.v;
            }
        }
    }

    // Теперь для каждого интервала считаем netFlow
    for (int i = 0; i < countIntervals; ++i) {
        double total = sumVolBuy_[i] + sumVolSell_[i];
        netFlowIntervalData_[i] = (total < 1e-10) ? 0 : (sumVolBuy_[i] - sumVolSell_[i]) / total;
    }

    mu_ = std::accumulate(netFlowIntervalData_.begin(), netFlowIntervalData_.end(), 0.0) /
            countIntervals;

    double sumDeltaSquare = 0.0;
    for (const auto &netFlow : netFlowIntervalData_) {
        sumDeltaSquare += pow(netFlow - mu_, 2);
    }
    sigma_ = sqrt(sumDeltaSquare / (countIntervals - 1));
}

void TradeFlowImbalance::checkSignal() {
    // if ((sigma_ < minSigma) || (sigma_ > maxSigma) || (shortWindow_.size() < minShortWinSize) ||
    //         (shortWindow_.size()) > maxShortWinSize) {
    //     signal_.store(Side_Unknown);
    //     zScore_ = 0.0;
    //     return;
    // }
    if ((sigma_ < minSigma) || (sigma_ > maxSigma)) {
        signal_.store(Side_Unknown);
        zScore_ = 0.0;
        return;
    }

    zScore_ = (netFlowShort_ - mu_) / sigma_;

    if (zScore_ >= tradeFlowCountSigmaBuy) {
        signal_.store(Side_Buy);
    } else if (zScore_ <= tradeFlowCountSigmaSell) {
        signal_.store(Side_Sell);
    } else {
        signal_.store(Side_Unknown);
    }
}

bool TradeFlowImbalance::isBuy(const SmallTradeData &trade) {
    if (trade.L == PublicTrade::TickDirection_PlusTick ||
            trade.L == PublicTrade::TickDirection_ZeroPlusTick) {
        return true;
    } else if (trade.L == PublicTrade::TickDirection_MinusTick ||
            trade.L == PublicTrade::TickDirection_ZeroMinusTick) {
        return false;
    }

    return false;
}

void TradeFlowImbalance::logData() {
    loger_.recordValue(std::chrono::duration_cast<std::chrono::milliseconds>(
            std::chrono::system_clock::now().time_since_epoch())
                               .count());
    loger_.recordValue(midPrice_.load());
    loger_.recordValue(netFlowShort_);
    loger_.recordValue(mu_);
    loger_.recordValue(sigma_);
    loger_.recordValue(zScore_);
    loger_.recordValue(signal_);
    loger_.recordValue(shortWindow_.size());
    loger_.recordValue(baseWindow_.size());
    loger_.recordValue(netFlowIntervalData_.size());
    loger_.endStr();
}

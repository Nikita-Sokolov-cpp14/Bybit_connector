#include "price_flow_divergence.h"

#include <algorithm>
#include <cctype>
#include <chrono>
#include <cmath>
#include <ctime>
#include <iostream>
#include <stdexcept>
#include <string_view>
#include <utility>
#include <vector>

namespace {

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

} // namespace

//! Основной вариант: TP 2.0% / SL 0.5% / hold 24h, без trailing-stop.
//! Консервативный вариант: TP 1.5% / SL 0.5% / hold 24h.
//! Параметры и источники сигнала соответствуют Python-research.

PriceFlowDivergence::PriceFlowDivergence(const PfdConfig &config, std::string regimeDataPath) :
config_(config),
regimeDataPath_(std::move(regimeDataPath)),
buyVolAccum_(0.0),
sellVolAccum_(0.0),
currentIntervalStart_(0),
lastRolledIntervalStart_(0),
intervalActive_(false),
hasRolledInterval_(false),
priceSeries_(config.windowSize + 1),
flowSeries_(config.windowSize + 1),
sigPxSeries_(config.volWindow > 0 ? config.volWindow : 1),
logRetSeries_(config.vol24Window > 0 ? config.vol24Window : 1),
retSum_(0.0),
retSumSq_(0.0),
lastPrice_(0.0),
vol24_(0.0),
vol24Ok_(false),
lastVolIntervalStart_(0),
ema_(0.0),
emaInitialized_(false),
rsi_(config.rsiPeriod),
regime_(),
currentDayStart_(0),
dayOpen_(0.0),
dayHigh_(0.0),
dayLow_(0.0),
dayClose_(0.0),
dayActive_(false),
rawSignalSeries_(config.confirmIntervals > 0 ? config.confirmIntervals : 1),
priceVwap_(0.0),
tr_(0.0),
sigPx_(0.0),
stdFlow_(0.0),
pz_(0.0),
intz_(0.0),
comb_(0.0),
volRatio_(0.0),
volOk_(false),
signal_(Side_Unknown),
loger_(config.logPath) {
    loger_.recordValue("ts");
    //! Имя колонки сохранено для совместимости decoder_PFD.py.
    //! Теперь здесь last-second VWAP, как в research, а не mid-price.
    loger_.recordValue("mid_price");
    loger_.recordValue("pz");
    loger_.recordValue("intz");
    loger_.recordValue("comb");
    loger_.recordValue("tr");
    loger_.recordValue("sig_px");
    loger_.recordValue("std_flow");
    loger_.recordValue("vol_ratio");
    loger_.recordValue("vol24");
    //! RSI на закрытых барах timeframe из [RSI].timeframeMs.
    loger_.recordValue("rsi");
    loger_.recordValue("regime");
    loger_.recordValue("signal");
    loger_.endStr();

    if (config_.regimeGate != PfdRegimeGate::None) {
        //! Текущий незавершённый день не должен влиять на режим сегодня:
        //! строки с датой >= сегодняшней UTC-даты пропускаются.
        std::string today;
        const std::time_t now = std::time(nullptr);
        if (const std::tm *utc = std::gmtime(&now)) {
            char buffer[11] = {};
            if (std::strftime(buffer, sizeof(buffer), "%Y-%m-%d", utc) > 0) {
                today = buffer;
            }
        }

        if (!regime_.loadCsv(regimeDataPath_, today)) {
            std::cerr << "WARNING: regime seed not found or unreadable: " << regimeDataPath_
                      << std::endl;
            throw std::runtime_error("regime seed is required");
        }
        if (regime_.days() < 61) {
            std::cerr << "WARNING: regime seed is too short: " << regime_.days()
                      << " completed days, need at least 61" << std::endl;
            throw std::runtime_error("regime seed is too short");
        }

        //! Если в seed есть строка за сегодня (partial из live-лога),
        //! используем её как начало сегодняшнего дневного бара. В состояние
        //! автомата она попадёт только после завершения дня.
        double dayOpen = 0.0;
        double dayHigh = 0.0;
        double dayLow = 0.0;
        double dayClose = 0.0;
        if (!today.empty() &&
                regime_.loadTodayRow(regimeDataPath_, today, dayOpen, dayHigh, dayLow, dayClose)) {
            const auto nowUs = std::chrono::duration_cast<std::chrono::microseconds>(
                    std::chrono::system_clock::now().time_since_epoch())
                                       .count();
            const uint64_t nowMs = static_cast<uint64_t>(nowUs / 1000);
            currentDayStart_ = (nowMs / 86400000ULL) * 86400000ULL;
            dayOpen_ = dayOpen;
            dayHigh_ = dayHigh;
            dayLow_ = dayLow;
            dayClose_ = dayClose;
            dayActive_ = true;
            std::cout << "regime: seeded partial day " << today << " open=" << dayOpen_
                      << " high=" << dayHigh_ << " low=" << dayLow_ << " close=" << dayClose_
                      << std::endl;
        } else {
            std::cout << "regime: no partial row for today " << today
                      << "; today's OHLC will start from the first live interval" << std::endl;
        }
    }
}

void PriceFlowDivergence::setPublicTrade(const PublicTrade &publicTrade) {
    if (publicTrade.ts == 0 || publicTrade.data.empty()) {
        return;
    }

    bool hasValidTrade = false;
    for (const auto &trade : publicTrade.data) {
        if (std::isfinite(trade.p) && std::isfinite(trade.v) && trade.p > 0.0 && trade.v >= 0.0) {
            hasValidTrade = true;
            break;
        }
    }
    if (!hasValidTrade) {
        return;
    }

    std::lock_guard lock(aggregationMutex_);

    const uint64_t intervalStep =
            static_cast<uint64_t>(static_cast<uint64_t>(config_.intervalSec) * 1000ULL);
    const uint64_t intervalStart = (publicTrade.ts / intervalStep) * intervalStep;

    if (intervalActive_ && intervalStart < currentIntervalStart_) {
        //! Поздняя сделка уже закрытого интервала. Research не пересчитывает
        //! ранее выданный live-сигнал, поэтому такой пакет пропускаем.
        return;
    }

    if (intervalActive_ && intervalStart > currentIntervalStart_) {
        rollInterval();
        intervalActive_ = false;
    }

    if (!intervalActive_) {
        if (hasRolledInterval_ && intervalStart <= lastRolledIntervalStart_) {
            return;
        }
        currentIntervalStart_ = intervalStart;
        secondBars_.clear();
        buyVolAccum_ = 0.0;
        sellVolAccum_ = 0.0;
        intervalActive_ = true;
    }

    const uint64_t secondStart = (publicTrade.ts / 1000) * 1000;
    auto &second = secondBars_[secondStart];
    for (const auto &trade : publicTrade.data) {
        if (!std::isfinite(trade.p) || !std::isfinite(trade.v) || trade.p <= 0.0 || trade.v < 0.0) {
            continue;
        }

        second.priceVolume += trade.p * trade.v;
        second.volume += trade.v;

        if (!second.hasPrice) {
            second.high = trade.p;
            second.low = trade.p;
            second.first = trade.p;
            second.hasPrice = true;
        } else {
            second.high = std::max(second.high, trade.p);
            second.low = std::min(second.low, trade.p);
        }
        second.last = trade.p;

        const Side side = getTradeSide(trade);
        if (side == Side_Buy) {
            buyVolAccum_ += trade.v;
        } else if (side == Side_Sell) {
            sellVolAccum_ += trade.v;
        }
    }
}

void PriceFlowDivergence::advanceTime(uint64_t now) {
    std::lock_guard lock(aggregationMutex_);
    if (!intervalActive_ || now == 0) {
        return;
    }

    const uint64_t intervalStep =
            static_cast<uint64_t>(static_cast<uint64_t>(config_.intervalSec) * 1000ULL);
    const uint64_t intervalStart = (now / intervalStep) * intervalStep;
    if (intervalStart > currentIntervalStart_) {
        rollInterval();
        intervalActive_ = false;
    }
}

bool PriceFlowDivergence::hasSignal() {
    return signal_.load() != Side_Unknown;
}

Side PriceFlowDivergence::getSignal() {
    return signal_.load();
}

uint64_t PriceFlowDivergence::getSignalVersion() const {
    return signalVersion_.load(std::memory_order_relaxed);
}

bool PriceFlowDivergence::isRegimeAllowed() const {
    switch (config_.regimeGate) {
        case PfdRegimeGate::None:
            return true;
        case PfdRegimeGate::Short:
            return regime_.isShort();
        case PfdRegimeGate::Flat:
            return regime_.isFlat();
        case PfdRegimeGate::Long:
            return regime_.isLong();
        case PfdRegimeGate::Rebound:
            return regime_.isRebound();
    }
    return false;
}

void PriceFlowDivergence::rollInterval() {
    lastRolledIntervalStart_ = currentIntervalStart_;
    hasRolledInterval_ = true;

    priceVwap_ = 0.0;
    if (!secondBars_.empty()) {
        const auto &lastSecond = secondBars_.rbegin()->second;
        if (lastSecond.volume > 0.0) {
            priceVwap_ = lastSecond.priceVolume / lastSecond.volume;
        }
    }

    const double totalVol = buyVolAccum_ + sellVolAccum_;
    const double flow = totalVol > 1e-12 ? (buyVolAccum_ - sellVolAccum_) / totalVol : 0.0;

    double intervalOpen = priceVwap_;
    double intervalHigh = priceVwap_;
    double intervalLow = priceVwap_;
    double intervalClose = priceVwap_;
    bool hasIntervalPrice = false;
    for (const auto &[ts, second] : secondBars_) {
        if (!second.hasPrice) {
            continue;
        }
        if (!hasIntervalPrice) {
            intervalOpen = second.first;
            intervalHigh = second.high;
            intervalLow = second.low;
            hasIntervalPrice = true;
        } else {
            intervalHigh = std::max(intervalHigh, second.high);
            intervalLow = std::min(intervalLow, second.low);
        }
        intervalClose = second.last;
    }

    priceSeries_.push_back(priceVwap_);
    flowSeries_.push_back(flow);
    updateRealizedVolatility();
    updateTrendEma();
    updateDailyRegime(intervalOpen, intervalHigh, intervalLow, intervalClose);
    updateRsi(intervalClose);

    tr_ = 0.0;
    sigPx_ = 0.0;
    stdFlow_ = 0.0;
    pz_ = 0.0;
    intz_ = 0.0;
    comb_ = 0.0;

    //! До заполнения W+1 Python хранит sigPx=0 и включает его в rolling-медиану.
    if (priceSeries_.size() != priceSeries_.capacity()) {
        updateVolatilityRegime();
        checkSignal();
        return;
    }

    const size_t W = config_.windowSize;
    const double sqrtW = std::sqrt(static_cast<double>(W));

    tr_ = priceSeries_.back() / priceSeries_.front() - 1.0;

    double meanRet = 0.0;
    for (size_t i = priceSeries_.size() - W; i < priceSeries_.size(); ++i) {
        meanRet += priceSeries_[i] / priceSeries_[i - 1] - 1.0;
    }
    meanRet /= static_cast<double>(W);

    double sumDeltaSquare = 0.0;
    for (size_t i = priceSeries_.size() - W; i < priceSeries_.size(); ++i) {
        const double r = priceSeries_[i] / priceSeries_[i - 1] - 1.0;
        sumDeltaSquare += (r - meanRet) * (r - meanRet);
    }
    sigPx_ = std::sqrt(sumDeltaSquare / static_cast<double>(W - 1)) * sqrtW;

    //! Python: flow[i-W:i] - W предыдущих значений, текущий исключён.
    double meanFlow = 0.0;
    calcPreviousStats(flowSeries_, W, meanFlow, stdFlow_);

    updateVolatilityRegime();

    const bool pzOk = std::isfinite(sigPx_) && sigPx_ >= 1e-9;
    //! Как в research: stdFlow нужен только если intz реально входит в comb.
    const bool intzOk = config_.intzWeight == 0.0 || (std::isfinite(stdFlow_) && stdFlow_ >= 1e-9);
    if (!pzOk || !intzOk) {
        checkSignal();
        logData();
        return;
    }

    pz_ = tr_ / sigPx_;
    intz_ = config_.intzWeight == 0.0 ? 0.0 : meanFlow * sqrtW / stdFlow_;
    comb_ = config_.pzWeight * pz_ - config_.intzWeight * intz_;

    checkSignal();
    logData();
}

void PriceFlowDivergence::calcPreviousStats(const boost::circular_buffer<double> &buf, size_t count,
        double &mean, double &stdv) {
    mean = 0.0;
    stdv = 0.0;

    if (count < 1 || buf.size() < count + 1) {
        return;
    }

    const size_t begin = buf.size() - count - 1;
    const size_t end = buf.size() - 1;
    double sum = 0.0;
    for (size_t i = begin; i < end; ++i) {
        sum += buf[i];
    }
    mean = sum / count;

    double sumDeltaSquare = 0.0;
    for (size_t i = begin; i < end; ++i) {
        const double delta = buf[i] - mean;
        sumDeltaSquare += delta * delta;
    }
    stdv = std::sqrt(sumDeltaSquare / static_cast<double>(count - 1));
}

void PriceFlowDivergence::updateVolatilityRegime() {
    if (config_.volWindow < 2) {
        volOk_ = true;
        volRatio_ = 0.0;
        return;
    }

    //! pandas rolling в research видит нули до заполнения priceSeries W+1.
    sigPxSeries_.push_back(std::isfinite(sigPx_) ? sigPx_ : 0.0);
    volRatio_ = 0.0;

    if (sigPxSeries_.size() < sigPxSeries_.capacity()) {
        volOk_ = false;
        return;
    }

    std::vector<double> values(sigPxSeries_.begin(), sigPxSeries_.end());
    const size_t middle = values.size() / 2;
    std::nth_element(values.begin(), values.begin() + middle, values.end());
    double median = values[middle];
    if (values.size() % 2 == 0) {
        const double lower = *std::max_element(values.begin(), values.begin() + middle);
        median = 0.5 * (lower + median);
    }

    if (median > 0.0) {
        volRatio_ = sigPx_ / median;
    }
    volOk_ = median > 0.0 && volRatio_ >= config_.volRatioMin && volRatio_ <= config_.volRatioMax;
}

void PriceFlowDivergence::updateRealizedVolatility() {
    //! Как research: при разрыве > 1 часа окно vol24 начинается заново,
    //! чтобы не смешивать доходности до и после gap.
    constexpr uint64_t maxGapMs = 3600ULL * 1000ULL;
    if (lastVolIntervalStart_ != 0 && currentIntervalStart_ > lastVolIntervalStart_ + maxGapMs) {
        logRetSeries_.clear();
        retSum_ = 0.0;
        retSumSq_ = 0.0;
        lastPrice_ = 0.0;
    }
    lastVolIntervalStart_ = currentIntervalStart_;

    //! Лог-доходность текущего интервала; первый интервал и нулевые цены
    //! пропускаются, как NaN в pandas.
    if (priceVwap_ > 0.0 && lastPrice_ > 0.0) {
        const double logRet = std::log(priceVwap_ / lastPrice_);
        if (std::isfinite(logRet)) {
            if (logRetSeries_.full()) {
                const double old = logRetSeries_.front();
                retSum_ -= old;
                retSumSq_ -= old * old;
            }
            logRetSeries_.push_back(logRet);
            retSum_ += logRet;
            retSumSq_ += logRet * logRet;
        }
    }
    if (priceVwap_ > 0.0) {
        lastPrice_ = priceVwap_;
    }

    const size_t n = logRetSeries_.size();
    vol24_ = 0.0;
    vol24Ok_ = false;
    if (n < static_cast<size_t>(config_.vol24MinPeriods) || n < 2) {
        return;
    }

    //! sample std (ddof=1), затем annualized: sqrt(365*24*60).
    double variance =
            (retSumSq_ - retSum_ * retSum_ / static_cast<double>(n)) / static_cast<double>(n - 1);
    if (variance < 0.0) {
        variance = 0.0;
    }
    vol24_ = std::sqrt(variance) * std::sqrt(365.0 * 24.0 * 60.0);
    vol24Ok_ = std::isfinite(vol24_);
}

void PriceFlowDivergence::updateTrendEma() {
    if (config_.trendEmaSpan < 2) {
        ema_ = 0.0;
        emaInitialized_ = false;
        return;
    }
    if (!(priceVwap_ > 0.0)) {
        return;
    }
    //! pandas ewm(span, adjust=False): alpha = 2/(span+1), первое значение = init.
    const double alpha = 2.0 / (static_cast<double>(config_.trendEmaSpan) + 1.0);
    if (!emaInitialized_) {
        ema_ = priceVwap_;
        emaInitialized_ = true;
    } else {
        ema_ = alpha * priceVwap_ + (1.0 - alpha) * ema_;
    }
}

bool PriceFlowDivergence::trendAllows(Side side) const {
    if (config_.trendEmaSpan < 2 || !emaInitialized_ || side == Side_Unknown) {
        return true;
    }
    const double m = config_.trendStrengthMin;
    if (config_.trendMode == PfdTrendMode::Aligned) {
        if (side == Side_Buy) {
            return priceVwap_ >= ema_ * (1.0 + m);
        }
        return priceVwap_ <= ema_ * (1.0 - m);
    }
    //! Against: Buy ниже EMA, Sell выше EMA.
    if (side == Side_Buy) {
        return priceVwap_ <= ema_ * (1.0 - m);
    }
    return priceVwap_ >= ema_ * (1.0 + m);
}

bool PriceFlowDivergence::directionAllows(Side side) const {
    if (side == Side_Unknown) {
        return true;
    }
    switch (config_.direction) {
        case PfdDirection::Both:
            return true;
        case PfdDirection::Long:
            return side == Side_Buy;
        case PfdDirection::Short:
            return side == Side_Sell;
    }
    return true;
}

void PriceFlowDivergence::updateDailyRegime(double open, double high, double low, double close) {
    if (!(close > 0.0)) {
        return;
    }
    constexpr uint64_t dayMs = 86400ULL * 1000ULL;
    const uint64_t dayStart = (currentIntervalStart_ / dayMs) * dayMs;

    if (!dayActive_ || dayStart != currentDayStart_) {
        if (dayActive_) {
            regime_.onDailyBar(dayOpen_, dayHigh_, dayLow_, dayClose_);
        }
        currentDayStart_ = dayStart;
        dayOpen_ = open;
        dayHigh_ = high;
        dayLow_ = low;
        dayClose_ = close;
        dayActive_ = true;
        return;
    }

    dayHigh_ = std::max(dayHigh_, high);
    dayLow_ = std::min(dayLow_, low);
    dayClose_ = close;
}

void PriceFlowDivergence::updateRsi(double close) {
    if (!config_.rsiEnabled || !(close > 0.0) || config_.rsiTimeframeMs == 0) {
        return;
    }
    const uint64_t stepMs =
            static_cast<uint64_t>(static_cast<uint64_t>(config_.intervalSec) * 1000ULL);
    if (stepMs == 0) {
        return;
    }
    //! RSI-бар закрывается, когда конец текущего интервала совпадает
    //! с границей rsiTimeframeMs. RSI кормим только закрытыми барами.
    if ((currentIntervalStart_ + stepMs) % config_.rsiTimeframeMs == 0) {
        rsi_.onBarClose(close);
    }
}

void PriceFlowDivergence::checkSignal() {
    Side rawSignal = Side_Unknown;
    if (std::isfinite(comb_)) {
        if (comb_ >= config_.sigma) {
            rawSignal = Side_Buy;
        } else if (comb_ <= -config_.sigma) {
            rawSignal = Side_Sell;
        }
    }

    Side confirmedSignal = rawSignal;

    if (config_.confirmIntervals > 0) {
        if (rawSignalSeries_.size() < rawSignalSeries_.capacity()) {
            confirmedSignal = Side_Unknown;
        } else {
            for (const Side previous : rawSignalSeries_) {
                if (previous != rawSignal) {
                    confirmedSignal = Side_Unknown;
                    break;
                }
            }
        }
        rawSignalSeries_.push_back(rawSignal);
    }

    if (!trendAllows(confirmedSignal)) {
        confirmedSignal = Side_Unknown;
    }

    if (!volOk_) {
        confirmedSignal = Side_Unknown;
    }

    //! Фильтр: запрет входов при vol24 > pfdVol24Max.
    //! До warmup (360 доходностей = 6ч) vol24Ok_ = false -> входы запрещены.
    if (config_.vol24Max > 0.0) {
        if (!vol24Ok_ || !std::isfinite(vol24_) || vol24_ > config_.vol24Max) {
            confirmedSignal = Side_Unknown;
        }
    }

    if (!directionAllows(confirmedSignal)) {
        confirmedSignal = Side_Unknown;
    }

    //! RSI(14) на последнем закрытом 15m-баре: вход только при RSI < threshold.
    if (config_.rsiEnabled && !rsi_.allowsEntryBelow(config_.rsiThreshold)) {
        confirmedSignal = Side_Unknown;
    }

    //! Режимная привязка конфигурации (short/flat/long/rebound).
    if (!isRegimeAllowed()) {
        confirmedSignal = Side_Unknown;
    }

    signal_.store(confirmedSignal);
    signalVersion_.fetch_add(1, std::memory_order_relaxed);
}

Side PriceFlowDivergence::getTradeSide(const PublicTrade::Data &trade) const {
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

void PriceFlowDivergence::logData() {
    loger_.recordValue(currentIntervalStart_);
    loger_.recordValue(priceVwap_);
    loger_.recordValue(pz_);
    loger_.recordValue(intz_);
    loger_.recordValue(comb_);
    loger_.recordValue(tr_);
    loger_.recordValue(sigPx_);
    loger_.recordValue(stdFlow_);
    loger_.recordValue(volRatio_);
    loger_.recordValue(vol24_);
    loger_.recordValue(rsi_.value());
    loger_.recordValue(regime_.activeState());
    loger_.recordValue(static_cast<int>(signal_.load()));
    loger_.endStr();
}

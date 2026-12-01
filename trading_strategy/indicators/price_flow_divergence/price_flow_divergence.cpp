#include "price_flow_divergence.h"
#include "settings.h"

#include <algorithm>
#include <cctype>
#include <chrono>
#include <cmath>
#include <ctime>
#include <iostream>
#include <stdexcept>
#include <string_view>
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

PriceFlowDivergence::PriceFlowDivergence() :
buyVolAccum_(0.0),
sellVolAccum_(0.0),
currentIntervalStart_(0),
lastRolledIntervalStart_(0),
intervalActive_(false),
hasRolledInterval_(false),
priceSeries_(settings::pfdWindowSize + 1),
flowSeries_(settings::pfdWindowSize + 1),
sigPxSeries_(settings::pfdVolWindowSize > 0 ? settings::pfdVolWindowSize : 1),
logRetSeries_(settings::pfdVol24WindowSize),
retSum_(0.0),
retSumSq_(0.0),
lastPrice_(0.0),
vol24_(0.0),
vol24Ok_(false),
lastVolIntervalStart_(0),
ema_(0.0),
emaInitialized_(false),
rsi15_(),
regime_(),
currentDayStart_(0),
dayOpen_(0.0),
dayHigh_(0.0),
dayLow_(0.0),
dayClose_(0.0),
dayActive_(false),
rawSignalSeries_(settings::pfdConfirmIntervals > 0 ? settings::pfdConfirmIntervals : 1),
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
loger_("../log_files/price_flow_divergence.csv") {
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
    loger_.recordValue("rsi15");
    loger_.recordValue("regime");
    loger_.recordValue("signal");
    loger_.endStr();

    if (settings::regimeFilterEnabled) {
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

        if (!regime_.loadCsv(settings::regimeSeedPath, today)) {
            std::cerr << "FATAL: regime seed not found or unreadable: "
                      << settings::regimeSeedPath << std::endl;
            throw std::runtime_error("regime seed is required");
        }
        if (regime_.days() < 61) {
            std::cerr << "FATAL: regime seed is too short: " << regime_.days()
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
                regime_.loadTodayRow(settings::regimeSeedPath, today,
                        dayOpen, dayHigh, dayLow, dayClose)) {
            const auto nowUs = std::chrono::duration_cast<std::chrono::microseconds>(
                    std::chrono::system_clock::now().time_since_epoch()).count();
            const uint64_t nowMs = static_cast<uint64_t>(nowUs / 1000);
            currentDayStart_ = (nowMs / 86400000ULL) * 86400000ULL;
            dayOpen_ = dayOpen;
            dayHigh_ = dayHigh;
            dayLow_ = dayLow;
            dayClose_ = dayClose;
            dayActive_ = true;
            std::cout << "regime: seeded partial day " << today
                      << " open=" << dayOpen_ << " high=" << dayHigh_
                      << " low=" << dayLow_ << " close=" << dayClose_ << std::endl;
        } else {
            std::cout << "regime: no partial row for today " << today
                      << "; today's OHLC will start from the first live interval"
                      << std::endl;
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

    const uint64_t intervalStep = static_cast<uint64_t>(settings::pfdIntervalStep.count());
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

    const uint64_t intervalStep = static_cast<uint64_t>(settings::pfdIntervalStep.count());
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
    if (!secondBars_.empty()) {
        bool first = true;
        for (const auto &[ts, second] : secondBars_) {
            if (!second.hasPrice) {
                continue;
            }
            if (first) {
                intervalOpen = second.first;
                first = false;
            }
            intervalHigh = std::max(intervalHigh, second.high);
            intervalLow = std::min(intervalLow, second.low);
        }
        const auto &lastSecond = secondBars_.rbegin()->second;
        if (lastSecond.hasPrice) {
            intervalClose = lastSecond.last;
        }
    }

    priceSeries_.push_back(priceVwap_);
    flowSeries_.push_back(flow);
    updateRealizedVolatility();
    updateTrendEma();
    updateDailyRegime(intervalOpen, intervalHigh, intervalLow, intervalClose);
    updateRsi15(intervalClose);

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

    const size_t W = settings::pfdWindowSize;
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
    const bool intzOk = settings::pfdIntzWeight == 0.0 ||
            (std::isfinite(stdFlow_) && stdFlow_ >= 1e-9);
    if (!pzOk || !intzOk) {
        checkSignal();
        logData();
        return;
    }

    pz_ = tr_ / sigPx_;
    intz_ = settings::pfdIntzWeight == 0.0 ? 0.0 : meanFlow * sqrtW / stdFlow_;
    comb_ = settings::pfdPzWeight * pz_ - settings::pfdIntzWeight * intz_;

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
    if (settings::pfdVolWindowSize < 2) {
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
    volOk_ = median > 0.0 && volRatio_ >= settings::pfdVolRatioMin &&
            volRatio_ <= settings::pfdVolRatioMax;
}

void PriceFlowDivergence::updateRealizedVolatility() {
    //! Как research: при разрыве > 1 часа окно vol24 начинается заново,
    //! чтобы не смешивать доходности до и после gap.
    constexpr uint64_t maxGapMs = 3600ULL * 1000ULL;
    if (lastVolIntervalStart_ != 0 &&
            currentIntervalStart_ > lastVolIntervalStart_ + maxGapMs) {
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
    if (n < settings::pfdVol24MinPeriods || n < 2) {
        return;
    }

    //! sample std (ddof=1), затем annualized: sqrt(365*24*60).
    const double mean = retSum_ / static_cast<double>(n);
    double variance = (retSumSq_ - retSum_ * retSum_ / static_cast<double>(n)) /
            static_cast<double>(n - 1);
    if (variance < 0.0) {
        variance = 0.0;
    }
    vol24_ = std::sqrt(variance) * std::sqrt(365.0 * 24.0 * 60.0);
    vol24Ok_ = std::isfinite(vol24_);
}

void PriceFlowDivergence::updateTrendEma() {
    if (settings::pfdTrendEmaSpan < 2) {
        ema_ = 0.0;
        emaInitialized_ = false;
        return;
    }
    if (!(priceVwap_ > 0.0)) {
        return;
    }
    //! pandas ewm(span, adjust=False): alpha = 2/(span+1), первое значение = init.
    const double alpha = 2.0 / (static_cast<double>(settings::pfdTrendEmaSpan) + 1.0);
    if (!emaInitialized_) {
        ema_ = priceVwap_;
        emaInitialized_ = true;
    } else {
        ema_ = alpha * priceVwap_ + (1.0 - alpha) * ema_;
    }
}

bool PriceFlowDivergence::trendAllows(Side side) const {
    if (settings::pfdTrendEmaSpan < 2 || !emaInitialized_ || side == Side_Unknown) {
        return true;
    }
    const double m = settings::pfdTrendStrengthMin;
    if (settings::pfdTrendMode == settings::PfdTrendMode::Aligned) {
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
    switch (settings::pfdDirection) {
        case settings::PfdDirection::Both:
            return true;
        case settings::PfdDirection::Long:
            return side == Side_Buy;
        case settings::PfdDirection::Short:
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

void PriceFlowDivergence::updateRsi15(double close) {
    if (!(close > 0.0) || settings::rsiTimeframeMs == 0) {
        return;
    }
    const uint64_t stepMs = static_cast<uint64_t>(settings::pfdIntervalStep.count());
    if (stepMs == 0) {
        return;
    }
    //! 15m-бар закрывается, когда конец текущего интервала совпадает
    //! с границей 15m. RSI кормим только закрытыми барами.
    if ((currentIntervalStart_ + stepMs) % settings::rsiTimeframeMs == 0) {
        rsi15_.onBarClose(close);
    }
}

void PriceFlowDivergence::checkSignal() {
    Side rawSignal = Side_Unknown;
    if (std::isfinite(comb_)) {
        if (comb_ >= settings::pfdSigma) {
            rawSignal = Side_Buy;
        } else if (comb_ <= -settings::pfdSigma) {
            rawSignal = Side_Sell;
        }
    }

    Side confirmedSignal = rawSignal;

    if (settings::pfdConfirmIntervals > 0) {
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
    if (settings::pfdVol24Max > 0.0) {
        if (!vol24Ok_ || !std::isfinite(vol24_) || vol24_ > settings::pfdVol24Max) {
            confirmedSignal = Side_Unknown;
        }
    }

    if (!directionAllows(confirmedSignal)) {
        confirmedSignal = Side_Unknown;
    }

    //! RSI(14) на последнем закрытом 15m-баре: вход только при RSI < threshold.
    if (settings::rsiFilterEnabled && !rsi15_.allowsEntryBelow(settings::rsiEntryThreshold)) {
        confirmedSignal = Side_Unknown;
    }

    //! Режим ema_20_100_c3: торгуем только когда активен short.
    if (settings::regimeFilterEnabled && !regime_.isShort()) {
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
    loger_.recordValue(rsi15_.value());
    loger_.recordValue(regime_.activeState());
    loger_.recordValue(static_cast<int>(signal_.load()));
    loger_.endStr();
}

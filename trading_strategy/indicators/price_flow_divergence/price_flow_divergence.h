#pragma once

#include "data_structures/common_data.h"
#include "data_structures/public_trade.h"
#include "pfd_config.h"
#include "regime_ema.h"
#include "rsi14.h"

#include <atomic>
#include <cstdint>
#include <map>
#include <mutex>
#include <string>
#include <boost/circular_buffer.hpp>
#include "loger/loger.h"

/**
 * @brief Дивергенция цены и потока.
 * @details
 *  Один экземпляр обслуживает одну PfdConfig:
 *  - intz = mean(flow[i-W:i]) * sqrt(W) / std(flow[i-W:i]);
 *  - pz   = (price[i] / price[i-W] - 1) / (std(ret) * sqrt(W));
 *  - comb = pzWeight * pz - intzWeight * intz.
 *
 *  Сигнал:
 *   comb >= +sigma -> Buy; comb <= -sigma -> Sell.
 *  Далее применяются confirm, trend/vol/vol24, RSI, direction и regime gate
 *  из конфигурации.
 *
 *  Источники данных и агрегация соответствуют Python-research:
 *  - publicTrade.ts группирует сделки в 1-секундные бары;
 *  - цена интервала - VWAP последней доступной секунды;
 *  - интервалы - фиксированные UTC-бакеты intervalSec;
 *  - пустые интервалы не создаются;
 *  - sigPxSeries включает нулевые warmup-значения, как pandas rolling.
 */
class PriceFlowDivergence {
public:
    PriceFlowDivergence(const PfdConfig &config, std::string regimeDataPath);

    void setPublicTrade(const PublicTrade &publicTrade);

    //! Закрывает активный UTC-интервал при переходе now на следующий.
    //! Цена из стакана в индикатор не передаётся и в расчёте не участвует.
    void advanceTime(uint64_t now);

    bool hasSignal();

    Side getSignal();

    /**
     * @brief Версия сигнала. Увеличивается на каждом пересчёте интервала,
     * даже если значение сигнала не изменилось.
     * @details Нужна стратегии, чтобы отличать новый сигнал от повторного
     * чтения того же значения в цикле onMarketUpdate().
     */
    uint64_t getSignalVersion() const;

    const PfdConfig &config() const {
        return config_;
    }
    int activeRegime() const {
        return regime_.activeState();
    }
    bool isRegimeShort() const {
        return regime_.isShort();
    }
    bool isRegimeFlat() const {
        return regime_.isFlat();
    }
    //! Разрешён ли вход текущим дневным режимом для этой PFD-конфигурации.
    bool isRegimeAllowed() const;

private:
    PfdConfig config_;
    std::string regimeDataPath_;

    struct SecondAggregate {
        double priceVolume = 0.0;
        double volume = 0.0;
        double high = 0.0;
        double low = 0.0;
        double first = 0.0;
        double last = 0.0;
        bool hasPrice = false;
    };

    //! Накопленные объёмы за текущий интервал (для нормированного потока).
    double buyVolAccum_;
    double sellVolAccum_;

    //! Текущий фиксированный UTC-интервал и его 1-секундные бары.
    uint64_t currentIntervalStart_;
    uint64_t lastRolledIntervalStart_;
    bool intervalActive_;
    bool hasRolledInterval_;
    std::map<uint64_t, SecondAggregate> secondBars_;
    //! setPublicTrade и advanceTime могут вызываться из разных потоков.
    std::mutex aggregationMutex_;

    //! capacity = pfdWindowSize + 1: цены закрытия интервалов [t-W, t].
    boost::circular_buffer<double> priceSeries_;
    //! Нормированный поток ((buyVol - sellVol) / (buyVol + sellVol)) за интервал.
    boost::circular_buffer<double> flowSeries_;
    //! История sigPx для режимного фильтра волатильности, включая warmup-нули.
    boost::circular_buffer<double> sigPxSeries_;
    //! Лог-доходности 60s интервалов для vol24 (окно 1440 = 24ч).
    boost::circular_buffer<double> logRetSeries_;
    //! Скользящие суммы для быстрого расчёта std по logRetSeries_.
    double retSum_;
    double retSumSq_;
    double lastPrice_;
    double vol24_;
    bool vol24Ok_;
    //! Начало последнего интервала, учтённого в vol24 (для сброса на gap).
    uint64_t lastVolIntervalStart_;
    //! EMA цены интервалов для trend-фильтра.
    double ema_;
    bool emaInitialized_;
    //! RSI(period) на закрытых барах rsiTimeframeMs.
    Rsi14 rsi_;
    //! Дневной режим ema_20_100_c3.
    RegimeEma regime_;
    //! Агрегация текущего UTC-дня для режима.
    uint64_t currentDayStart_;
    double dayOpen_;
    double dayHigh_;
    double dayLow_;
    double dayClose_;
    bool dayActive_;
    //! История сырых сигналов для подтверждения (N предыдущих интервалов).
    boost::circular_buffer<Side> rawSignalSeries_;

    double priceVwap_;
    double tr_;
    double sigPx_;
    double stdFlow_;

    double pz_;
    double intz_;
    double comb_;
    double volRatio_;

    //! Разрешена ли торговля текущим режимом волатильности.
    bool volOk_;

    std::atomic<Side> signal_;
    std::atomic<uint64_t> signalVersion_ {0};

    Logger loger_;

    void rollInterval();

    //! W значений, заканчивающихся предыдущим интервалом (текущий исключён).
    void calcPreviousStats(const boost::circular_buffer<double> &buf, size_t count, double &mean,
            double &stdv);

    void updateVolatilityRegime();
    void updateRealizedVolatility();
    void updateTrendEma();
    void updateRsi(double close);
    void updateDailyRegime(double open, double high, double low, double close);
    bool trendAllows(Side side) const;
    bool directionAllows(Side side) const;
    void checkSignal();

    Side getTradeSide(const PublicTrade::Data &trade) const;

    void logData();
};

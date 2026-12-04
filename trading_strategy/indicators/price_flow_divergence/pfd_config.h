#pragma once

#include <cstdint>
#include <string>

/**
 * @brief Направление, разрешённое конфигурацией.
 */
enum class PfdDirection : uint8_t {
    Both = 0,
    Long = 1,
    Short = 2,
};

/**
 * @brief Режим trend-фильтра.
 */
enum class PfdTrendMode : uint8_t {
    Aligned = 0,
    Against = 1,
};

/**
 * @brief Какой дневной режим разрешает входы этой конфигурации.
 */
enum class PfdRegimeGate : uint8_t {
    None = 0,
    Short = 1,
    Flat = 2,
    Long = 3,
    Rebound = 4,
};

/**
 * @brief Полный набор параметров одной PFD-конфигурации.
 *
 * Один экземпляр PriceFlowDivergence обслуживает одну конфигурацию.
 * Стратегия выбирает конфигурацию по текущему режиму ema_20_100_c3.
 */
struct PfdConfig {
    std::string name;
    std::string logPath;

    int intervalSec;
    int windowSize;
    double sigma;

    double pzWeight;
    double intzWeight;
    int confirmIntervals;
    PfdDirection direction;

    PfdTrendMode trendMode;
    int trendEmaSpan;
    double trendStrengthMin;

    int volWindow;
    double volRatioMin;
    double volRatioMax;

    double vol24Max;
    int vol24Window;
    int vol24MinPeriods;

    bool rsiEnabled;
    int rsiPeriod;
    double rsiThreshold;
    //! Таймфрейм RSI в мс. Должен быть кратен intervalSec * 1000.
    int rsiTimeframeMs;

    PfdRegimeGate regimeGate;

    double takeProfit;
    double stopLoss;
    int64_t maxHoldMs;
};

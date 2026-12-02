#include <cstdint>
#include <iostream>
#include <chrono>

#include "trading_strategy/indicators/price_flow_divergence/pfd_config.h"

namespace settings {

//!< Глубина стакана для расчета дисбаланса.
static const size_t disbalanceDepthCalc = 20;

//!< Размер истории средней цены.
static const size_t historyMidPriceSize = 50;
static const size_t historyPublicTradeSize = 50;

static const double countSigmaBuy = 1.2;
static const double countSigmaSell = -1.2;

static const double inverseBuyDisbalance = 4.0;
static const double inverseSellDisbalance = 0.25;
static const size_t countInverseSignal = 1;
static const size_t countSignal = 1;

// OBI

//! Число тиков для накопления агрегированного дисбаланса. 1 тик = 20 мс по умолчанию.
static const size_t agregateCountObi = 50;
//! Размер данных с истории. 1 ячейка = 1 массив агрегированных данных за выбранное время.
static const size_t averrageAgrCount = 7200;
//! Размер окна prev агрегированных данных.
static const size_t obiAgrWindowSizePrev = 2700;

// Объем
static const double defaultQty = 0.005; // TODO: Пока для BTC

//! ============================================================================
//! PFD live variant S1 + RSI(14)<50 на 15m + short regime (adopted 2026-11-27).
//! TP 3.0%, SL 0.75%, максимальное удержание 48 часов, без trailing-stop.
//!
//! S1: interval=300s, W=60, sigma=2.0, comb = pz + intz,
//! direction=short, confirm=1, trend/vol off.
//! RSI: 15m, period 14, вход только при RSI < 50.
//! Regime: ema_20_100_c3, торгуем только в short-режиме.
//! ============================================================================
static const double coefTakeProfit = 3.0 / 100.0; // В долях. 3.0%
static const double coefStopLoss = 0.75 / 100.0; // В долях. 0.75%

//! 48 часов.
static const std::chrono::milliseconds tradeTimeOut = std::chrono::milliseconds(48 * 3600 * 1000);
static const uint8_t leverage = 50;

// Отступ лимитной цены для лимитного ордера при входе в сделку
static const double spaceToLimitPrice = 0.0001 / 100.0;

//! Минимальный шаг цены инструмента (Bybit instruments-info -> priceFilter.tickSize).
//! Для BTCUSDT linear сейчас 0.10. Если меняется символ/категория, значение
//! нужно брать из instruments-info, иначе биржа отклонит ордер по цене.
static const double priceTickSize = 0.1;

static const std::chrono::milliseconds waitOpenLimitOrderTime = std::chrono::milliseconds(5000);
static const std::chrono::milliseconds waitCloseLimitOrderTime = std::chrono::milliseconds(5000);

// TFI
static const std::chrono::milliseconds shortTime = std::chrono::milliseconds(180 * 1000);
static const std::chrono::milliseconds baseTime = std::chrono::milliseconds(900 * 1000);

static const double tradeFlowCountSigmaBuy = 0.65;
static const double tradeFlowCountSigmaSell = -0.65;

//! PFD-конфигурации. Один экземпляр PriceFlowDivergence на конфигурацию.
//! Стратегия выбирает конфигурацию по текущему режиму ema_20_100_c3:
//!   short -> S1_SHORT, flat -> F1T3_FLAT, иначе не торгуем.

//! S1: short flow fade + RSI(14)<50 on 15m.
inline const PfdConfig S1_SHORT{
    "S1_short",
    "../log_files/pfd_s1_short.csv",
    300, 60, 2.0,              // intervalSec, windowSize, sigma
    1.0, 1.0, 1,               // pzWeight, intzWeight, confirmIntervals
    PfdDirection::Short,
    PfdTrendMode::Aligned, 0, 0.0,
    0, 0.0, 1e9,               // volWindow, volRatioMin, volRatioMax
    0.0, 288, 72,              // vol24Max, vol24Window, vol24MinPeriods
    true, 14, 50.0, 900000,    // rsiEnabled, period, threshold, timeframeMs
    PfdRegimeGate::Short,
    0.03, 0.0075, 172800000,   // TP, SL, maxHoldMs (48h)
};

//! Путь к seed дневных баров для режима.
inline constexpr const char *regimeSeedPath = "../resources/regime_daily.csv";

//! F1-TP3: long flow fade in flat regime, без RSI.
inline const PfdConfig F1T3_FLAT{
    "F1t3_flat",
    "../log_files/pfd_f1t3_flat.csv",
    300, 360, 2.0,
    0.0, 1.0, 0,               // comb = -intz, confirm=0
    PfdDirection::Long,
    PfdTrendMode::Aligned, 0, 0.0,
    0, 0.0, 1e9,
    0.0, 288, 72,
    false, 14, 50.0, 900000,
    PfdRegimeGate::Flat,
    0.03, 0.0075, 172800000,
};

} // namespace settings

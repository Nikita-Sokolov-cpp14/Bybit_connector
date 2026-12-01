#include <cstdint>
#include <iostream>
#include <chrono>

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

//! PFD (Price-Flow Divergence), comb = pz_weight*pz - intz_weight*intz.
//! Текущий live S1 + RSI (2026-11-27):
//!   interval=300s, W=60, sigma=2.0, confirm=1,
//!   pz_weight=1.0, intz_weight=1.0 (comb = pz + intz),
//!   direction=short, shortOnly=true, trend/vol off,
//!   RSI 15m < 50, режим ema_20_100_c3 = short,
//!   TP=3.0%, SL=0.75%, hold=48h.
//!
//! C++ синхронизирован с research: publicTrade.ts группируется в 1s-бары,
//! цена интервала - VWAP последней доступной секунды, интервалы - фиксированные
//! UTC-бакеты. Flow для intz исключает текущий интервал: flow[i-W:i].

//! Шаг выборки индикатора.
static const std::chrono::milliseconds pfdIntervalStep = std::chrono::milliseconds(300 * 1000);
//! Число интервалов в окне W индикатора. 300 с * 60 = 5 часов.
static const size_t pfdWindowSize = 60;
//! Порог на comb (безразмерный комбо-сигнал).
//! Buy: comb >= +pfdSigma; Sell: comb <= -pfdSigma.
static const double pfdSigma = 2.0;

//! Веса компонентов: comb = pfdPzWeight*pz - pfdIntzWeight*intz.
//! S1: pz_weight=1.0, intz_weight=1.0 -> comb = pz + intz.
static const double pfdPzWeight = 1.0;
static const double pfdIntzWeight = 1.0;

//! Число предыдущих интервалов, на которых должен подтвердиться тот же
//! сырой сигнал. S1: confirm=1.
static const size_t pfdConfirmIntervals = 1;

//! Мастер-флаг: разрешены только шортовые сделки.
//! true = любые Buy-входы блокируются на уровне торговой логики
//! (дополнительно к pfdDirection=Short в индикаторе).
static const bool shortOnly = true;

//! Разрешённое направление входов.
enum class PfdDirection : uint8_t {
    Both = 0,
    Long = 1,
    Short = 2,
};
static constexpr PfdDirection pfdDirection = PfdDirection::Short;

//! Trend-фильтр по EMA цены интервалов.
//! Aligned: Buy выше EMA / Sell ниже EMA.
//! Against: Buy ниже EMA / Sell выше EMA (counter-trend).
enum class PfdTrendMode : uint8_t {
    Aligned = 0,
    Against = 1,
};
//! S1: trend-фильтр выключен.
static const size_t pfdTrendEmaSpan = 0;
static constexpr PfdTrendMode pfdTrendMode = PfdTrendMode::Against;
static const double pfdTrendStrengthMin = 0.0;

//! Режимный фильтр волатильности: текущий sigPx должен быть в диапазоне
//! [pfdVolRatioMin, pfdVolRatioMax] от rolling-медианы sigPx за
//! pfdVolWindowSize интервалов. 0 = фильтр выключен.
//! S1: vol_ratio filter выключен.
static const size_t pfdVolWindowSize = 0;
static const double pfdVolRatioMin = 0.0;
static const double pfdVolRatioMax = 1e9;

//! Фильтр реализованной волатильности за 24 часа (annualized).
//! vol24 = std(log-returns интервалов, window=pfdVol24WindowSize, ddof=1)
//!         * sqrt(365 * 24 * 60).
//! Входы запрещены, если vol24 > pfdVol24Max. 0 = фильтр выключен.
//! Warmup: нужно pfdVol24MinPeriods доходностей;
//! до этого сигналы подавляются, как в Python research (NaN -> no entry).
//! S1 interval=300s: 24h = 288 интервалов, warmup 6h = 72.
static const size_t pfdVol24WindowSize = 288;
static const size_t pfdVol24MinPeriods = 72;
static const double pfdVol24Max = 0.0; // off

//! --- RSI(14) на 15m: вход только при RSI < threshold ---------------------
static const bool rsiFilterEnabled = true;
static const size_t rsiPeriod = 14;
static const double rsiEntryThreshold = 50.0;
static const uint64_t rsiTimeframeMs = 900ULL * 1000ULL;

//! --- Дневной режим ema_20_100_c3: торгуем только в short ----------------
static const bool regimeFilterEnabled = true;
//! CSV с завершёнными дневными барами: date,open,high,low,close.
//! Нужен для прогрева 60 дней; без него live будет ждать 60 дней.
static constexpr const char *regimeSeedPath = "../resources/regime_daily.csv";

//! Warmup как в pandas research: pfdVolWindowSize значений sigPx, включая
//! нули до заполнения W+1 цен. Первая rolling-медиана доступна через
//! pfdVolWindowSize интервалов; до этого сигналы подавляются.

} // namespace settings

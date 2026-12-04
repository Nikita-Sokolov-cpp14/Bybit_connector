#pragma once

#include <cstddef>
#include <cstdint>
#include <string>
#include <vector>

#include "trading_strategy/indicators/price_flow_divergence/pfd_config.h"

/**
 * @brief Общие настройки приложения.
 *
 * @details Каталоги задаются в resources/app.ini. Все пути к конфигам,
 * логам и данным режима строятся по схеме:
 *   <base_dir>/<symbol>...
 * Поэтому добавление новой пары сводится к новому файлу
 * <config_dir>/<SYMBOL>.ini и записи символа в app.ini.
 */
struct AppConfig {
    std::string configPath;
    std::string configDir;
    std::string logDir;
    std::string regimeDir;
    std::string activeSymbol;
    std::vector<std::string> symbols;
};

/**
 * @brief Параметры инструмента, необходимые для корректного ордера.
 */
struct InstrumentConfig {
    std::string symbol;
    //! Шаг цены (Bybit instruments-info -> priceFilter.tickSize).
    double priceTickSize = 0.0;
    //! Шаг количества (lotSizeFilter.qtyStep). Пока не используется, но нужен
    //! для мультисимвольного режима.
    double qtyStep = 0.0;
    //! Минимальный размер ордера (lotSizeFilter.minOrderQty).
    double minOrderQty = 0.0;
    //! Размер позиции по умолчанию в базовой валюте.
    double defaultQty = 0.0;
    //! Плечо, передаваемое в запрос ордера.
    uint16_t leverage = 1;
};

/**
 * @brief Общие параметры жизненного цикла сделки.
 */
struct TradeConfig {
    //! Отступ лимитной цены при входе, в долях цены.
    double spaceToLimitPrice = 0.0;
    int64_t waitOpenLimitOrderMs = 5000;
    int64_t waitCloseLimitOrderMs = 5000;
};

/**
 * @brief Размеры history-буферов стратегии.
 */
struct StrategyConfig {
    std::size_t historyMidPriceSize = 50;
    std::size_t historyPublicTradeSize = 50;
};

/**
 * @brief Настройки фильтра RSI, общие для PFD-профилей.
 *
 * @details Профиль может переопределить включение через rsiEnabled.
 */
struct RsiConfig {
    bool enabled = false;
    int period = 14;
    double threshold = 50.0;
    int timeframeMs = 900000;
};

/**
 * @brief Источник дневных баров для определения режима.
 */
struct RegimeConfig {
    //! Полный путь к CSV с дневными барами.
    std::string dataPath;
};

/**
 * @brief Полная конфигурация одной торговой пары.
 */
struct SymbolConfig {
    std::string symbol;
    std::string configPath;

    InstrumentConfig instrument;
    TradeConfig trade;
    StrategyConfig strategy;
    RsiConfig rsi;
    RegimeConfig regime;

    //! PFD-профили пары. Каждый профиль привязан к режиму через regimeGate
    //! (none/short/flat/long/rebound). Количество профилей задаётся секциями
    //! [PFD_*] в конфиге пары.
    std::vector<PfdConfig> pfdProfiles;

    //! Каталог логов пары и полные пути к файлам.
    std::string logDir;
    std::string totalSignalsLogPath;
    std::string ordersLogPath;
    std::string tradesLogPath;
    std::string aggregated1sLogPath;
};

/**
 * @brief Конфигурация приложения и активной пары.
 */
struct TradingConfig {
    AppConfig app;
    SymbolConfig symbol;
};

/**
 * @brief Прочитать resources/app.ini.
 * @param path Путь к app.ini. Пустой — взять HFT_APP_CONFIG_PATH.
 */
AppConfig readAppConfig(const std::string &path = std::string());

/**
 * @brief Прочитать конфиг пары <app.configDir>/<symbol>.ini.
 */
SymbolConfig readSymbolConfig(const AppConfig &app, const std::string &symbol);

/**
 * @brief Прочитать app.ini и конфиг активной пары.
 */
TradingConfig readTradingConfig(const std::string &appConfigPath = std::string());

/**
 * @brief Прочитать конфиги всех пар из app.ini.
 * @details Подготовлено для будущего мультисимвольного режима.
 */
std::vector<SymbolConfig> readAllSymbolConfigs(const AppConfig &app);

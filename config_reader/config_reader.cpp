#include "config_reader.h"

#include <algorithm>
#include <cctype>
#include <filesystem>
#include <sstream>
#include <stdexcept>
#include <string_view>

#include <boost/property_tree/ini_parser.hpp>
#include <boost/property_tree/ptree.hpp>

#include "limits/limits.h"

namespace {

namespace pt = boost::property_tree;

std::string trim(std::string value) {
    while (!value.empty() && std::isspace(static_cast<unsigned char>(value.front()))) {
        value.erase(value.begin());
    }
    while (!value.empty() && std::isspace(static_cast<unsigned char>(value.back()))) {
        value.pop_back();
    }
    return value;
}

std::string normalizeSymbol(std::string value) {
    value = trim(std::move(value));
    std::transform(value.begin(), value.end(), value.begin(),
            [](unsigned char c) { return static_cast<char>(std::toupper(c)); });
    return value;
}

std::string joinPath(const std::string &base, const std::string &value) {
    if (value.empty()) {
        return base;
    }
    const std::filesystem::path path(value);
    if (path.is_absolute()) {
        return path.string();
    }
    return (std::filesystem::path(base) / path).lexically_normal().string();
}

bool parseBool(std::string value, bool fallback) {
    value = trim(std::move(value));
    std::transform(value.begin(), value.end(), value.begin(),
            [](unsigned char c) { return static_cast<char>(std::tolower(c)); });
    if (value == "1" || value == "true" || value == "yes" || value == "on") {
        return true;
    }
    if (value == "0" || value == "false" || value == "no" || value == "off") {
        return false;
    }
    return fallback;
}

template<typename T>
T readValue(const pt::ptree &section, const std::string &key, const T &fallback) {
    return section.get<T>(key, fallback);
}

bool readBool(const pt::ptree &section, const std::string &key, bool fallback) {
    const auto value = section.get_optional<std::string>(key);
    if (!value) {
        return fallback;
    }
    return parseBool(*value, fallback);
}

const pt::ptree &requireSection(const pt::ptree &root, const std::string &name) {
    const auto section = root.get_child_optional(name);
    if (!section) {
        throw std::runtime_error("config_reader: missing section [" + name + "]");
    }
    return *section;
}

std::vector<std::string> splitSymbols(const std::string &value) {
    std::vector<std::string> result;
    std::stringstream stream(value);
    std::string item;
    while (std::getline(stream, item, ',')) {
        item = normalizeSymbol(item);
        if (!item.empty() && std::find(result.begin(), result.end(), item) == result.end()) {
            result.push_back(item);
        }
    }
    return result;
}

PfdDirection parseDirection(const std::string &value) {
    std::string lowered = trim(value);
    std::transform(lowered.begin(), lowered.end(), lowered.begin(),
            [](unsigned char c) { return static_cast<char>(std::tolower(c)); });
    if (lowered == "long" || lowered == "buy") {
        return PfdDirection::Long;
    }
    if (lowered == "short" || lowered == "sell") {
        return PfdDirection::Short;
    }
    return PfdDirection::Both;
}

PfdTrendMode parseTrendMode(const std::string &value) {
    std::string lowered = trim(value);
    std::transform(lowered.begin(), lowered.end(), lowered.begin(),
            [](unsigned char c) { return static_cast<char>(std::tolower(c)); });
    return lowered == "against" ? PfdTrendMode::Against : PfdTrendMode::Aligned;
}

PfdRegimeGate parseRegimeGate(const std::string &value) {
    std::string lowered = trim(value);
    std::transform(lowered.begin(), lowered.end(), lowered.begin(),
            [](unsigned char c) { return static_cast<char>(std::tolower(c)); });
    if (lowered == "short") {
        return PfdRegimeGate::Short;
    }
    if (lowered == "flat") {
        return PfdRegimeGate::Flat;
    }
    if (lowered == "long") {
        return PfdRegimeGate::Long;
    }
    if (lowered == "rebound") {
        return PfdRegimeGate::Rebound;
    }
    return PfdRegimeGate::None;
}

std::string readString(const pt::ptree &section, const std::string &key,
        const std::string &fallback) {
    return trim(section.get<std::string>(key, fallback));
}

PfdConfig readPfdProfile(const pt::ptree &root, const std::string &sectionName,
        const RsiConfig &rsi, const std::string &logDir, const std::string &defaultLogFile) {
    const pt::ptree &section = requireSection(root, sectionName);

    PfdConfig config;
    config.name = readString(section, "name", sectionName);
    const std::string logFile = readString(section, "logFile", defaultLogFile);
    config.logPath = joinPath(logDir, logFile);

    config.intervalSec = readValue<int>(section, "intervalSec", 300);
    config.windowSize = readValue<int>(section, "windowSize", 60);
    config.sigma = readValue<double>(section, "sigma", 2.0);

    config.pzWeight = readValue<double>(section, "pzWeight", 1.0);
    config.intzWeight = readValue<double>(section, "intzWeight", 1.0);
    config.confirmIntervals = readValue<int>(section, "confirmIntervals", 0);
    config.direction = parseDirection(readString(section, "direction", "both"));

    config.trendMode = parseTrendMode(readString(section, "trendMode", "aligned"));
    config.trendEmaSpan = readValue<int>(section, "trendEmaSpan", 0);
    config.trendStrengthMin = readValue<double>(section, "trendStrengthMin", 0.0);

    config.volWindow = readValue<int>(section, "volWindow", 0);
    config.volRatioMin = readValue<double>(section, "volRatioMin", 0.0);
    config.volRatioMax = readValue<double>(section, "volRatioMax", 1e9);

    config.vol24Max = readValue<double>(section, "vol24Max", 0.0);
    config.vol24Window = readValue<int>(section, "vol24Window", 288);
    config.vol24MinPeriods = readValue<int>(section, "vol24MinPeriods", 72);

    config.rsiEnabled = readBool(section, "rsiEnabled", rsi.enabled);
    config.rsiPeriod = rsi.period;
    config.rsiThreshold = rsi.threshold;
    config.rsiTimeframeMs = rsi.timeframeMs;

    config.regimeGate = parseRegimeGate(readString(section, "regimeGate", "none"));

    config.takeProfit = readValue<double>(section, "takeProfit", 0.03);
    config.stopLoss = readValue<double>(section, "stopLoss", 0.0075);
    config.maxHoldMs = readValue<int64_t>(section, "maxHoldMs", 172800000);

    if (config.intervalSec <= 0 || config.windowSize <= 0) {
        throw std::runtime_error("config_reader: invalid PFD profile [" + sectionName + "]");
    }
    if (config.rsiEnabled && (config.rsiPeriod <= 0 || config.rsiTimeframeMs <= 0)) {
        throw std::runtime_error("config_reader: invalid RSI settings in [" + sectionName + "]");
    }

    //! RSI строится только по закрытым барам. Бар RSI должен состоять из
    //! целого числа PFD-интервалов, иначе граница никогда не совпадёт.
    if (config.rsiEnabled) {
        const int64_t intervalMs = static_cast<int64_t>(config.intervalSec) * 1000;
        if (config.rsiTimeframeMs < intervalMs || config.rsiTimeframeMs % intervalMs != 0) {
            throw std::runtime_error(
                    "config_reader: [RSI].timeframeMs=" + std::to_string(config.rsiTimeframeMs) +
                    " must be a multiple of PFD intervalSec*1000=" + std::to_string(intervalMs) +
                    " for [" + sectionName + "]");
        }
    }

    return config;
}

} // namespace

AppConfig readAppConfig(const std::string &path) {
    AppConfig app;
    app.configPath = path.empty() ? appConfigPath : path;

    pt::ptree root;
    try {
        pt::read_ini(app.configPath, root);
    } catch (const std::exception &e) {
        throw std::runtime_error("config_reader: can't read " + app.configPath + ": " + e.what());
    }

    const pt::ptree &section = requireSection(root, "App");
    app.configDir = readString(section, "config_dir", "../resources/symbols");
    app.logDir = readString(section, "log_dir", "../log_files");
    app.regimeDir = readString(section, "regime_dir", "../resources/regime");

    app.symbols = splitSymbols(readString(section, "symbols", ""));
    const std::string singleSymbol = normalizeSymbol(readString(section, "symbol", ""));
    if (!singleSymbol.empty()) {
        //! symbol задаёт активную пару, даже если она уже есть в symbols.
        app.symbols.erase(std::remove(app.symbols.begin(), app.symbols.end(), singleSymbol),
                app.symbols.end());
        app.symbols.insert(app.symbols.begin(), singleSymbol);
    }
    if (app.symbols.empty()) {
        throw std::runtime_error(
                "config_reader: no symbol configured in [App] of " + app.configPath);
    }

    app.activeSymbol = app.symbols.front();
    return app;
}

SymbolConfig readSymbolConfig(const AppConfig &app, const std::string &symbolValue) {
    SymbolConfig config;
    config.symbol = normalizeSymbol(symbolValue);
    if (config.symbol.empty()) {
        throw std::runtime_error("config_reader: empty symbol");
    }

    config.configPath = joinPath(app.configDir, config.symbol + ".ini");

    pt::ptree root;
    try {
        pt::read_ini(config.configPath, root);
    } catch (const std::exception &e) {
        throw std::runtime_error(
                "config_reader: can't read " + config.configPath + ": " + e.what());
    }

    const pt::ptree &instrument = requireSection(root, "Instrument");
    config.instrument.symbol = config.symbol;
    config.instrument.priceTickSize = readValue<double>(instrument, "priceTickSize", 0.0);
    config.instrument.qtyStep = readValue<double>(instrument, "qtyStep", 0.0);
    config.instrument.minOrderQty = readValue<double>(instrument, "minOrderQty", 0.0);
    config.instrument.defaultQty = readValue<double>(instrument, "defaultQty", 0.0);
    config.instrument.leverage = readValue<uint16_t>(instrument, "leverage", 1);

    const pt::ptree &trade = requireSection(root, "Trade");
    config.trade.spaceToLimitPrice = readValue<double>(trade, "spaceToLimitPrice", 0.0);
    config.trade.waitOpenLimitOrderMs = readValue<int64_t>(trade, "waitOpenLimitOrderMs", 5000);
    config.trade.waitCloseLimitOrderMs = readValue<int64_t>(trade, "waitCloseLimitOrderMs", 5000);

    const pt::ptree &strategy = requireSection(root, "Strategy");
    config.strategy.historyMidPriceSize =
            readValue<std::size_t>(strategy, "historyMidPriceSize", 50);
    config.strategy.historyPublicTradeSize =
            readValue<std::size_t>(strategy, "historyPublicTradeSize", 50);

    const pt::ptree &rsi = requireSection(root, "RSI");
    config.rsi.enabled = readBool(rsi, "enabled", false);
    config.rsi.period = readValue<int>(rsi, "period", 14);
    config.rsi.threshold = readValue<double>(rsi, "threshold", 50.0);
    config.rsi.timeframeMs = readValue<int>(rsi, "timeframeMs", 900000);

    const pt::ptree &regime = requireSection(root, "Regime");
    const std::string regimeFile = readString(regime, "dataFile", config.symbol + ".csv");
    config.regime.dataPath = joinPath(app.regimeDir, regimeFile);

    config.logDir = joinPath(app.logDir, config.symbol);
    std::error_code ec;
    std::filesystem::create_directories(config.logDir, ec);
    if (ec) {
        throw std::runtime_error(
                "config_reader: can't create log dir " + config.logDir + ": " + ec.message());
    }

    config.totalSignalsLogPath = joinPath(config.logDir, "total_signals.csv");
    config.ordersLogPath = joinPath(config.logDir, "orders.csv");
    config.tradesLogPath = joinPath(config.logDir, "trades.csv");
    config.aggregated1sLogPath = joinPath(config.logDir, "aggregated_1s.csv");

    //! Все секции [PFD_*] — профили индикатора. Так для разных пар можно
    //! задавать не только short/flat, но и long/rebound.
    for (const auto &entry : root) {
        const std::string &sectionName = entry.first;
        if (sectionName.rfind("PFD_", 0) != 0) {
            continue;
        }
        const std::string defaultLogFile = "pfd_" + sectionName.substr(4) + ".csv";
        config.pfdProfiles.push_back(
                readPfdProfile(root, sectionName, config.rsi, config.logDir, defaultLogFile));
    }
    if (config.pfdProfiles.empty()) {
        throw std::runtime_error("config_reader: no [PFD_*] profiles for " + config.symbol);
    }

    if (config.instrument.priceTickSize <= 0.0) {
        throw std::runtime_error(
                "config_reader: [Instrument].priceTickSize must be > 0 for " + config.symbol);
    }
    if (config.instrument.defaultQty <= 0.0) {
        throw std::runtime_error(
                "config_reader: [Instrument].defaultQty must be > 0 for " + config.symbol);
    }
    if (config.instrument.leverage == 0) {
        throw std::runtime_error(
                "config_reader: [Instrument].leverage must be > 0 for " + config.symbol);
    }

    return config;
}

TradingConfig readTradingConfig(const std::string &appConfigPathValue) {
    TradingConfig result;
    result.app = readAppConfig(appConfigPathValue);
    result.symbol = readSymbolConfig(result.app, result.app.activeSymbol);
    return result;
}

std::vector<SymbolConfig> readAllSymbolConfigs(const AppConfig &app) {
    std::vector<SymbolConfig> configs;
    configs.reserve(app.symbols.size());
    for (const std::string &symbol : app.symbols) {
        configs.push_back(readSymbolConfig(app, symbol));
    }
    return configs;
}

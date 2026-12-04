#include <exception>
#include <iostream>
#include <vector>

#include "connection_manager/connection_manager.h"
#include "config_reader/config_reader.h"
#include "p999_latency/check_latency.h"
#include "check_parsing/check_parsing.h"
#include "trading_strategy/imbalance_and_large/imbalance_and_large.h"

#ifdef _WIN32
#include <windows.h>
#endif

int main() {
#ifdef _WIN32
    // setlocale(LC_ALL, "russian");
    // Устанавливаем кодовую страницу консоли 65001 (UTF-8)
    SetConsoleOutputCP(65001);
    SetConsoleCP(65001);
    // Также можно установить локаль
    setlocale(LC_ALL, "ru_RU.UTF-8");
#endif

    std::cout << "hello" << std::endl;
    try {
        std::cout << "start" << std::endl;

        const AppConfig appConfig = readAppConfig();
        std::vector<SymbolConfig> configs;
        for (const std::string &symbol : appConfig.symbols) {
            try {
                configs.push_back(readSymbolConfig(appConfig, symbol));
            } catch (const std::exception &e) {
                std::cerr << "WARNING: symbol " << symbol << " skipped: " << e.what() << std::endl;
            }
        }
        if (configs.empty()) {
            std::cerr << "FATAL: no valid symbol configs" << std::endl;
            return 1;
        }

        ImbalanceAndLarge strategy(configs);
        const std::vector<SymbolConfig> &activeConfigs = strategy.activeConfigs();
        if (activeConfigs.empty()) {
            std::cerr << "FATAL: no symbols with valid regime data" << std::endl;
            return 1;
        }

        std::cout << "Trading symbols:";
        for (const SymbolConfig &config : activeConfigs) {
            std::cout << " " << config.symbol;
        }
        std::cout << std::endl;

        ConnectionManager connectionManager(activeConfigs);
        connectionManager.subscribeStrategy(&strategy);

        connectionManager.connect();

        std::this_thread::sleep_for(std::chrono::seconds(10));
        strategy.start(); // Запускает торговый поток

        std::cout << "Press Enter to stop..." << std::endl;
        std::cin.get();

        strategy.stop();
        std::cout << "end section" << std::endl;
    } catch (const std::exception &e) {
        std::cerr << "Фатальная ошибка: " << e.what() << std::endl;
        return 1;
    }
    // checkLatency();
    // checkParsing();
    return 0;
}

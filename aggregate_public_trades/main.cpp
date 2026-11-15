#include <iostream>

#ifdef _WIN32
#include <windows.h>
#endif

#include "aggregate_public_trades/aggregate_public_trades.h"

int main() {
#ifdef _WIN32
    // setlocale(LC_ALL, "russian");
    // Устанавливаем кодовую страницу консоли 65001 (UTF-8)
    SetConsoleOutputCP(65001);
    SetConsoleCP(65001);
    // Также можно установить локаль
    setlocale(LC_ALL, "ru_RU.UTF-8");
#endif
    return runAggregatePublicTrades();
}

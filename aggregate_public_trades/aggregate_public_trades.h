#pragma once

/**
 * @brief Долгоживущее приложение: принимает public trades по всем парам из
 * `resources/app.ini` и дописывает 1-секундные бары в
 * `log_files/<SYMBOL>/aggregated_1s.csv`.
 * @return 0 при штатном завершении.
 */
int runAggregatePublicTrades();

#pragma once

/**
 * @brief Долгоживущее приложение: принимает public trades и пишет
 * агрегированные 1-секундные бары в log_files/aggregated_1s.csv.
 * @return 0 при штатном завершении.
 */
int runAggregatePublicTrades();

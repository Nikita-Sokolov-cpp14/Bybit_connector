# Документация HFT

Проект: низколатентный коннектор и торговый робот для Bybit (BTCUSDT linear).

| Документ | Содержание |
|---|---|
| [architecture.md](architecture.md) | Слои, потоки, `io_context`, жизненный цикл соединений, путь данных и ордеров, логирование |
| [classes.md](classes.md) | Диаграмма классов, зоны ответственности, sequence-диаграммы |
| [strategy.md](strategy.md) | Индикатор Price-Flow Divergence, RSI/режим, конфигурации, состояние сделки |
| [tools.md](tools.md) | `aggregate_public_trades`, `check_place_orders`, замеры latency, CSV-логи, Python-research |

Быстрый старт — в корневом [README.md](../README.md).

## Соглашения

- Все торговые параметры собраны в `trading_strategy/settings.h`, конфигурации
  PFD — в `trading_strategy/indicators/price_flow_divergence/pfd_config.h`.
- Пути к конфигам и логам относительны рабочей директории: запуск из `build/`.
- Время в расчётах стратегии — UTC; в логах встречаются как UTC (мс), так и
  локальные мс (`ts_local_ms`).
- Временные метки Bybit — миллисекунды. `recvTimeMs - updatedTime` используется
  как оценка задержки доставки.

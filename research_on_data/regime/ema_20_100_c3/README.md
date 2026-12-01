# ema_20_100_c3 — дневная causal-разметка режимов

Спецификация варианта `ema_20_100_c3` из `regime_lsfb`: точные формулы,
конечный автомат, эталонные значения и референсная реализация для переноса
в C++. C++ исходников стратегии в этом checkout нет, поэтому документ
самодостаточен.

Вариант использован для short-фильтра в PFD-исследованиях: long/short/flat/
rebound по дням UTC, метка на день `t` известна до его начала. Именно из этой
разметки взято окно `2025-10-24 .. 2025-11-28` для walk-forward.

## 1. Входные данные

Дневные бары BTCUSDT по UTC-суткам, собранные из 1s-данных:

```
day_ms = ts_ms / 86_400_000              # целочисленное деление, UTC
open   = первая цена дня
high   = max(high) за день
low    = min(low) за день
close  = последняя цена дня (последний 1s-бар до 00:00 UTC)
```

- Ряд: **817 дней**, `2024-09-01 .. 2026-11-26`, пропущенных календарных
  дней нет.
- Пустые дни не синтезируются: если бы день отсутствовал, rolling-окна
  сдвинулись бы. В текущих данных такого нет.
- Для алгоритма нужны только `open/high/low/close` (объём и flow не
  используются).

Входной файл: `daily_ohlc_input.csv` (копия канонического
`../daily_ohlc.csv`, только нужные колонки).

## 2. Признаки

Все признаки на дне `t` используют данные **по день `t` включительно**.

### EMA

```
ema20[t]  = ewm(close, span=20,  adjust=False)
ema100[t] = ewm(close, span=100, adjust=False)
```

`pandas.ewm(span=N, adjust=False)` — это рекурсия с `alpha = 2/(N+1)` и
затравкой первым значением ряда:

```
alpha20  = 2/21  = 0.09523809523809523
alpha100 = 2/101 = 0.019801980198019802

ema[0] = close[0]
ema[t] = ema[t-1] + alpha * (close[t] - ema[t-1])
```

Важно: `alpha` именно `2/(N+1)`, а не `1/N`, и затравка — первый `close`,
а не SMA. Иначе значения разойдутся.

### Остальные признаки

```
ema100_slope[t] = (ema100[t] - ema100[t-10]) / close[t]
ret20[t]        = close[t] / close[t-20] - 1
ll20[t]         = min(low[t-19 .. t])                  # rolling(20, min_periods=5)
reb20[t]        = close[t] / ll20[t] - 1
atr14[t]        = mean(high-low, окно 14) / close[t]    # rolling(14, min_periods=5)
reb20_atr[t]    = reb20[t] / atr14[t]
```

- `atr14` — **не** true range: среднее `(high - low)` по окну 14 делится на
  **текущий** `close[t]` (а не среднее отношений `(high-low)/close`).
- `min_periods=5` у `ll20` и `atr14`: значения появляются после 5 дней,
  окно растёт до 20 / 14.
- Деление на ноль: `atr14 == 0` → `reb20_atr = NaN`; `close == 0`
  невозможно, но в C++ проверять.
- `ema100_slope` нормирован на `close[t]`, не на `ema100`.

## 3. Условия

```
long_cond  = (close > ema100) & (ema20 > ema100) & (ema100_slope > 0) & (ret20 >  0.04)
short_cond = (close < ema100) & (ema20 < ema100) & (ema100_slope < 0) & (ret20 < -0.04)
rebound_cond = (reb20_atr > 2.0) | (close > ema20)
```

- Все сравнения — **строгие** (`>`, `<`). Равенство не считается ни long,
  ни short.
- Любой `NaN` в выражении → `False` (в Python стоит `.fillna(False)`).
- `rebound_cond` — это «отскок»: либо цена уже далеко от 20-дневного минимума
  (`reb20_atr > 2`), либо просто выше EMA20.
- Порог `ret20` = 4% (`ret_thr=0.04`), порог отскока = 2 ATR
  (`rebound_atr=2.0`).

## 4. Конечный автомат

Состояния: `flat`, `long`, `short`, `rebound`. Параметры варианта:

```
confirm   = 3     # целевое состояние должно подтвердиться 3 дня подряд
min_dwell = 5     # после перехода состояние заблокировано на 5 дней
```

Начальное состояние — `flat`, `days_in_state = 0`, `pending = None`,
`count = 0`.

Псевдокод (точно соответствует `regime_lib._state_machine`):

```
for each day i:
    days_in_state += 1

    # 1) блокировка после перехода (flat не блокируется)
    if state != flat and days_in_state <= min_dwell:
        pending = None
        count = 0
        emit(state)
        continue

    # 2) целевое состояние
    if state == short:
        target = long      if long_cond
                 else rebound if rebound_cond
                 else short          # short «липкий»
    elif state == rebound:
        target = short     if short_cond
                 else long     if long_cond
                 else rebound  if rebound_cond
                 else flat
    elif state == long:
        target = short     if short_cond
                 else long     if long_cond
                 else flat
    else:  # flat
        target = long      if long_cond
                 else short if short_cond
                 else flat

    # 3) подтверждение перехода
    if target == state:
        pending = None
        count = 0
    else:
        if target == pending:
            count += 1
        else:
            pending = target
            count = 1
        if count >= confirm:
            state = target
            pending = None
            count = 0
            days_in_state = 1

    emit(state)
```

Ключевые свойства:

- **`short` липкий**: пока не появится `long_cond` или `rebound_cond`,
  состояние остаётся `short`, даже если `short_cond` уже false. Поэтому
  short-режимы длинные.
- **`rebound` может следовать только за `short`**: из `flat` и `long` в
  `rebound` не переходят.
- **`min_dwell`**: после перехода состояние нельзя сменить ещё 5 дней;
  смена возможна на 6-й день. `flat` — исключение, он может длиться 1 день.
- **`confirm`**: цель должна наблюдаться 3 дня подряд (счётчик включает
  текущий день). Если цель сменилась или совпала с текущим состоянием,
  счётчик сбрасывается.
- Автомат **не сбрасывается** на warmup: он работает с первого дня, но
  выходные метки первых 60 дней принудительно `flat` (см. ниже). Это важно
  для точного совпадения.

## 5. Сдвиг метки и warmup

```
regime_close[t] = состояние автомата на закрытии дня t
regime[t]       = regime_close[t-1]        # метка известна до начала дня t
regime[0]       = flat
```

- Первые **60 дней** (`2024-09-01 .. 2024-10-30`) — warmup:
  `regime_close = flat` и `regime = flat`. Первая рабочая метка —
  `2024-10-31`.
- Для торговли используется `regime[t]`: она известна в `00:00 UTC` дня `t`
  (по закрытию предыдущего дня) и действует все сутки.
- `regime_close` — это состояние на закрытии дня; она нужна только для
  диагностики и проверки.

## 6. Пример перехода (начало short-режима 2025-10-24)

| date | close | ema20 | ema100 | slope % | ret20 % | reb/atr | long | short | reb | state | target | count | locked | regime_close | regime |
|---|---:|---:|---:|---:|---:|---:|:-:|:-:|:-:|---|---:|---:|:-:|---|---|
| 2025-10-20 | 110490.0 | 112904.8 | 112911.9 | −0.504 | −3.09 | 1.95 | 0 | 0 | 0 | flat | flat | 0 | 0 | flat | flat |
| 2025-10-21 | 108240.1 | 112460.6 | 112819.3 | −0.548 | −8.70 | 1.42 | 0 | 1 | 0 | flat | short | 1 | 0 | flat | flat |
| 2025-10-22 | 107522.8 | 111990.3 | 112714.5 | −0.677 | −10.76 | 1.27 | 0 | 1 | 0 | flat | short | 2 | 0 | flat | flat |
| **2025-10-23** | 110015.0 | 111802.2 | 112661.0 | −0.740 | −9.96 | 1.81 | 0 | 1 | 0 | flat | short | **3** | 0 | **short** | flat |
| **2025-10-24** | 110964.7 | 111722.4 | 112627.4 | −0.755 | −9.31 | 2.70 | 0 | 1 | 1 | short | — | 0 | 1 | short | **short** |
| 2025-10-25 | 111587.5 | 111709.6 | 112606.8 | −0.720 | −9.61 | 3.02 | 0 | 1 | 1 | short | — | 0 | 1 | short | short |
| 2025-10-26 | 114498.3 | 111975.2 | 112644.3 | −0.578 | −8.11 | 4.09 | 0 | 0 | 1 | short | — | 0 | 1 | short | short |

Что видно:

- `short_cond` держится 3 дня (21–23.10) → 23.10 на закрытии автомат
  переключается в `short`.
- Метка `regime` становится `short` только **24.10** — это и есть начало
  short-периода в `regime_periods.csv`.
- 24.10 `rebound_cond` уже true (`reb/atr = 2.70`), но состояние
  заблокировано `min_dwell` — без блокировки короткий отскок переключил бы
  режим в `rebound` через день. Это ключевая деталь для воспроизведения.

## 7. Граничные случаи

1. `NaN` в условиях → `False`; никаких исключений.
2. `close == ema100` → ни `long_cond`, ни `short_cond`.
3. `atr14 == 0` → `reb20_atr = NaN` → первая часть `rebound_cond` false,
   остаётся только `close > ema20`.
4. `ll20`/`atr14` валидны с 5-го дня (окно растёт).
5. `ret20` валиден с 21-го дня, `ema100_slope` — с 11-го.
6. Warmup (первые 60 дней) не останавливает автомат — только маскирует
   выход.
7. `flat` не подчиняется `min_dwell` и может длиться 1 день.
8. Автомат path-dependent: состояние нельзя вычислить только по текущим
   условиям, нужны `state`, `pending`, `count`, `days_in_state`.

## 8. Эталонные файлы и критерии приёмки

```
ema_20_100_c3/
  daily_ohlc_input.csv   # вход: 817 дней, date,open,high,low,close
  reference_daily.csv    # эталон: признаки, условия, warmup, regime_close, regime
  test_window_2025.csv   # 2025-08-01 .. 2025-11-30 (122 дня) для быстрой проверки
  regime_periods.csv     # эталонная таблица 44 периодов
  build_reference.py     # пересборка и сверка с каноническими файлами
```

Критерии:

- `regime_close` и `regime` совпадают **строко-в-строку** на всех 817 днях.
- `regime_periods.csv` совпадает по составу и датам (44 периода:
  15 flat, 10 long, 10 short, 9 rebound).
- Признаки (`ema20`, `ema100`, `ema100_slope`, `ret20`, `atr14`, `ll20`,
  `reb20`, `reb20_atr`) совпадают с точностью `1e-6` (относительно).
- Проверка на `test_window_2025.csv` — только для отладки признаков:
  EMA нельзя точно воспроизвести с середины ряда, полная сверка — на
  `daily_ohlc_input.csv` с самого начала.

`build_reference.py` при каждом запуске заново считает разметку и падает,
если она разошлась с каноническими `../daily_regimes_ema_20_100_c3.csv` и
`../regime_periods_ema_20_100_c3.csv`.

Референсный код из раздела 9 проверен на практике (g++ 13.3, C++17):
**817/817 дней, 0 расхождений** по `regime_close`/`regime` и по признакам
(допуск 1e-6).

## 9. Референсная реализация на C++

```cpp
#include <cmath>
#include <cstdint>
#include <deque>
#include <limits>

enum class Regime { kFlat, kLong, kShort, kRebound };

struct DailyBar {
    double open, high, low, close;
};

// Дневная causal-разметка ema_20_100_c3.
// Кормить по одному бару на календарный день UTC, начиная с первого дня ряда.
class Ema20_100_c3 {
public:
    static constexpr int    kConfirm  = 3;
    static constexpr int    kMinDwell = 5;
    static constexpr int    kWarmup   = 60;
    static constexpr double kRetThr   = 0.04;
    static constexpr double kRebAtr   = 2.0;
    static constexpr double kAlpha20  = 2.0 / 21.0;
    static constexpr double kAlpha100 = 2.0 / 101.0;

    struct Result {
        bool   warmup;        // первые 60 дней
        Regime regime_close;  // состояние на закрытии дня t
        Regime regime;        // метка дня t = regime_close[t-1]
    };

    Result on_day(const DailyBar& b) {
        ++day_;
        const bool first = (day_ == 1);
        const double nan = std::numeric_limits<double>::quiet_NaN();

        // --- EMA (затравка первым close) ---
        ema20_  = first ? b.close : ema20_  + kAlpha20  * (b.close - ema20_);
        ema100_ = first ? b.close : ema100_ + kAlpha100 * (b.close - ema100_);

        // --- окна ---
        close_hist_.push_back(b.close);
        if (close_hist_.size() > 21) close_hist_.pop_front();

        low_hist_.push_back(b.low);
        if (low_hist_.size() > 20) low_hist_.pop_front();

        atr_hist_.push_back(b.high - b.low);
        if (atr_hist_.size() > 14) atr_hist_.pop_front();

        ema100_hist_.push_back(ema100_);
        if (ema100_hist_.size() > 11) ema100_hist_.pop_front();

        // --- признаки ---
        const bool has_ret20 = (day_ > 20);
        const bool has_slope = (day_ > 10);
        const bool has_ll20  = (day_ >= 5);
        const bool has_atr   = (day_ >= 5);

        const double ret20 = has_ret20
            ? b.close / close_hist_.front() - 1.0 : nan;

        double ll20 = nan;
        if (has_ll20) {
            ll20 = low_hist_.front();
            for (double v : low_hist_) ll20 = std::min(ll20, v);
        }
        const double reb20 = std::isfinite(ll20) ? b.close / ll20 - 1.0 : nan;

        double atr14 = nan;
        if (has_atr && b.close != 0.0) {
            double s = 0.0; int n = 0;
            for (double v : atr_hist_) {
                if (std::isfinite(v)) { s += v; ++n; }
            }
            if (n > 0) atr14 = (s / n) / b.close;
        }
        const double reb20_atr = (std::isfinite(atr14) && atr14 > 0.0)
            ? reb20 / atr14 : nan;

        const double slope = has_slope
            ? (ema100_ - ema100_hist_.front()) / b.close : nan;

        // --- условия (NaN сравнения дают false) ---
        const bool long_cond =
            b.close > ema100_ && ema20_ > ema100_ &&
            slope > 0.0 && ret20 > kRetThr;

        const bool short_cond =
            b.close < ema100_ && ema20_ < ema100_ &&
            slope < 0.0 && ret20 < -kRetThr;

        const bool rebound_cond =
            (std::isfinite(reb20_atr) && reb20_atr > kRebAtr) ||
            (b.close > ema20_);

        // --- конечный автомат ---
        step(long_cond, short_cond, rebound_cond);

        const bool warm = (day_ <= kWarmup);
        const Regime rc = warm ? Regime::kFlat : state_;
        const Result out{warm, rc, prev_label_};
        prev_label_ = rc;
        return out;
    }

private:
    void step(bool long_cond, bool short_cond, bool rebound_cond) {
        ++days_in_state_;

        // flat не блокируется min_dwell
        if (state_ != Regime::kFlat && days_in_state_ <= kMinDwell) {
            has_pending_ = false;
            count_ = 0;
            return;
        }

        Regime target;
        switch (state_) {
            case Regime::kShort:
                target = long_cond ? Regime::kLong
                       : rebound_cond ? Regime::kRebound
                       : Regime::kShort;          // липкий short
                break;
            case Regime::kRebound:
                target = short_cond ? Regime::kShort
                       : long_cond ? Regime::kLong
                       : rebound_cond ? Regime::kRebound
                       : Regime::kFlat;
                break;
            case Regime::kLong:
                target = short_cond ? Regime::kShort
                       : long_cond ? Regime::kLong
                       : Regime::kFlat;
                break;
            default:  // kFlat
                target = long_cond ? Regime::kLong
                       : short_cond ? Regime::kShort
                       : Regime::kFlat;
                break;
        }

        if (target == state_) {
            has_pending_ = false;
            count_ = 0;
            return;
        }
        if (has_pending_ && target == pending_) {
            ++count_;
        } else {
            pending_ = target;
            has_pending_ = true;
            count_ = 1;
        }
        if (count_ >= kConfirm) {
            state_ = target;
            has_pending_ = false;
            count_ = 0;
            days_in_state_ = 1;
        }
    }

    Regime state_ = Regime::kFlat;
    Regime pending_ = Regime::kFlat;
    bool   has_pending_ = false;
    int    count_ = 0;
    int    days_in_state_ = 0;
    int    day_ = 0;

    double ema20_ = 0.0, ema100_ = 0.0;

    std::deque<double> close_hist_;    // до 21
    std::deque<double> low_hist_;      // до 20
    std::deque<double> atr_hist_;      // до 14
    std::deque<double> ema100_hist_;   // до 11
    Regime prev_label_ = Regime::kFlat;
};
```

Замечания по порту:

- `close_hist_.front()` при `day_ > 20` — это `close[t-20]` (размер 21).
- `ema100_hist_.front()` при `day_ > 10` — это `ema100[t-10]` (размер 11).
- `low_hist_`/`atr_hist_` хранят до 20/14 последних значений; `min`/`mean`
  по всем элементам совпадают с `rolling(...).min()/mean()` при
  `min_periods=5`.
- `days_in_state_` инкрементируется в начале дня; после перехода
  сбрасывается в 1. Это точная копия Python-логики.
- Не сбрасывайте автомат на warmup: первые 60 дней он должен отработать,
  иначе состояние на 61-й день будет другим.

## 10. Short-периоды (эталон)

| start | end | дней | return % | max DD % |
|---|---|---:|---:|---:|
| 2025-03-06 | 2025-03-23 | 18 | −4.30 | −12.61 |
| 2025-04-09 | 2025-04-15 | 7 | +1.22 | −3.68 |
| **2025-10-24** | **2025-11-28** | **36** | **−18.13** | **−26.02** |
| 2026-02-01 | 2026-02-08 | 8 | −8.64 | −20.10 |
| 2026-02-16 | 2026-02-22 | 7 | −1.82 | −3.54 |
| 2026-03-02 | 2026-03-12 | 11 | +2.44 | −9.22 |
| 2026-04-05 | 2026-04-11 | 7 | +5.81 | −1.20 |
| 2026-06-01 | 2026-06-15 | 15 | −7.15 | −14.76 |
| 2026-06-23 | 2026-07-05 | 13 | +1.47 | −6.52 |
| 2026-11-14 | 2026-11-26 | 13 | −5.57 | −9.80 |

Полная таблица — `regime_periods.csv` (44 периода).
Распределение дней по меткам: flat 374, long 184, short 135, rebound 124.

## 11. Чеклист интеграции в C++

1. [ ] Дневные бары по UTC: `day = ts/86_400_000`, close — последняя цена
       дня.
2. [ ] EMA20/EMA100: `alpha = 2/(N+1)`, затравка первым close.
3. [ ] `ema100_slope` — разница за 10 дней, нормированная на `close[t]`.
4. [ ] `ll20` (min low, окно 20, min 5), `atr14` = mean((high−low)/close,
       окно 14, min 5).
5. [ ] Условия строгие, NaN → false.
6. [ ] Конечный автомат: `confirm=3`, `min_dwell=5`, short липкий, rebound
       только из short, flat без блокировки.
7. [ ] Метка дня = состояние на закрытии предыдущего дня; warmup 60 дней =
       flat.
8. [ ] Сверить `regime_close`/`regime` на всех 817 днях и периоды.
9. [ ] Логировать `state`, `pending`, `count` при отладке — это ускоряет
       поиск расхождений.
10. [ ] Не добавлять synthetic-дни и не сбрасывать состояние на гэпах.

## 12. Файлы

```
research/out/regime_lsfb/ema_20_100_c3/
  README.md              # этот документ
  build_reference.py     # пересборка эталонов + сверка с каноническими файлами
  daily_ohlc_input.csv   # вход (817 дней)
  reference_daily.csv    # эталон: признаки, условия, метки
  test_window_2025.csv   # окно 2025-08-01..2025-11-30
  regime_periods.csv     # 44 периода

research/out/regime_lsfb/
  daily_ohlc.csv                              # канонический вход
  daily_regimes_ema_20_100_c3.csv             # каноническая разметка
  regime_periods_ema_20_100_c3.csv             # канонические периоды
  regime_lib.py                               # реализация (add_features/classify_ema)
```

Канонические файлы остаются на уровень выше; копии в этой папке — снимок для
автономного переноса. `build_reference.py` проверяет, что снимок совпадает с
каноникой.

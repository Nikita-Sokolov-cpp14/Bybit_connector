#pragma once

#include <algorithm>
#include <cmath>
#include <cstddef>
#include <deque>
#include <fstream>
#include <iostream>
#include <limits>
#include <sstream>
#include <string>

/**
 * @brief Дневной causal-режим ema_20_100_c3.
 *
 * Полностью повторяет research_on_data/regime/ema_20_100_c3:
 *  - EMA20/EMA100 (pandas ewm adjust=False, seed = первый close);
 *  - ema100_slope = (ema100[t] - ema100[t-10]) / close[t];
 *  - ret20, ll20 (min_periods=5), atr14 (mean(high-low)/close, min_periods=5);
 *  - условия long/short/rebound;
 *  - конечный автомат flat/long/short/rebound с confirm=3, min_dwell=5;
 *  - warmup 60 дней: regime_close = flat, метка regime для следующего дня;
 *  - regime[t] = regime_close[t-1].
 *
 * Кормить завершёнными UTC-днями по порядку. activeState() — режим,
 * который действует в текущий день (известен по закрытию предыдущего).
 */
class RegimeEma {
public:
    enum State : int {
        Flat = 0,
        Long = 1,
        Short = 2,
        Rebound = 3,
    };

    void onDailyBar(double open, double high, double low, double close) {
        (void)open;
        if (!(close > 0.0) || !(high >= low)) {
            return;
        }

        const double range = high - low;
        pushCapped(closes_, close, 21);
        pushCapped(lows_, low, 20);
        pushCapped(ranges_, range, 14);

        if (!emaInit_) {
            ema20_ = close;
            ema100_ = close;
            emaInit_ = true;
        } else {
            ema20_ += (2.0 / 21.0) * (close - ema20_);
            ema100_ += (2.0 / 101.0) * (close - ema100_);
        }
        pushCapped(ema100s_, ema100_, 11);

        double slope = nan();
        if (ema100s_.size() >= 11) {
            slope = (ema100_ - ema100s_.front()) / close;
        }

        double ret20 = nan();
        if (closes_.size() >= 21) {
            ret20 = close / closes_.front() - 1.0;
        }

        double ll20 = nan();
        if (lows_.size() >= 5) {
            ll20 = *std::min_element(lows_.begin(), lows_.end());
        }

        double atr14 = nan();
        if (ranges_.size() >= 5) {
            double sum = 0.0;
            for (const double value : ranges_) {
                sum += value;
            }
            atr14 = (sum / static_cast<double>(ranges_.size())) / close;
        }

        double reb20 = nan();
        if (std::isfinite(ll20) && ll20 > 0.0) {
            reb20 = close / ll20 - 1.0;
        }
        double reb20Atr = nan();
        if (std::isfinite(reb20) && std::isfinite(atr14) && atr14 > 0.0) {
            reb20Atr = reb20 / atr14;
        }

        const bool longCond = close > ema100_ && ema20_ > ema100_ &&
                slope > 0.0 && ret20 > 0.04;
        const bool shortCond = close < ema100_ && ema20_ < ema100_ &&
                slope < 0.0 && ret20 < -0.04;
        const bool reboundCond = (std::isfinite(reb20Atr) && reb20Atr > 2.0) ||
                close > ema20_;

        step(longCond, shortCond, reboundCond);

        //! regime[t] для следующего дня = regime_close[t].
        //! Первые 60 дней (t < 60) warmup -> flat.
        const int t = days_;
        active_ = (t < 60) ? Flat : state_;
        ++days_;
    }

    /**
     * @brief Загружает завершённые дневные бары из CSV.
     * @param skipFromDate ISO-дата (YYYY-MM-DD). Строки с датой >= этой
     *        пропускаются: текущий незавершённый день не должен влиять
     *        на режим, который действует сегодня.
     */
    bool loadCsv(const std::string &path, const std::string &skipFromDate = "") {
        std::ifstream file(path);
        if (!file) {
            return false;
        }

        std::string line;
        std::size_t rows = 0;
        while (std::getline(file, line)) {
            if (line.empty() || line.find("date") != std::string::npos) {
                continue;
            }
            std::stringstream ss(line);
            std::string date;
            std::string sOpen;
            std::string sHigh;
            std::string sLow;
            std::string sClose;
            if (!std::getline(ss, date, ',') ||
                    !std::getline(ss, sOpen, ',') ||
                    !std::getline(ss, sHigh, ',') ||
                    !std::getline(ss, sLow, ',') ||
                    !std::getline(ss, sClose, ',')) {
                continue;
            }
            const std::string day = date.size() >= 10 ? date.substr(0, 10) : date;
            if (!skipFromDate.empty() && day >= skipFromDate) {
                continue;
            }
            try {
                onDailyBar(std::stod(sOpen), std::stod(sHigh),
                        std::stod(sLow), std::stod(sClose));
                ++rows;
            } catch (...) {
                continue;
            }
        }
        return rows > 0;
    }

    /**
     * @brief Читает OHLC текущего незавершённого дня, не меняя состояние.
     * @return true, если строка за указанную дату найдена.
     */
    bool loadTodayRow(const std::string &path, const std::string &day,
            double &open, double &high, double &low, double &close) const {
        std::ifstream file(path);
        if (!file) {
            return false;
        }
        std::string line;
        while (std::getline(file, line)) {
            if (line.empty() || line.find("date") != std::string::npos) {
                continue;
            }
            std::stringstream ss(line);
            std::string date;
            std::string sOpen;
            std::string sHigh;
            std::string sLow;
            std::string sClose;
            if (!std::getline(ss, date, ',') ||
                    !std::getline(ss, sOpen, ',') ||
                    !std::getline(ss, sHigh, ',') ||
                    !std::getline(ss, sLow, ',') ||
                    !std::getline(ss, sClose, ',')) {
                continue;
            }
            const std::string rowDay = date.size() >= 10 ? date.substr(0, 10) : date;
            if (rowDay != day) {
                continue;
            }
            try {
                open = std::stod(sOpen);
                high = std::stod(sHigh);
                low = std::stod(sLow);
                close = std::stod(sClose);
                return true;
            } catch (...) {
                return false;
            }
        }
        return false;
    }

    bool isShort() const {
        return active_ == Short;
    }

    bool isFlat() const {
        return active_ == Flat;
    }

    int activeState() const {
        return active_;
    }

    int days() const {
        return days_;
    }

    static const char *stateName(int state) {
        switch (state) {
            case Flat:
                return "flat";
            case Long:
                return "long";
            case Short:
                return "short";
            case Rebound:
                return "rebound";
            default:
                return "unknown";
        }
    }

private:
    static double nan() {
        return std::numeric_limits<double>::quiet_NaN();
    }

    static void pushCapped(std::deque<double> &values, double value, std::size_t cap) {
        values.push_back(value);
        if (values.size() > cap) {
            values.pop_front();
        }
    }

    void step(bool longCond, bool shortCond, bool reboundCond) {
        ++daysInState_;

        //! 1) Блокировка после перехода (flat не блокируется).
        if (state_ != Flat && daysInState_ <= 5) {
            pending_ = Flat;
            pendingCount_ = 0;
            return;
        }

        //! 2) Целевое состояние.
        State target = Flat;
        switch (state_) {
            case Short:
                target = longCond ? Long : (reboundCond ? Rebound : Short);
                break;
            case Rebound:
                target = shortCond ? Short : (longCond ? Long :
                        (reboundCond ? Rebound : Flat));
                break;
            case Long:
                target = shortCond ? Short : (longCond ? Long : Flat);
                break;
            case Flat:
            default:
                target = longCond ? Long : (shortCond ? Short : Flat);
                break;
        }

        //! 3) Подтверждение перехода.
        if (target == state_) {
            pending_ = Flat;
            pendingCount_ = 0;
            return;
        }
        if (target == pending_) {
            ++pendingCount_;
        } else {
            pending_ = target;
            pendingCount_ = 1;
        }
        if (pendingCount_ >= 3) {
            state_ = target;
            pending_ = Flat;
            pendingCount_ = 0;
            daysInState_ = 1;
        }
    }

    std::deque<double> closes_;
    std::deque<double> lows_;
    std::deque<double> ranges_;
    std::deque<double> ema100s_;

    double ema20_ = 0.0;
    double ema100_ = 0.0;
    bool emaInit_ = false;

    int days_ = 0;
    State state_ = Flat;
    State active_ = Flat;
    State pending_ = Flat;
    int pendingCount_ = 0;
    int daysInState_ = 0;
};

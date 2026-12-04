#pragma once

#include <cmath>

/**
 * @brief RSI(14) по Уайлдеру с инициализацией как в research.
 *
 * Точная рекурсия:
 *   delta = close[i] - close[i-1]
 *   avg_gain = avg_gain + (gain - avg_gain) / 14
 *   avg_loss = avg_loss + (loss - avg_loss) / 14
 *   первое delta задаёт начальные avg_gain/avg_loss.
 *
 * Значение готово после 14 delta (15 баров).
 * Кормить только закрытыми барами выбранного таймфрейма
 * (например, 5m или 15m; задаётся в [RSI].timeframeMs).
 */
class Rsi14 {
public:
    explicit Rsi14(int period = 14) :
    period_(period > 0 ? period : 14) {
    }

    void onBarClose(double close) {
        if (!hasPrev_) {
            prevClose_ = close;
            hasPrev_ = true;
            return;
        }

        const double delta = close - prevClose_;
        prevClose_ = close;

        const double gain = delta > 0.0 ? delta : 0.0;
        const double loss = delta < 0.0 ? -delta : 0.0;

        if (deltas_ == 0) {
            avgGain_ = gain;
            avgLoss_ = loss;
        } else {
            avgGain_ += (gain - avgGain_) / static_cast<double>(period_);
            avgLoss_ += (loss - avgLoss_) / static_cast<double>(period_);
        }
        ++deltas_;
    }

    bool ready() const {
        return deltas_ >= period_;
    }

    double value() const {
        if (!ready()) {
            return std::nan("");
        }
        if (avgLoss_ == 0.0) {
            return avgGain_ > 0.0 ? 100.0 : 50.0;
        }
        return 100.0 - 100.0 / (1.0 + avgGain_ / avgLoss_);
    }

    bool allowsEntryBelow(double threshold) const {
        return ready() && value() < threshold;
    }

private:
    double prevClose_ = 0.0;
    double avgGain_ = 0.0;
    double avgLoss_ = 0.0;
    int deltas_ = 0;
    int period_ = 14;
    bool hasPrev_ = false;
};

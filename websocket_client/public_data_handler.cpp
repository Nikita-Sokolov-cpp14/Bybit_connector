#include "public_data_handler.h"
#include "p999_latency/check_latency.h"

#include <iostream>
#include <mutex>
#include <utility>

DECLARE_LATENCY_MEMBERS(1000)

namespace {

constexpr std::size_t maxArgsPerSubscription = 10;

std::string_view extractSymbol(std::string_view message) {
    const std::string_view topic = getFieldValue("topic", message);
    const std::size_t dot = topic.rfind('.');
    if (dot == std::string_view::npos) {
        return {};
    }
    return topic.substr(dot + 1);
}

} // namespace

PublicDataHandler::PublicDataHandler(net::io_context &ioc, ssl::context &sslCtx,
        StatusMessage *const statusMessage, const SymbolPublicDataMap &symbolData,
        const std::string_view userAgent) :
BaseWebSocketClient(ioc, sslCtx, userAgent),
statusParser_(statusMessage) {
    parsers_.reserve(symbolData.size());
    for (const auto &[symbol, data] : symbolData) {
        if (data.orderBook == nullptr || data.publicTrade == nullptr) {
            continue;
        }
        parsers_.emplace_back(symbol, data.orderBook, data.publicTrade);
    }
}

void PublicDataHandler::setDataCallbacks(SymbolCallback obCallback, SymbolCallback tradeCallback) {
    orderbookCallback_ = std::move(obCallback);
    tradeCallback_ = std::move(tradeCallback);
}

PublicDataHandler::SymbolParsers *PublicDataHandler::findParsers(std::string_view symbol) {
    for (SymbolParsers &parsers : parsers_) {
        if (parsers.symbol == symbol) {
            return &parsers;
        }
    }
    return nullptr;
}

// Обработчик завершения WebSocket handshake
void PublicDataHandler::onHandshake(beast::error_code ec) {
    if (ec) {
        std::cerr << "Ошибка WebSocket handshake: " << ec.message() << std::endl;
        scheduleReconnect();
        return;
    }

    std::cout << "WebSocket соединение установлено!" << std::endl;
    // Подписываемся на потоки данных Bybit
    subscribeToStreams();

    // Запускаем пинг-понг для поддержания соединения
    startPing();

    // Начинаем читать сообщения
    doRead();
}

// Отправка подписки на потоки данных
void PublicDataHandler::subscribeToStreams() {
    // Bybit принимает не больше 10 аргументов в одном subscribe-запросе.
    // На каждый символ приходится 2 аргумента: orderbook.50 и publicTrade.
    subscriptionMsgs_.clear();
    subscriptionIndex_ = 0;

    std::string args;
    std::size_t argsCount = 0;
    auto flush = [this, &args, &argsCount]() {
        if (args.empty()) {
            return;
        }
        subscriptionMsgs_.push_back("{\"op\":\"subscribe\",\"args\":[" + args + "]}");
        args.clear();
        argsCount = 0;
    };

    for (const SymbolParsers &parsers : parsers_) {
        if (argsCount + 2 > maxArgsPerSubscription) {
            flush();
        }
        if (!args.empty()) {
            args += ",";
        }
        args += "\"orderbook.50." + parsers.symbol + "\",\"publicTrade." + parsers.symbol + "\"";
        argsCount += 2;
    }
    flush();

    if (subscriptionMsgs_.empty()) {
        std::cerr << "PublicDataHandler: no symbols to subscribe" << std::endl;
        return;
    }

    sendNextSubscription();
}

void PublicDataHandler::sendNextSubscription() {
    if (subscriptionIndex_ >= subscriptionMsgs_.size()) {
        return;
    }

    const std::string &subscriptionMsg = subscriptionMsgs_[subscriptionIndex_];
    std::cout << "Отправляем подписку: " << subscriptionMsg << std::endl;

    auto self = static_cast<PublicDataHandler *>(shared_from_this().get());
    ws_.async_write(net::buffer(subscriptionMsg),
            [self](beast::error_code ec, std::size_t bytes) { self->onSubscribeSent(ec, bytes); });
}

// Обработчик отправки подписки
void PublicDataHandler::onSubscribeSent(beast::error_code ec, std::size_t bytesTransferred) {
    (void)bytesTransferred;
    if (ec) {
        std::cerr << "Ошибка отправки подписки: " << ec.message() << std::endl;
        scheduleReconnect();
        return;
    }

    ++subscriptionIndex_;
    if (subscriptionIndex_ < subscriptionMsgs_.size()) {
        sendNextSubscription();
        return;
    }

    std::cout << "Все подписки отправлены, ожидаем данные..." << std::endl;
}

// Асинхронное чтение сообщений
void PublicDataHandler::doRead() {
    // LATENCY_MEASURE_START()
    // Буфер для хранения полученных данных
    buffer_.clear();

    // Асинхронно читаем сообщение
    auto self = static_cast<PublicDataHandler *>(shared_from_this().get());
    ws_.async_read(buffer_, [self](beast::error_code ec, std::size_t bytesTransferred) {
        self->onRead(ec, bytesTransferred);
    });
}

// Обработчик полученных сообщений
void PublicDataHandler::onRead(beast::error_code ec, std::size_t bytesTransferred) {
    if (ec) {
        if (ec == websocket::error::closed) {
            std::cout << "onRead: WebSocket соединение закрыто нормально" << std::endl;
        } else if (ec == net::error::operation_aborted) {
            // Операция была отменена - вероятно, из-за закрытия соединения
            std::cout << "onRead: Операция чтения отменена" << std::endl;
            return; // Не планируем переподключение, оно уже запланировано
        } else {
            std::cerr << "onRead: Ошибка чтения: " << ec.message() << std::endl;
        }

        scheduleReconnect();
        return;
    }

    // Преобразуем полученные данные в строку
    message_ = beast::buffers_to_string(buffer_.data());
    messageView_ = message_;
    try {
        typeMessage_ = parseTypeMessage(messageView_.substr(0, maxTypeStrLen));
        switch (typeMessage_) {
            case TypeMessage_Orderbook: {
                SymbolParsers *parsers = findParsers(extractSymbol(messageView_));
                if (parsers == nullptr) {
                    std::cerr << "PublicDataHandler: unknown orderbook symbol" << std::endl;
                    break;
                }
                parsers->orderbookParser.setString(messageView_);
                parsers->orderbookParser.parse();
                if (orderbookCallback_) {
                    orderbookCallback_(parsers->symbol);
                }
                break;
            }
            case TypeMessage_PublicTrade: {
                SymbolParsers *parsers = findParsers(extractSymbol(messageView_));
                if (parsers == nullptr) {
                    std::cerr << "PublicDataHandler: unknown publicTrade symbol" << std::endl;
                    break;
                }
                parsers->publicTradeParser.setString(messageView_);
                parsers->publicTradeParser.parse();
                if (tradeCallback_) {
                    tradeCallback_(parsers->symbol);
                }
                break;
            }
            case TypeMessage_Status:
                statusParser_.setString(messageView_);
                statusParser_.parse();
                break;
            default:
                std::cout << "PublicDataHandler::onRead: Unknown message type " << messageView_
                          << std::endl;
                break;
        }
    } catch (const std::exception &e) {
        std::cerr << "Ошибка парсинга JSON: " << e.what() << std::endl;
        std::cout << "Сырые данные: " << messageView_ << std::endl;
    }

    // LATENCY_MEASURE_END()
    // READ_TIMER()
    // Продолжаем чтение следующих сообщений
    doRead();
}

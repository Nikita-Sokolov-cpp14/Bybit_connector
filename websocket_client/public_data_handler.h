#pragma once

#include "base_websocket_client.h"
#include "json_parser/orderbook_json_parser.h"
#include "json_parser/status_json_parser.h"
#include "json_parser/public_trade_json_parser.h"
#include "data_structures/orderbook.h"
#include "data_structures/status_message.h"
#include "data_structures/public_trade.h"

#include <cstddef>
#include <functional>
#include <string>
#include <string_view>
#include <unordered_map>
#include <utility>
#include <vector>

/**
 * @brief Указатели на per-symbol структуры публичных данных.
 */
struct SymbolPublicData {
    OrderBook *orderBook = nullptr;
    PublicTrade *publicTrade = nullptr;
};

using SymbolPublicDataMap = std::unordered_map<std::string, SymbolPublicData>;

// Класс WebSocket клиента для Bybit
class PublicDataHandler : public BaseWebSocketClient {
public:
    using SymbolCallback = std::function<void(const std::string &)>;

    // Конструктор: инициализируем все необходимые компоненты
    PublicDataHandler(net::io_context &ioc, ssl::context &sslCtx,
            StatusMessage *const statusMessage, const SymbolPublicDataMap &symbolData,
            const std::string_view userAgent);

    void setDataCallbacks(SymbolCallback obCallback, SymbolCallback tradeCallback);

private:
    struct SymbolParsers {
        SymbolParsers(std::string symbolValue, OrderBook *const orderBook,
                PublicTrade *const publicTrade) :
        symbol(std::move(symbolValue)),
        orderbookParser(orderBook),
        publicTradeParser(publicTrade) {
        }

        std::string symbol;
        OrderBookJsonParser orderbookParser;
        PublicTradeJsonParser publicTradeParser;
    };

    // Обработчик завершения WebSocket handshake
    void onHandshake(beast::error_code ec) override;

    // Отправка подписки на потоки данных
    void subscribeToStreams() override;

    // Обработчик отправки подписки
    void onSubscribeSent(beast::error_code ec, std::size_t bytesTransferred) override;

    // Асинхронное чтение сообщений
    void doRead() override;

    // Обработчик полученных сообщений
    void onRead(beast::error_code ec, std::size_t bytesTransferred) override;

    SymbolParsers *findParsers(std::string_view symbol);
    void sendNextSubscription();

private:
    StatusJsonParser statusParser_;
    std::vector<SymbolParsers> parsers_;
    std::vector<std::string> subscriptionMsgs_;
    std::size_t subscriptionIndex_ = 0;
    SymbolCallback orderbookCallback_;
    SymbolCallback tradeCallback_;
};

#include "connection_manager.h"
#include "trading_strategy/base_trading_strategy.h"

ConnectionManager::ConnectionManager(const std::vector<SymbolConfig> &configs) :
configs_(configs),
authConfig_(readAuthConfig()),
connectionConfig_(readConnectionConfig()),
sslCtx_(createSSLContext()),
messages_(&positionHFT_, &executionFast_, &orderHFT_, &walletHFT_) {
    for (const SymbolConfig &config : configs_) {
        auto data = std::make_unique<SymbolMarketData>();
        publicTargets_.emplace(config.symbol,
                SymbolPublicData {&data->orderBook, &data->publicTrade});
        symbolData_.emplace(config.symbol, std::move(data));
    }

    publicDataHandler_ = std::make_shared<PublicDataHandler>(publicIoc_, sslCtx_, &statusMessage_,
            publicTargets_, "bybit-HFT-client");
    privateDataHandler_ = std::make_shared<PrivateDataHandler>(privateIoc_, sslCtx_,
            authConfig_.apiKey, authConfig_.apiSecret, messages_, "Bybit-PrivateData/1.0");
    orderSender_ = std::make_shared<OrderSender>(orderSenderIoc_, sslCtx_, authConfig_.apiKey,
            authConfig_.apiSecret, "Bybit-HFT-OrderSender/1.0");

    std::cout << "ConnectionManager constructor, symbols=" << symbolData_.size() << std::endl;
    setOrderSenderResultCallback();
}

ConnectionManager::~ConnectionManager() {
    std::cout << "ConnectionManager destructor " << std::endl;

    publicIoc_.stop();
    privateIoc_.stop();
    orderSenderIoc_.stop();

    if (publicThread_ && publicThread_->joinable()) {
        publicThread_->join();
    }
    if (privateThread_ && privateThread_->joinable()) {
        privateThread_->join();
    }
    if (orderSenderThread_ && orderSenderThread_->joinable()) {
        orderSenderThread_->join();
    }

    // Обнулить указатель
    tradingStrategy_.store(nullptr);
}

void ConnectionManager::connect() {
    net::post(publicIoc_, [this]() {
        publicDataHandler_->connect(connectionConfig_.host, connectionConfig_.port,
                connectionConfig_.targetPublic);
    });
    setPublicReconnectCallback();
    setupPublicDataCallbacks();

    net::post(privateIoc_, [this]() {
        privateDataHandler_->connect(connectionConfig_.host, connectionConfig_.port,
                connectionConfig_.targetPrivate);
    });
    //! TODO: для демо счета:
    // net::post(privateIoc_, [this]() {
    //     privateDataHandler_->connect("stream-demo.bybit.com", connectionConfig_.port,
    //             connectionConfig_.targetPrivate);
    // });

    setPrivateReconnectCallback();
    setupPrivateDataCallbacks();

    net::post(orderSenderIoc_, [this]() {
        orderSender_->connect(connectionConfig_.host, connectionConfig_.port,
                connectionConfig_.targetTrade);
    });
    //! TODO: для демо счета:
    // net::post(orderSenderIoc_, [this]() {
    //     orderSender_->connect("stream-demo.bybit.com", connectionConfig_.port,
    //             connectionConfig_.targetTrade);
    // });
    setOrderSenderReconnectCallback();

    publicThread_ = std::make_unique<std::jthread>([this]() { publicIoc_.run(); });
    privateThread_ = std::make_unique<std::jthread>([this]() { privateIoc_.run(); });
    orderSenderThread_ = std::make_unique<std::jthread>([this]() { orderSenderIoc_.run(); });
}

void ConnectionManager::reconnectOrderSender() {
    std::shared_ptr<OrderSender> newOrderSender = std::make_shared<OrderSender>(orderSenderIoc_,
            sslCtx_, authConfig_.apiKey, authConfig_.apiSecret, "Bybit-HFT-OrderSender/1.0");

    //! TODO: Очередь ордеров на отправку пропадает. А нужна ли она в новом подключении?
    // Подумать, нужно ли переносить очередь ордеров.

    {
        std::lock_guard lock(orderSenderMutex_);
        orderSender_ = std::move(newOrderSender);
    }
    setOrderSenderReconnectCallback();
    setOrderSenderResultCallback();
}

void ConnectionManager::reconnectPublicHandler() {
    std::shared_ptr<PublicDataHandler> newPublicHandler = std::make_shared<PublicDataHandler>(
            publicIoc_, sslCtx_, &statusMessage_, publicTargets_, "bybit-HFT-client");

    publicDataHandler_ = std::move(newPublicHandler);
    setPublicReconnectCallback();
    setupPublicDataCallbacks();
}

void ConnectionManager::reconnectPrivateHandler() {
    std::shared_ptr<PrivateDataHandler> newPrivateDataHandler =
            std::make_shared<PrivateDataHandler>(privateIoc_, sslCtx_, authConfig_.apiKey,
                    authConfig_.apiSecret, messages_, "Bybit-PrivateData/1.0");

    privateDataHandler_ = std::move(newPrivateDataHandler);
    setPrivateReconnectCallback();
    setupPrivateDataCallbacks();
}

bool ConnectionManager::isOrderSenderReady() {
    std::shared_ptr<OrderSender> orderSender;
    {
        std::lock_guard lock(orderSenderMutex_);
        orderSender = orderSender_;
    }
    return orderSender && orderSender->isAuthenticated();
}

bool ConnectionManager::placeOrder(const OrderRequest &orderRequest) {
    std::shared_ptr<OrderSender> orderSender;
    {
        std::lock_guard lock(orderSenderMutex_);
        orderSender = orderSender_;
    }
    if (!orderSender) {
        return false;
    }
    return orderSender->placeOrder(orderRequest);
}

void ConnectionManager::subscribeStrategy(BaseTradingStrategy *tradingStrategy) {
    tradingStrategy_.store(tradingStrategy);
    setStrategyOrderSender();
    setOrderSenderResultCallback();
}

ssl::context ConnectionManager::createSSLContext() {
    ssl::context ctx(ssl::context::tlsv12_client);
#ifdef _WIN32
    boost::system::error_code ec;
    ctx.load_verify_file("cacert.pem", ec);
    if (ec) {
        std::cerr << "Can't load cacert.pem: " << ec.message() << std::endl;
    }
#else
    ctx.set_default_verify_paths(); // загружаем системные CA сертификаты
#endif
    // Верифицируем сертификат сервера (обязательно для продакшена)
    ctx.set_verify_mode(ssl::verify_peer);
    // ctx.set_options(ssl::context::no_compression); // Для HFT
    return ctx;
}

void ConnectionManager::setPublicReconnectCallback() {
    publicDataHandler_->setReconnectCallback([this]() {
        std::cout << "setPublicReconnectCallback: in callback publicDataHandler_ " << std::endl;
        net::post(publicIoc_, [this]() {
            reconnectPublicHandler();
            // После создания нового хендлера - подключаем его
            publicDataHandler_->connect(connectionConfig_.host, connectionConfig_.port,
                    connectionConfig_.targetPublic);
        });
    });
}

void ConnectionManager::setPrivateReconnectCallback() {
    privateDataHandler_->setReconnectCallback([this]() {
        std::cout << "setPrivateReconnectCallback: in callback privateDataHandler_ " << std::endl;
        net::post(privateIoc_, [this]() {
            reconnectPrivateHandler();
            privateDataHandler_->connect(connectionConfig_.host, connectionConfig_.port,
                    connectionConfig_.targetPrivate);
        });
    });
}

void ConnectionManager::setOrderSenderReconnectCallback() {
    std::shared_ptr<OrderSender> orderSender;
    {
        std::lock_guard lock(orderSenderMutex_);
        orderSender = orderSender_;
    }
    if (!orderSender) {
        return;
    }

    orderSender->setReconnectCallback([this]() {
        std::cout << "setOrderSenderReconnectCallback: in callback orderSender_ " << std::endl;
        net::post(orderSenderIoc_, [this]() {
            reconnectOrderSender();
            std::shared_ptr<OrderSender> newOrderSender;
            {
                std::lock_guard lock(orderSenderMutex_);
                newOrderSender = orderSender_;
            }
            if (newOrderSender) {
                newOrderSender->connect(connectionConfig_.host, connectionConfig_.port,
                        connectionConfig_.targetTrade);
            }
        });
    });
}

void ConnectionManager::notifyOrderbookUpdate(const std::string &symbol) {
    const auto it = symbolData_.find(symbol);
    if (it == symbolData_.end()) {
        return;
    }

    //! TODO: Придумать решение без mutex
    std::lock_guard lg(it->second->orderBook.mt);
    BaseTradingStrategy *strategy = tradingStrategy_.load();
    if (strategy) {
        strategy->setOrderbook(symbol, it->second->orderBook);
    }
}

void ConnectionManager::notifyTradeUpdate(const std::string &symbol) {
    const auto it = symbolData_.find(symbol);
    if (it == symbolData_.end()) {
        return;
    }

    //! TODO: Придумать решение без mutex
    std::lock_guard lg(it->second->publicTrade.mt);
    BaseTradingStrategy *strategy = tradingStrategy_.load();
    if (strategy) {
        strategy->setPublicTradeData(symbol, it->second->publicTrade);
    }
}

void ConnectionManager::notifyOrderUpdate() {
    //! TODO: Придумать решение без mutex
    std::lock_guard lg(orderHFT_.mt);
    BaseTradingStrategy *strategy = tradingStrategy_.load();
    if (strategy) {
        const std::string symbol(orderHFT_.symbol);
        strategy->setOrder(symbol, orderHFT_);
    }
}

void ConnectionManager::notifyPositionUpdate() {
    std::lock_guard lg(positionHFT_.mt);
    BaseTradingStrategy *strategy = tradingStrategy_.load();
    if (strategy) {
        //! TODO: позиции пока не используются в торговой логике.
        // strategy->setPosition(std::string(positionHFT_.symbol), positionHFT_);
    }
}

void ConnectionManager::setupPublicDataCallbacks() {
    // Устанавливаем колбэки в PublicDataHandler
    publicDataHandler_->setDataCallbacks(
            // Колбэк для OrderBook
            [this](const std::string &symbol) { notifyOrderbookUpdate(symbol); },
            // Колбэк для PublicTrade
            [this](const std::string &symbol) { notifyTradeUpdate(symbol); });
}

void ConnectionManager::setupPrivateDataCallbacks() {
    privateDataHandler_->setDataCallbacks([this]() { notifyOrderUpdate(); },
            [this]() { notifyPositionUpdate(); });
}

void ConnectionManager::setStrategyOrderSender() {
    BaseTradingStrategy *strategy = tradingStrategy_.load();
    if (!strategy) {
        return;
    }

    strategy->setOrderSender(
            [this](const OrderRequest &orderRequest) { return placeOrder(orderRequest); });
}

void ConnectionManager::setOrderSenderResultCallback() {
    std::shared_ptr<OrderSender> orderSender;
    {
        std::lock_guard lock(orderSenderMutex_);
        orderSender = orderSender_;
    }
    if (!orderSender) {
        return;
    }

    orderSender->setOrderResultCallback([this](const OrderRequestResult &result) {
        BaseTradingStrategy *strategy = tradingStrategy_.load();
        if (strategy) {
            strategy->setOrderRequestResult(result);
        }
    });
}

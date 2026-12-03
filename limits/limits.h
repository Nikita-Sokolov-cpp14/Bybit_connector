#pragma once

#include <cstdint>
#include <string>

#ifndef HFT_AUTH_CONFIG_PATH
#define HFT_AUTH_CONFIG_PATH "../resources/auth.ini"
#endif

#ifndef HFT_CONNECTION_CONFIG_PATH
#define HFT_CONNECTION_CONFIG_PATH "../resources/connection.ini"
#endif

#ifndef HFT_APP_CONFIG_PATH
#define HFT_APP_CONFIG_PATH "../resources/app.ini"
#endif

//! Путь до файла конфигурации с данными для авторизации (api ключ и secret).
static const std::string authConfigPath = HFT_AUTH_CONFIG_PATH;
//! Путь до файла конфигурации с данными для подключения к бирже.
static const std::string connectionConfigPath = HFT_CONNECTION_CONFIG_PATH;
//! Путь до общего конфига приложения (активная пара и базовые каталоги).
static const std::string appConfigPath = HFT_APP_CONFIG_PATH;

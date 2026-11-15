#pragma once

#include <cstdint>
#include <string>

#ifndef HFT_AUTH_CONFIG_PATH
#define HFT_AUTH_CONFIG_PATH "../resources/auth.ini"
#endif

#ifndef HFT_CONNECTION_CONFIG_PATH
#define HFT_CONNECTION_CONFIG_PATH "../resources/connection.ini"
#endif

//! Путь до файла конфигурации с данными для авторизации (api ключ и secret).
static const std::string authConfigPath = HFT_AUTH_CONFIG_PATH;
//! Путь до файла конфигурации с данными для подключения к бирже.
static const std::string connectionConfigPath = HFT_CONNECTION_CONFIG_PATH;

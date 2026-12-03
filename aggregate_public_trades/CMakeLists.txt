cmake_minimum_required(VERSION 3.16)

get_filename_component(HFT_ROOT "${CMAKE_CURRENT_SOURCE_DIR}/.." ABSOLUTE)

# Поддержка двух режимов:
# 1) standalone:  cmake ..  из aggregate_public_trades/build
# 2) в составе общего проекта: add_subdirectory(aggregate_public_trades)
if(CMAKE_SOURCE_DIR STREQUAL CMAKE_CURRENT_SOURCE_DIR)
    project(aggregate_public_trades LANGUAGES CXX)

    set(CMAKE_CXX_STANDARD 23)
    set(CMAKE_CXX_STANDARD_REQUIRED ON)
    set(CMAKE_CXX_EXTENSIONS OFF)

    find_package(Boost REQUIRED COMPONENTS locale)
    find_package(OpenSSL REQUIRED)

    # Библиотеки проекта нужны и standalone-сборке.
    include_directories(${HFT_ROOT})

    add_subdirectory(${HFT_ROOT}/loger ${CMAKE_BINARY_DIR}/loger)
    add_subdirectory(${HFT_ROOT}/data_structures ${CMAKE_BINARY_DIR}/data_structures)
    add_subdirectory(${HFT_ROOT}/json_parser ${CMAKE_BINARY_DIR}/json_parser)
    add_subdirectory(${HFT_ROOT}/p999_latency ${CMAKE_BINARY_DIR}/p999_latency)
    add_subdirectory(${HFT_ROOT}/websocket_client ${CMAKE_BINARY_DIR}/websocket_client)
    add_subdirectory(${HFT_ROOT}/utils ${CMAKE_BINARY_DIR}/utils)
    add_subdirectory(${HFT_ROOT}/config_reader ${CMAKE_BINARY_DIR}/config_reader)
    add_subdirectory(${HFT_ROOT}/trading_strategy ${CMAKE_BINARY_DIR}/trading_strategy)
    add_subdirectory(${HFT_ROOT}/connection_manager ${CMAKE_BINARY_DIR}/connection_manager)

    # Standalone-сборка запускается из aggregate_public_trades/build, поэтому
    # конфиги и лог задаём абсолютными путями от корня проекта.
    # Для cross-compile оставляем относительные пути, как в основном проекте.
    if(NOT CMAKE_CROSSCOMPILING)
        target_compile_definitions(utils PRIVATE
            HFT_AUTH_CONFIG_PATH="${HFT_ROOT}/resources/auth.ini"
            HFT_CONNECTION_CONFIG_PATH="${HFT_ROOT}/resources/connection.ini"
        )
        target_compile_definitions(config_reader PRIVATE
            HFT_APP_CONFIG_PATH="${HFT_ROOT}/resources/app.ini"
        )
        set(HFT_AGGREGATED_1S_PATH_DEF "${HFT_ROOT}/log_files/aggregated_1s.csv")
    endif()
endif()

add_executable(aggregate_public_trades
    main.cpp
    aggregate_public_trades.cpp
)

target_link_libraries(aggregate_public_trades PRIVATE
    connection_manager
    trading_strategy
    data_structures
    websocket_client
    json_parser
    utils
    config_reader
    loger
)

target_include_directories(aggregate_public_trades PRIVATE
    ${HFT_ROOT}
)

if(HFT_AGGREGATED_1S_PATH_DEF)
    target_compile_definitions(aggregate_public_trades PRIVATE
        HFT_AGGREGATED_1S_PATH="${HFT_AGGREGATED_1S_PATH_DEF}"
    )
endif()

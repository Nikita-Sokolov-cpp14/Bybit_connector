cmake_minimum_required(VERSION 3.5)

add_library(config_reader
    config_reader.cpp
)

target_include_directories(config_reader PUBLIC
    ${PROJECT_SOURCE_DIR}/
)

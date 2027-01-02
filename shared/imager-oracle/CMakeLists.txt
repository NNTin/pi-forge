# The reference harness of shared/imager_cloudinit.py (pi-forge#111): Imager's
# src/customization_generator.cpp with the sha256crypt and yescrypt code
# Imager bundles, against QtCore 6 alone. Nothing else of Imager is built.
#
#     cmake -S shared/imager-oracle -B BUILD -DRPI_IMAGER_SOURCE_DIR=RPI-IMAGER
#     cmake --build BUILD -j2
#
# RPI_IMAGER_SOURCE_DIR is a checkout of the rpi-imager commit that
# shared/pins.json pins. shared/imager_reference.py runs BUILD/imager-oracle.
cmake_minimum_required(VERSION 3.22)
project(imager_oracle LANGUAGES C CXX)

# As Imager's src/CMakeLists.txt builds it.
set(CMAKE_CXX_STANDARD 20)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
if(NOT CMAKE_BUILD_TYPE)
    set(CMAKE_BUILD_TYPE Release)
endif()

set(RPI_IMAGER_SOURCE_DIR "" CACHE PATH "A checkout of rpi-imager at the pinned commit")
if(NOT EXISTS "${RPI_IMAGER_SOURCE_DIR}/src/customization_generator.cpp")
    message(FATAL_ERROR "RPI_IMAGER_SOURCE_DIR must be an rpi-imager checkout: "
                        "no src/customization_generator.cpp in '${RPI_IMAGER_SOURCE_DIR}'")
endif()
set(IMAGER_SRC "${RPI_IMAGER_SOURCE_DIR}/src")
set(YESCRYPT_DIR "${IMAGER_SRC}/dependencies/yescrypt")

find_package(Qt6 REQUIRED COMPONENTS Core)

# The sources of Imager's src/dependencies/yescrypt.cmake.
add_library(imager_yescrypt STATIC
    "${YESCRYPT_DIR}/yescrypt-opt.c"
    "${YESCRYPT_DIR}/yescrypt-common.c"
    "${YESCRYPT_DIR}/yescrypt-platform.c"
    "${YESCRYPT_DIR}/sha256.c"
    "${YESCRYPT_DIR}/insecure_memzero.c"
    "${YESCRYPT_DIR}/yescrypt_wrapper.c"
)
target_include_directories(imager_yescrypt PUBLIC "${YESCRYPT_DIR}")

add_executable(imager-oracle
    main.cpp
    "${IMAGER_SRC}/customization_generator.cpp"
    "${IMAGER_SRC}/dependencies/sha256crypt/sha256crypt.c"
)
target_include_directories(imager-oracle PRIVATE "${IMAGER_SRC}")
target_link_libraries(imager-oracle PRIVATE Qt6::Core imager_yescrypt)

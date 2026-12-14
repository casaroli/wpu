# Wasm runtimes for a bare-metal RV32IMC core (Ibex), for the comparison in
# docs/benchmarks.md (the RISC-V comparison). Configured once per WAMR interpreter by tools/riscv/compare.py:
#   cmake -S tools/riscv -B <dir> -DCMAKE_TOOLCHAIN_FILE=tools/riscv/riscv.cmake
#         -DRISCV_GCC=<gcc> -DWAMR_ROOT=<wamr> -DWASM3_ROOT=<wasm3> [-DWAMR_FAST=ON]
# The same WAMR version and options as the board benchmarks (tools/bench), with the
# bare-metal platform in wamr_platform/ and WAMR's memory from a pool.
cmake_minimum_required(VERSION 3.14)
project(wpu_riscv C ASM)
set(CMAKE_BUILD_TYPE Release)
set(CMAKE_C_FLAGS_RELEASE "-O2")

option(WAMR_FAST "WAMR fast interpreter" OFF)
set(WAMR_BUILD_PLATFORM baremetal)
set(SHARED_PLATFORM_CONFIG ${CMAKE_CURRENT_SOURCE_DIR}/wamr_platform/shared_platform.cmake)
set(WAMR_BUILD_TARGET RISCV32_ILP32)
set(WAMR_BUILD_INTERP 1)
set(WAMR_BUILD_AOT 0)
set(WAMR_BUILD_JIT 0)
set(WAMR_BUILD_FAST_JIT 0)
set(WAMR_BUILD_LIBC_BUILTIN 0)
set(WAMR_BUILD_LIBC_WASI 0)
set(WAMR_BUILD_SIMD 0)
if(WAMR_FAST)                      # WAMR tests EQUAL 1, not ON
  set(WAMR_BUILD_FAST_INTERP 1)
else()
  set(WAMR_BUILD_FAST_INTERP 0)
endif()
set(WAMR_ROOT_DIR ${WAMR_ROOT})
include(${WAMR_ROOT}/build-scripts/runtime_lib.cmake)
add_library(vmlib STATIC ${WAMR_RUNTIME_LIB_SOURCE})

file(GLOB WASM3_SRC ${WASM3_ROOT}/source/*.c)
# no WASI on bare metal (the benchmarks import nothing)
list(FILTER WASM3_SRC EXCLUDE REGEX "m3_api_(wasi|uvwasi|meta_wasi|tracer)\\.c$")
add_library(wasm3 STATIC ${WASM3_SRC})
target_include_directories(wasm3 PRIVATE ${WASM3_ROOT}/source)
# Wasm3 bounds the native stack Wasm calls may use at the stack pointer minus
# d_m3MaxNativeStack (8 MiB by default: below address 0 here, so every call trapped).
# 48 KiB of the firmware's 64 KiB stack (link.ld); everything else as on the board.
target_compile_definitions(wasm3 PRIVATE d_m3HasWASI=0 d_m3MaxNativeStack=49152)
target_compile_options(wasm3 PRIVATE -O3)

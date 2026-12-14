# WAMR platform for a bare-metal RISC-V core without an OS (tools/riscv, the Ibex
# comparison in docs/benchmarks.md (the RISC-V comparison)). One thread, newlib, no MMU.
set (PLATFORM_SHARED_DIR ${CMAKE_CURRENT_LIST_DIR})
add_definitions(-DBH_PLATFORM_BAREMETAL)
include_directories(${PLATFORM_SHARED_DIR})
include_directories(${PLATFORM_SHARED_DIR}/../../../build/third_party/wamr/core/shared/platform/include)
set (PLATFORM_SHARED_SOURCE ${PLATFORM_SHARED_DIR}/platform.c)

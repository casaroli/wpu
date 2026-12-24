#!/bin/sh
# softfloat.c to ../wpu/softfloat.wasm (wasi-sdk's clang; no WASI, no memory used)
set -e
cd "$(dirname "$0")"
"${WASI_SDK:-/opt/wasi-sdk}/bin/clang" --target=wasm32-wasip1 -nostdlib -O2 -mcpu=mvp -msign-ext \
    -Wall -Wextra -Wno-unused-parameter -Wl,--no-entry -Wl,--strip-all -o ../wpu/softfloat.wasm softfloat.c

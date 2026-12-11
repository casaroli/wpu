# WPU top-level build. Targets:
#   make test-rtl      cocotb + Verilator tests of all RTL (core: lockstep vs the model)
#   make corpus        re-record the M1 contexts the core tests replay
#   make mutate        mutation check: every core safety check must be covered by a test
#   make test-sw       converter + reference model vs Wasmtime, spec tests, fuzz smoke test
#   make spec          fetch the official spec test suite (needed once for test-sw)
#   make fuzz          long differential fuzzing run (FUZZ_COUNT modules)
#   make hello         M0: build the Ultra96-v2 "hello PL" bitstream (Vivado, batch)
#   make hello-board   M0: copy it to the board, load it with PYNQ, check every register
#   make clean         remove build/

SHELL      := /bin/bash
VIVADO_DIR ?= $(HOME)/Xilinx/2025.1/Vivado
BOARD      ?= xilinx@192.168.3.1
JOBS       ?= $(shell nproc)
PY         := .venv/bin/python

# BUILD_ID: 7 hex digits of HEAD; top nibble 0 = clean tree, D = uncommitted changes.
GIT_HASH   := $(shell git rev-parse --short=7 HEAD 2>/dev/null || echo 0000000)
GIT_DIRTY  := $(shell git status --porcelain -- rtl boards 2>/dev/null | head -c1)
BUILD_ID   := $(if $(GIT_DIRTY),D,0)$(GIT_HASH)

HELLO_OUT  := build/ultra96v2/hello

FUZZ_COUNT ?= 2000

.PHONY: test-rtl test-sw spec fuzz corpus mutate isa-doc hello hello-board clean

test-rtl:
	.venv/bin/pytest -q tests/rtl

test-sw:
	.venv/bin/pytest -q tests/sw

spec:
	tools/spec/fetch.sh

fuzz:
	.venv/bin/python -m tests.common.fuzz --count $(FUZZ_COUNT)

isa-doc:
	.venv/bin/python tools/gen_isa_tables.py
	.venv/bin/python tools/gen_isa_sv.py

# Remove each core safety check in turn; random images must catch every mutant (~25 min)
mutate:
	.venv/bin/python tools/mutate_core.py

# Record every model context of the M1 suite for lockstep replay on the RTL
corpus:
	rm -f build/corpus/m1.pkl
	WPU_RECORD=build/corpus/m1.pkl .venv/bin/pytest -q -p no:cacheprovider tests/sw

hello: $(HELLO_OUT)/hello.bit

$(HELLO_OUT)/hello.bit: rtl/shell/axi/axil_hello.sv boards/ultra96v2/hello/hello_top.v boards/ultra96v2/hello/build.tcl
	@mkdir -p $(HELLO_OUT)
	set -o pipefail; source $(VIVADO_DIR)/settings64.sh && cd $(HELLO_OUT) && \
	  vivado -mode batch -nojournal -log vivado.log -source $(CURDIR)/boards/ultra96v2/hello/build.tcl \
	         -tclargs $(CURDIR)/$(HELLO_OUT) $(BUILD_ID) $(JOBS) | grep -E 'WPU-BUILD|ERROR|CRITICAL'
	@echo $(BUILD_ID) > $(HELLO_OUT)/build_id

hello-board: $(HELLO_OUT)/hello.bit
	ssh $(BOARD) 'mkdir -p wpu/hello'
	scp -q $(HELLO_OUT)/hello.bit $(HELLO_OUT)/hello.hwh tools/board/hello_pl.py $(BOARD):wpu/hello/
	ssh $(BOARD) "cd wpu/hello && sudo bash -c 'source /etc/profile.d/pynq_venv.sh && source /etc/profile.d/xrt_setup.sh && python3 hello_pl.py hello.bit $$(cat $(HELLO_OUT)/build_id)'"

clean:
	rm -rf build

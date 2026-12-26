# WPU top-level build. Targets:
#   make test-rtl      cocotb + Verilator tests of all RTL (core: lockstep vs the model)
#   make corpus        re-record the M1 contexts the core tests replay
#   make mutate        mutation check: every core safety check must be covered by a test
#   make formal        SymbiYosys: prove memory isolation and descriptor protection (M4)
#   make test-sw       converter + reference model vs Wasmtime, spec tests, fuzz smoke test
#   make spec          fetch the official spec test suite (needed once for test-sw)
#   make fuzz          long differential fuzzing run (FUZZ_COUNT modules)
#   make hello         M0: build the Ultra96-v2 "hello PL" bitstream (Vivado, batch)
#   make hello-board   M0: copy it to the board, load it with PYNQ, check every register
#   make wpu           M4: build the 8-context overlay for the Ultra96-v2 (Vivado, batch)
#   make board-test    M4: copy the overlay and tests to the board and run them there
#   make board-notebook M4: install the demo notebook in the board's Jupyter and execute it
#   make wasi-progs    R1/R2: build the WASI demo programs (wasi-sdk, cargo), threaded ones too
#   make board-wasi    R1: run unmodified WASI programs, several tenants at once, on the board
#   make board-mgr     R1: the same demo, and the host-call benchmark, under the native manager
#   make board-mgrd    R1: install wpu-mgrd, wpu-run and binfmt_misc: ./prog.wasm on the board
#   make board-daemon  R1/R2: check the installed daemon against the model (swaps, Ctrl-Z, kills, threads)
#   make board-demo    R1: the demo (docs/demo.md): Wasmtime, WAMR and the WPU side by side
#   make board-bench   M5: the benchmarks against Wasm3, WAMR and native code
#   make riscv-compare the RISC-V comparison: Ibex (RV32IMC) running WAMR, Wasm3 and native code,
#                      cycle counts in Verilator (about an hour, one simulation at a time)
#   make riscv-area    the RISC-V comparison: area and maximum clock of the WPU core and Ibex (Vivado)
#   make clean         remove build/

SHELL      := /bin/bash
.SECONDEXPANSION:
VIVADO_DIR ?= $(HOME)/Xilinx/2025.1/Vivado
BOARD      ?= xilinx@192.168.3.1
JOBS       ?= $(shell nproc)
PY         := .venv/bin/python

# BUILD_ID: 7 hex digits of HEAD; top nibble 0 = clean tree, D = uncommitted changes.
GIT_HASH   := $(shell git rev-parse --short=7 HEAD 2>/dev/null || echo 0000000)
GIT_DIRTY  := $(shell git status --porcelain -- rtl boards 2>/dev/null | head -c1)
BUILD_ID   := $(if $(GIT_DIRTY),D,0)$(GIT_HASH)

HELLO_OUT  := build/ultra96v2/hello
WPU_OUT    := build/ultra96v2/wpu
PL_MHZ     ?= 100
# 0: a core without the float unit (D-107); give it a WPU_OUT of its own
FPU        ?= 1
# 2: two small cores (R4 step C), as well in a WPU_OUT of its own
CORES      ?= 1
WPU_RTL    := rtl/core/wpu_isa_pkg.sv rtl/core/wpu_ram2.sv rtl/core/wpu_mcache.sv rtl/core/wpu_icache.sv rtl/core/wpu_fpu.sv rtl/core/wpu_core.sv \
              rtl/shell/axi/axil_wpu.sv boards/ultra96v2/wpu/wpu_top.v boards/ultra96v2/wpu/build.tcl

FUZZ_COUNT ?= 2000

.PHONY: test-rtl test-sw spec fuzz corpus mutate formal isa-doc hello hello-board wpu board-files board-test board-notebook board-bench board-wasi board-threads clean board-mgrd riscv-compare riscv-area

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
	.venv/bin/python tools/mutate_link.py

# Unbounded proofs (k-induction) and reachability covers of the core's isolation properties
formal:
	cd formal && sby -f wpu_core.sby && sby -f wpu_link.sby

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

wpu: $(WPU_OUT)/wpu.bit

$(WPU_OUT)/wpu.bit: $(WPU_RTL)
	@mkdir -p $(WPU_OUT)
	set -o pipefail; source $(VIVADO_DIR)/settings64.sh && cd $(WPU_OUT) && \
	  vivado -mode batch -nojournal -log vivado.log -source $(CURDIR)/boards/ultra96v2/wpu/build.tcl \
	         -tclargs $(CURDIR)/$(WPU_OUT) $(BUILD_ID) $(JOBS) $(PL_MHZ) $(FPU) $(CORES) | grep -E 'WPU-BUILD|ERROR|CRITICAL'
	@echo $(BUILD_ID) > $(WPU_OUT)/build_id

BOARD_DIR  := build/board
PROGS      := $(foreach p,fib crc32 sha256 sort,$(foreach o,O0 O2,$(BOARD_DIR)/programs/$(p).$(o).wasm))
TENANTS    := $(foreach p,hello evil_oob evil_spin evil_import evil_indirect evil_stack,$(BOARD_DIR)/programs/$(p).wasm)
EVERY      ?= 1

# Demo programs: one 64 KiB page of linear memory with an 8 KiB shadow stack, so eight
# of them fit the board's memory pool side by side
$(BOARD_DIR)/programs/%.wasm: tests/programs/$$(basename $$(*F)).c
	@mkdir -p $(@D)
	clang --target=wasm32 -mcpu=mvp -$(subst .,,$(suffix $*)) -nostdlib -Wl,--no-entry \
	      -Wl,--export-memory -Wl,-z,stack-size=8192 -Wl,--initial-memory=65536 \
	      -Wl,--max-memory=65536 -o $@ $<

$(BOARD_DIR)/programs/%.wasm: tests/programs/%.wat
	@mkdir -p $(@D)
	wasm-tools parse $< -o $@

$(BOARD_DIR)/%_demo.wasm: tests/programs/%_demo.wat
	@mkdir -p $(@D)
	wasm-tools parse $< -o $@

# R1: unmodified WASI preview 1 programs (wasi-sdk for C, cargo for Rust), default flags
WASI_SDK   ?= /opt/wasi-sdk
CARGO      ?= $(HOME)/.cargo/bin/cargo
WASI_PROGS := $(foreach p,hello snoop spin textstats primes files segments tailcall primecount,$(BOARD_DIR)/wasi/$(p).wasm)

$(BOARD_DIR)/wasi/%.wasm: tests/wasi/%.wat
	@mkdir -p $(@D)
	wasm-tools parse $< -o $@

$(BOARD_DIR)/wasi/%.wasm: tests/wasi/%.c
	@mkdir -p $(@D)
	$(WASI_SDK)/bin/clang --target=wasm32-wasip1 -O2 -o $@ $< -lm

$(BOARD_DIR)/wasi/primes.wasm: tests/wasi/primes/Cargo.toml tests/wasi/primes/src/main.rs
	@mkdir -p $(@D)
	$(CARGO) build -q --release --target wasm32-wasip1 --manifest-path $< \
	      --target-dir build/wasi-cargo
	cp build/wasi-cargo/wasm32-wasip1/release/primes.wasm $@

# R2: threaded programs (wasm32-wasip1-threads, D-074); not in WASI_PROGS until the
# WPU runs threads, so the R1 board targets leave them out
THREAD_PROGS := $(BOARD_DIR)/wasi/pthreads.wasm $(BOARD_DIR)/wasi/threads.wasm \
                $(BOARD_DIR)/wasi/lockbench.wasm $(BOARD_DIR)/wasi/rayonbench.wasm
# cacheprobe: the timing side-channel measurement (r2.md §6), run by hand
$(BOARD_DIR)/wasi/pthreads.wasm $(BOARD_DIR)/wasi/lockbench.wasm \
      $(BOARD_DIR)/wasi/cacheprobe.wasm: $(BOARD_DIR)/wasi/%.wasm: tests/wasi/%.c
	@mkdir -p $(@D)
	$(WASI_SDK)/bin/clang --target=wasm32-wasip1-threads -pthread -O2 \
	      -Wl,--max-memory=67108864 -o $@ $<
$(BOARD_DIR)/wasi/threads.wasm $(BOARD_DIR)/wasi/rayonbench.wasm: $(BOARD_DIR)/wasi/%.wasm: \
      tests/wasi/%/Cargo.toml tests/wasi/%/Cargo.lock tests/wasi/%/src/main.rs
	@mkdir -p $(@D)
	$(CARGO) build -q --release --locked --target wasm32-wasip1-threads --manifest-path $< \
	      --target-dir build/wasi-cargo
	cp build/wasi-cargo/wasm32-wasip1-threads/release/$*.wasm $@

# R3: the same programs built for WASI 0.2 (wasm32-wasip2: components, D-096)
P2_PROGS := $(foreach p,textstats primes files,$(BOARD_DIR)/wasi/p2/$(p).wasm)
$(BOARD_DIR)/wasi/p2/%.wasm: tests/wasi/%.c
	@mkdir -p $(@D)
	$(WASI_SDK)/bin/clang --target=wasm32-wasip2 -O2 -o $@ $< -lm
# The same for WASI 0.3 (R3 step C)
P3_PROGS := $(foreach p,textstats primes files stdio async stay,$(BOARD_DIR)/wasi/p3/$(p).wasm)
$(BOARD_DIR)/wasi/p3/%.wasm: tests/wasi/%.c
	@mkdir -p $(@D)
	$(WASI_SDK)/bin/clang --target=wasm32-wasip3 -O2 -o $@ $< -lm
$(BOARD_DIR)/wasi/p3/primes.wasm: tests/wasi/primes/Cargo.toml tests/wasi/primes/src/main.rs
	@mkdir -p $(@D)
	$(CARGO) build -q --release --target wasm32-wasip3 --manifest-path $< \
	      --target-dir build/wasi-cargo
	cp build/wasi-cargo/wasm32-wasip3/release/primes.wasm $@
$(BOARD_DIR)/wasi/p3/stdio.wasm: tests/wasi/stdio/main.rs
	@mkdir -p $(@D)
	rustc -O --target wasm32-wasip3 -o $@ $<
# (async: two programs, a library with async functions and the one that calls them; stay:
# runs until a signal asks it to end)
ASYNC := tests/wasi/async
$(BOARD_DIR)/wasi/p3/async.wasm $(BOARD_DIR)/wasi/p3/stay.wasm &: $(addprefix $(ASYNC)/,Cargo.toml Cargo.lock \
	      wit/shop.wit wit/deps/cli/run.wit shelf/Cargo.toml shelf/src/lib.rs \
	      order/Cargo.toml order/src/main.rs stay/Cargo.toml stay/src/lib.rs)
	@mkdir -p $(@D)
	$(CARGO) build -q --release --locked --target wasm32-wasip3 --manifest-path $< --target-dir build/wasi-cargo
	wasm-tools compose build/wasi-cargo/wasm32-wasip3/release/order.wasm \
	      -d build/wasi-cargo/wasm32-wasip3/release/shelf.wasm -o $(BOARD_DIR)/wasi/p3/async.wasm 2>/dev/null
	cp build/wasi-cargo/wasm32-wasip3/release/stay.wasm $(BOARD_DIR)/wasi/p3/stay.wasm
$(BOARD_DIR)/wasi/p2/primes.wasm: tests/wasi/primes/Cargo.toml tests/wasi/primes/src/main.rs
	@mkdir -p $(@D)
	$(CARGO) build -q --release --target wasm32-wasip2 --manifest-path $< \
	      --target-dir build/wasi-cargo
	cp build/wasi-cargo/wasm32-wasip2/release/primes.wasm $@

wasi-progs: $(WASI_PROGS) $(THREAD_PROGS) $(P2_PROGS) $(P3_PROGS)
.PHONY: wasi-progs

# R1: the native manager (sw/wpu-mgr, D-065) and the programs it loads (converted here)
CARGO_BIN  ?= $(HOME)/.cargo/bin/cargo
MGR_BIN    := sw/wpu-mgr/target/aarch64-unknown-linux-musl/release/wpu-mgr
MGR_SRC    := $(wildcard sw/wpu-mgr/src/*.rs) sw/wpu-mgr/Cargo.toml
WPU_IMAGES := $(patsubst $(BOARD_DIR)/wasi/%.wasm,$(BOARD_DIR)/wpu/%.wpu,$(WASI_PROGS)) \
              $(foreach p,isum fsum writes,$(BOARD_DIR)/wpu/bench/$(p).wpu)

$(MGR_BIN): $(MGR_SRC)
	cd sw/wpu-mgr && $(CARGO_BIN) build --release --target aarch64-unknown-linux-musl

$(BOARD_DIR)/wpu/%.wpu: $(BOARD_DIR)/wasi/%.wasm sw/wpu/convert.py
	.venv/bin/python tools/wpu_convert.py $< -o $@ >/dev/null

$(BOARD_DIR)/wasi/bench/%.wasm: tests/wasi/bench/%.wat
	@mkdir -p $(@D)
	wasm-tools parse $< -o $@

wpu-mgr: $(MGR_BIN) $(WPU_IMAGES)

# The R1 demo and the host-call benchmark under the native manager, on the board
board-mgr: $(WPU_OUT)/wpu.bit $(MGR_BIN) $(WPU_IMAGES)
	ssh $(BOARD) 'sudo systemctl stop wpu-mgrd 2>/dev/null; true'   # the daemon owns the WPU (D-069)
	ssh $(BOARD) 'mkdir -p wpu/mgr'
	rsync -a $(WPU_OUT)/wpu.bit $(WPU_OUT)/wpu.hwh tools/board/load_bit.py $(MGR_BIN) $(BOARD):wpu/mgr/
	rsync -a $(BOARD_DIR)/wpu/ $(BOARD):wpu/mgr/wpu/
	ssh $(BOARD) "cd wpu/mgr && sudo bash -c 'source /etc/profile.d/pynq_venv.sh && source /etc/profile.d/xrt_setup.sh && python3 load_bit.py' && sudo ./wpu-mgr demo wpu && sudo ./wpu-mgr bench wpu/bench && sudo rm -rf data && sudo mkdir data && sudo chown 61000:61000 data && sudo ./wpu-mgr run --stats --dir data::/data wpu/files.wpu"
.PHONY: wpu-mgr board-mgr

# D-069: install wpu-mgrd, wpu-run, the converter and binfmt_misc on the board, so
# that ./prog.wasm runs on the WPU (boards/ultra96v2/wpu-mgrd/install.sh); then run
# a program that way. `sudo systemctl stop wpu-mgrd` gives the WPU back to the tests.
MGRD_STAGE := build/mgrd-stage
MGRD_DEMO  := $(WASI_PROGS)
board-mgrd: $(WPU_OUT)/wpu.bit $(MGR_BIN) $(MGRD_DEMO)
	mkdir -p $(MGRD_STAGE)/sw/wpu $(MGRD_STAGE)/tools
	cp $(WPU_OUT)/wpu.bit $(WPU_OUT)/wpu.hwh tools/board/load_bit.py $(MGR_BIN) boards/ultra96v2/wpu-mgrd/* $(MGRD_STAGE)/
	cp sw/wpu/*.py sw/wpu/*.wasm $(MGRD_STAGE)/sw/wpu/
	cp tools/wpu_convert.py $(MGRD_STAGE)/tools/
	ssh $(BOARD) 'mkdir -p wpu/binfmt_misc wpu/mgrd/demo'
	rsync -a boards/ultra96v2/binfmt_misc/ $(BOARD):wpu/binfmt_misc/
	ssh $(BOARD) 'cd wpu/binfmt_misc && make -s -C /lib/modules/$$(uname -r)/build M=$$PWD modules'
	rsync -a $(MGRD_STAGE)/ $(BOARD):wpu/mgrd/
	ssh $(BOARD) 'cp wpu/binfmt_misc/binfmt_misc.ko wpu/mgrd/ && sudo wpu/mgrd/install.sh'
	rsync -a --chmod=F755 $(MGRD_DEMO) $(BOARD):wpu/mgrd/demo/
	ssh $(BOARD) 'cd wpu/mgrd/demo && echo "stdin line" | WPU_STATS=1 ./hello.wasm a1; test $$? = 7'   # hello exits with 7
.PHONY: board-mgrd

# The daemon on the board against the Python model (tools/board/daemon_check.py): each
# program alone, all at once with more programs than contexts (swapping), stdin
# waits, Ctrl-Z and kills. The gate for software-only changes to wpu-mgrd/wpu-run;
# the simulation (tests/rtl/test_mgr.py) stays the gate for RTL changes.
# (the manager's unit tests, on this host)
mgr-test:
	cd sw/wpu-mgr && $(CARGO) test -q
.PHONY: mgr-test
board-daemon: mgr-test board-mgrd $(BOARD_DIR)/wasi/bench/writes.wasm $(THREAD_PROGS) $(P2_PROGS) $(P3_PROGS)
	.venv/bin/python tools/board/daemon_check.py --board $(BOARD)
.PHONY: board-daemon

# The demo (docs/demo.md): primecount under Wasmtime (JIT), WAMR (interpreter) and on
# the WPU, with tools/demo/compare.sh, in ~/wpu/demo on the board. Wasmtime is the
# release binary (checked against its published SHA-256); iwasm is built on the board.
WASMTIME_VER := v51.0.1
WASMTIME_SHA := 84646ecd42823fb3cbec4479d0c0c629f0e99bf441a73e3bbee0366658ca729a
WASMTIME_TAR := build/third_party/wasmtime-$(WASMTIME_VER)-aarch64-linux.tar.xz
$(WASMTIME_TAR):
	@mkdir -p $(@D)
	curl -sSL -o $@.part https://github.com/bytecodealliance/wasmtime/releases/download/$(WASMTIME_VER)/$(@F)
	echo "$(WASMTIME_SHA)  $@.part" | sha256sum -c --quiet
	mv $@.part $@
board-demo: board-mgrd $(BOARD_DIR)/wasi/primecount.wasm $(THREAD_PROGS) $(WASMTIME_TAR) build/third_party/wamr
	ssh $(BOARD) 'mkdir -p wpu/demo/bin wpu/bench/src/wamr'
	tar -xJf $(WASMTIME_TAR) -O wasmtime-$(WASMTIME_VER)-aarch64-linux/wasmtime > build/wasmtime-aarch64
	rsync -a --chmod=F755 build/wasmtime-aarch64 $(BOARD):wpu/demo/bin/wasmtime
	rsync -a build/third_party/wamr/product-mini build/third_party/wamr/core build/third_party/wamr/build-scripts $(BOARD):wpu/bench/src/wamr/
	ssh $(BOARD) 'test -x wpu/demo/bin/iwasm || (cd wpu/bench/src/wamr/product-mini/platforms/linux && mkdir -p build && cd build && cmake .. -DCMAKE_BUILD_TYPE=Release -DWAMR_BUILD_FAST_INTERP=1 -DWAMR_BUILD_AOT=0 -DWAMR_BUILD_JIT=0 > /dev/null && make -s -j4 iwasm && cp iwasm ~/wpu/demo/bin/)'
	# the threads demo (R2): WAMR with wasi-threads, a build of its own
	ssh $(BOARD) 'test -x wpu/demo/bin/iwasm-threads || (cd wpu/bench/src/wamr/product-mini/platforms/linux && mkdir -p build-threads && cd build-threads && cmake .. -DCMAKE_BUILD_TYPE=Release -DWAMR_BUILD_FAST_INTERP=1 -DWAMR_BUILD_AOT=0 -DWAMR_BUILD_JIT=0 -DWAMR_BUILD_SHARED_MEMORY=1 -DWAMR_BUILD_LIB_WASI_THREADS=1 > /dev/null && make -s -j4 iwasm && cp iwasm ~/wpu/demo/bin/iwasm-threads)'
	rsync -a --chmod=F755 $(BOARD_DIR)/wasi/primecount.wasm $(THREAD_PROGS) tools/demo/compare.sh tools/demo/threads.sh \
	      tools/board/lockbench.sh tools/board/lockbench_more.sh $(BOARD):wpu/demo/
	ssh $(BOARD) 'cd wpu/demo && ./primecount.wasm 1000 && bin/wasmtime --version && bin/iwasm --version | head -1'
.PHONY: board-demo

# Copy the overlay, the manager (sw/wpu), the corpus and the programs to the board
board-files: $(WPU_OUT)/wpu.bit $(PROGS) $(TENANTS) $(BOARD_DIR)/debug_demo.wasm $(BOARD_DIR)/poke_demo.wasm
	test -f build/corpus/m1.pkl || $(MAKE) corpus
	ssh $(BOARD) 'mkdir -p wpu/m4/tests/common && touch wpu/m4/tests/__init__.py wpu/m4/tests/common/__init__.py'
	rsync -a --exclude __pycache__ sw/wpu/ $(BOARD):wpu/m4/wpu/
	rsync -a $(WPU_OUT)/wpu.bit $(WPU_OUT)/wpu.hwh tools/board/wpu_board.py build/corpus/m1.pkl \
	      $(BOARD_DIR)/programs $(BOARD_DIR)/debug_demo.wasm $(BOARD_DIR)/poke_demo.wasm \
	      $(BOARD):wpu/m4/
	rsync -a tests/common/record.py $(BOARD):wpu/m4/tests/common/

# Run the M4 checks on the board (EVERY=n: every n-th corpus record; BOARD_ARGS=--skip ...)
board-test: board-files
	ssh $(BOARD) 'sudo systemctl stop wpu-mgrd 2>/dev/null; true'   # the daemon owns the WPU (D-069)
	ssh $(BOARD) "cd wpu/m4 && sudo bash -c 'source /etc/profile.d/pynq_venv.sh && source /etc/profile.d/xrt_setup.sh && python3 wpu_board.py wpu.bit $$(cat $(WPU_OUT)/build_id) --every $(EVERY) $(BOARD_ARGS)'" \
	  | tee $(WPU_OUT)/board-test.log
	scp -q $(BOARD):wpu/m4/board-results.json $(WPU_OUT)/

# R1 demo on the board: unmodified WASI programs, several tenants at once (docs/wasi.md)
board-wasi: $(WPU_OUT)/wpu.bit $(WASI_PROGS)
	ssh $(BOARD) 'sudo systemctl stop wpu-mgrd 2>/dev/null; true'   # the daemon owns the WPU (D-069)
	ssh $(BOARD) 'mkdir -p wpu/r1'
	rsync -a --exclude __pycache__ sw/wpu/ $(BOARD):wpu/r1/wpu/
	rsync -a $(WPU_OUT)/wpu.bit $(WPU_OUT)/wpu.hwh tools/board/wasi_demo.py tools/wasi_run.py \
	      $(BOARD_DIR)/wasi $(BOARD):wpu/r1/
	ssh $(BOARD) "cd wpu/r1 && sudo bash -c 'source /etc/profile.d/pynq_venv.sh && source /etc/profile.d/xrt_setup.sh && python3 wasi_demo.py'" \
	  | tee $(WPU_OUT)/board-wasi.log

# R2: threaded programs on the board under the Python manager (tools/board/threads_demo.py).
R2_SMALL := $(BOARD_DIR)/wasi/r2/r2_wake.wasm
$(R2_SMALL): tools/board/threads_demo.py tests/sw/test_threads.py
	.venv/bin/python tools/board/threads_demo.py --build $(BOARD_DIR)/wasi/r2
board-threads: $(WPU_OUT)/wpu.bit $(THREAD_PROGS) $(R2_SMALL)
	ssh $(BOARD) 'sudo systemctl stop wpu-mgrd 2>/dev/null; true'   # the daemon owns the WPU (D-069)
	ssh $(BOARD) 'mkdir -p wpu/r2/wasi'
	rsync -a --exclude __pycache__ sw/wpu/ $(BOARD):wpu/r2/wpu/
	rsync -a $(WPU_OUT)/wpu.bit $(WPU_OUT)/wpu.hwh tools/board/threads_demo.py $(BOARD):wpu/r2/
	rsync -a $(THREAD_PROGS) $(BOARD_DIR)/wasi/r2/ $(BOARD):wpu/r2/wasi/
	ssh $(BOARD) "cd wpu/r2 && sudo bash -c 'source /etc/profile.d/pynq_venv.sh && source /etc/profile.d/xrt_setup.sh && python3 threads_demo.py $(BOARD_ARGS)'" \
	  | tee $(WPU_OUT)/board-threads.log

# Install the demo notebook in the board's Jupyter (http://192.168.3.1:9090) and execute it.
# The notebook is generated: edit tools/gen_m4_notebook.py, not the .ipynb.
notebooks/wpu_m4.ipynb: tools/gen_m4_notebook.py
	python3 tools/gen_m4_notebook.py
board-notebook: board-files notebooks/wpu_m4.ipynb
	ssh $(BOARD) 'sudo systemctl stop wpu-mgrd 2>/dev/null; true'   # the daemon owns the WPU (D-069)
	ssh $(BOARD) 'mkdir -p jupyter_notebooks/wpu'
	scp -q notebooks/wpu_m4.ipynb $(BOARD):jupyter_notebooks/wpu/
	ssh $(BOARD) "cd jupyter_notebooks/wpu && sudo bash -c 'source /etc/profile.d/pynq_venv.sh && source /etc/profile.d/xrt_setup.sh && jupyter nbconvert --to notebook --execute --output wpu_m4.ipynb wpu_m4.ipynb'"
	scp -q $(BOARD):jupyter_notebooks/wpu/wpu_m4.ipynb $(WPU_OUT)/wpu_m4.executed.ipynb

# M5 benchmarks (D-053): the WPU against Wasmtime, WAMR (classic, fast interpreter),
# Wasm3 and native code on the A53. The runtimes are built on the board from the
# sources in build/third_party (the board has no internet; versions in docs/benchmarks.md).
WAMR_TAG  := WAMR-2.4.6
WASM3_TAG := v0.9.0
TP := build/third_party
$(TP)/wamr:
	git clone -q --depth 1 -b $(WAMR_TAG) https://github.com/bytecodealliance/wasm-micro-runtime $@
$(TP)/wasm3:
	git clone -q --depth 1 -b $(WASM3_TAG) https://github.com/wasm3/wasm3 $@

board-bench: $(WPU_OUT)/wpu.bit $(PROGS) $(TP)/wamr $(TP)/wasm3
	ssh $(BOARD) 'sudo systemctl stop wpu-mgrd 2>/dev/null; true'   # the daemon owns the WPU (D-069)
	ssh $(BOARD) 'mkdir -p wpu/bench/src/wamr wpu/bench/src/wasm3 wpu/bench/bin'
	rsync -a $(TP)/wamr/core $(TP)/wamr/build-scripts $(BOARD):wpu/bench/src/wamr/
	rsync -a $(TP)/wasm3/source $(BOARD):wpu/bench/src/wasm3/
	rsync -a tools/bench/ $(BOARD):wpu/bench/src/bench/
	rsync -a tests/programs/ $(BOARD):wpu/bench/src/programs/
	rsync -a --exclude __pycache__ sw/wpu/ $(BOARD):wpu/bench/wpu/
	rsync -a $(WPU_OUT)/wpu.bit $(WPU_OUT)/wpu.hwh tools/bench/wpu_bench.py $(BOARD_DIR)/programs $(BOARD):wpu/bench/
	ssh $(BOARD) 'cd wpu/bench && for m in OFF ON; do \
	    cmake -S src/bench -B build-$$m -DWAMR_ROOT=$$PWD/src/wamr -DWASM3_ROOT=$$PWD/src/wasm3 \
	          -DPROGRAMS=$$PWD/src/programs -DWAMR_FAST=$$m > build-$$m.log && \
	    make -C build-$$m -j4 >> build-$$m.log || exit 1; done && \
	    cp build-OFF/bench_wamr_classic build-ON/bench_wamr_fast build-ON/bench_wasm3 build-ON/bench_native_* bin/'
	ssh $(BOARD) "cd wpu/bench && sudo bash -c 'source /etc/profile.d/pynq_venv.sh && source /etc/profile.d/xrt_setup.sh && python3 wpu_bench.py wpu.bit $(BENCH_ARGS)'" \
	  | tee $(WPU_OUT)/bench.log
	scp -q $(BOARD):wpu/bench/bench-results.json $(WPU_OUT)/

# The RISC-V comparison (docs/benchmarks.md): the WPU against a microcontroller-class RISC-V core.
# Ibex at a pinned commit, simulated with Verilator through FuseSoC (its own venv);
# xPack GCC for rv32imc (checksum from the release); the WPU's cycles come from
# board-bench's results. tools/riscv/report.py prints the tables.
IBEX_COMMIT := 71e3fedfa3b7d244e871606832eeddeb0f243551
RV_GCC_VER  := 15.2.0-1
RV_GCC_TAR  := xpack-riscv-none-elf-gcc-$(RV_GCC_VER)-linux-x64.tar.gz
RV_GCC_SHA  := aaaa8060c914851a3e5ee1ba82cc3d6f80972f90638a05c6e823a37557a33758
RV_GCC      := $(TP)/riscv-gcc-dl/xpack-riscv-none-elf-gcc-$(RV_GCC_VER)/bin/riscv-none-elf-gcc
$(TP)/ibex:
	git clone -q https://github.com/lowRISC/ibex $@ && git -C $@ checkout -q $(IBEX_COMMIT)
$(TP)/ibex-venv/bin/fusesoc:
	python3 -m venv $(TP)/ibex-venv && $(TP)/ibex-venv/bin/pip install -q fusesoc==2.4.3 pyyaml mako packaging
$(RV_GCC):
	mkdir -p $(TP)/riscv-gcc-dl && cd $(TP)/riscv-gcc-dl && \
	  curl -sSLO https://github.com/xpack-dev-tools/riscv-none-elf-gcc-xpack/releases/download/v$(RV_GCC_VER)/$(RV_GCC_TAR) && \
	  echo "$(RV_GCC_SHA)  $(RV_GCC_TAR)" | sha256sum -c - && tar xzf $(RV_GCC_TAR)
riscv-compare: $(TP)/ibex $(TP)/ibex-venv/bin/fusesoc $(RV_GCC) $(TP)/wamr $(TP)/wasm3 $(PROGS)
	python3 tools/riscv/compare.py
riscv-area: $(TP)/ibex $(TP)/ibex-venv/bin/fusesoc
	python3 tools/riscv/area.py

clean:
	rm -rf build

.DEFAULT_GOAL := all

CMAKE ?= cmake
CMAKE_BUILD_DIR ?= build/cmake
CMAKE_ARGS ?=
JOBS ?= 2
PYTHON ?= python3
VENV_PYTHON := .venv/bin/python

DATASETS ?= yago-2s wikidata
CASE ?=
WARMUPS ?= 3
RUNS ?= 10
TIMEOUT ?= 0
FETCH_ARGS ?=
RUN_DIR ?= results
ALGORITHMS ?= masked tensor

SUBMODULES := GraphBLAS LAGraph la-rpq
SELECTED_DATASETS := $(or $(strip $(DATASETS)),yago-2s wikidata)
YAGO_CONVERTER := $(if $(filter yago-2s,$(SELECTED_DATASETS)),_yago-converter)

.PHONY: all deps intersection masked tensor test fetch prepare bench plot reproduce distribute \
	_check-system _yago-converter

all:
	+$(MAKE) deps
	+$(MAKE) reproduce

deps: _check-system .deps-done

.deps-done: requirements.txt .gitmodules
	git submodule update --init --depth 1 -- $(SUBMODULES)
	$(PYTHON) -m venv .venv
	$(VENV_PYTHON) -m pip install -r requirements.txt
	touch .deps-done

_check-system:
	@missing=0; \
	for tool in git "$(CMAKE)" "$(firstword $(CC))" "$(firstword $(CXX))" "$(PYTHON)" \
		curl 7z sort wc heaptrack heaptrack_print; do \
		if ! command -v "$$tool" >/dev/null 2>&1; then \
			printf 'Missing system tool: %s\n' "$$tool" >&2; missing=1; \
		fi; \
	done; \
	test "$$missing" = 0
	@$(PYTHON) -c 'import sys; sys.exit("Python 3.12 or newer is required by requirements.txt") if sys.version_info < (3, 12) else None'

_configure: $(CMAKE_BUILD_DIR)/.configured

$(CMAKE_BUILD_DIR)/.configured: CMakeLists.txt
	CC="$(CC)" CXX="$(CXX)" $(CMAKE) -S . -B "$(CMAKE_BUILD_DIR)" -DCMAKE_BUILD_TYPE=Release $(CMAKE_ARGS)
	touch "$(CMAKE_BUILD_DIR)/.configured"

intersection: _configure
	$(CMAKE) --build "$(CMAKE_BUILD_DIR)" --parallel "$(JOBS)" --target masked tensor

masked tensor: _configure
	$(CMAKE) --build "$(CMAKE_BUILD_DIR)" --parallel "$(JOBS)" --target $@

_yago-converter: _configure
	$(CMAKE) --build "$(CMAKE_BUILD_DIR)" --parallel "$(JOBS)" --target yago2s-full-mm

fetch: $(YAGO_CONVERTER)
	$(VENV_PYTHON) -m scripts.fetch $(SELECTED_DATASETS) $(if $(strip $(CASE)),--case $(CASE)) $(FETCH_ARGS)

prepare: $(YAGO_CONVERTER)
	$(VENV_PYTHON) -m scripts.fetch $(SELECTED_DATASETS) $(if $(strip $(CASE)),--case $(CASE)) --offline $(FETCH_ARGS)

test: masked
	$(VENV_PYTHON) -m pytest -q test/test_intersection.py

bench:
	$(VENV_PYTHON) bench.py --group $(SELECTED_DATASETS) \
		$(if $(strip $(CASE)),--case $(CASE)) --algorithm $(ALGORITHMS) --warmup_runs "$(WARMUPS)" \
		--runs "$(RUNS)" --timeout "$(TIMEOUT)" --run-dir "$(RUN_DIR)"

plot:
	$(VENV_PYTHON) -m scripts.plot_results "$(RUN_DIR)"

distribute:
	tar -czf results.tar.gz results

reproduce:
	+$(MAKE) intersection
	+$(MAKE) test
	+$(MAKE) fetch
	+$(MAKE) bench
	+$(MAKE) plot

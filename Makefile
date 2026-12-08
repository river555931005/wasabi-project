# Wasabi NSDI'26 reproduction — unified interface (spec §12). Run on the Linux node.
SHELL := /bin/bash
PY    ?= $(if $(wildcard .venv/bin/python),.venv/bin/python,python3)
CPUS  := $(shell python3 -c "import yaml;print(yaml.safe_load(open('deployment/env.yaml'))['client_cpus'])" 2>/dev/null || echo 0-1)
# load generator + collector pinned to the CPUs kubelet reserves for the client
RUNEXP = taskset -c $(CPUS) $(PY)
ARGS  ?=

.PHONY: help preflight tools cluster knative-stock knative-fork build smoke pilot test traces \
        exp01 exp02 exp03 exp04 exp05 exp06 exp07 exp08 opt06 analyze-opt06 all-stock all-fork analyze report clean-ns dry-run

help:
	@echo "preflight build smoke pilot exp01..exp08 analyze report  (ARGS='--dry-run|--case X|--runs N|--rerun|--group G')"
	@echo "setup (once): sudo bash scripts/setup_tools.sh; sudo bash scripts/setup_cluster.sh; make knative-stock"

preflight:            ## hardware, versions, cgroup delegation, registry, cluster
	bash scripts/preflight.sh

tools:
	sudo bash scripts/setup_tools.sh
cluster:
	sudo bash scripts/setup_cluster.sh
knative-stock:
	bash scripts/switch_knative.sh stock
knative-fork:
	bash scripts/switch_knative.sh fork

build:                ## native + Wasm modules, golden outputs, images
	bash scripts/build.sh

smoke:                ## correctness + shared app + cgroup + metrics (current flavor)
	$(PY) scripts/smoke.py

pilot:
	$(PY) scripts/pilot.py

test:                 ## unit tests (no cluster)
	$(PY) -m pytest -q tests

traces:               ## Exp08 trace generation & validation (no cluster)
	$(PY) experiments/exp08_correlation/make_traces.py

# Each experiment runs every case of its flavor(s); the runner refuses cases whose
# Knative flavor is not installed, so run once on stock and once on fork:
#   make knative-stock && make exp03 ARGS="--group N" ...  or simply: make all-stock; make all-fork
exp01:
	$(RUNEXP) experiments/exp01_cold_start/run.py $(ARGS)
exp02:
	$(RUNEXP) experiments/exp02_memory_density/run.py $(ARGS)
exp03:
	$(RUNEXP) experiments/exp03_throughput/run.py $(ARGS)
exp04:
	$(RUNEXP) experiments/exp04_autoscaling/run.py $(ARGS)
exp05:
	$(RUNEXP) experiments/exp05_queuing/run.py $(ARGS)
exp06:
	$(RUNEXP) experiments/exp06_overbooking/run.py $(ARGS)
exp07:
	$(RUNEXP) experiments/exp07_isolation/run.py $(ARGS)
exp08: traces
	$(RUNEXP) experiments/exp08_correlation/run.py $(ARGS)

# convenience: every case that needs stock Knative (N/W/S/S-fair/Exp07…), then every fork case
# (F/F-abl/Exp06…). Filtering is by flavor, so no case is skipped because of its group name.
all-stock: knative-stock smoke
	for e in 01 02 03 04 05 06 07 08; do $(MAKE) exp$$e ARGS="--flavor stock $(ARGS)" || true; done
all-fork: knative-fork smoke
	for e in 01 02 03 04 05 06 07 08; do $(MAKE) exp$$e ARGS="--flavor fork $(ARGS)" || true; done

opt01:                ## optimisation: admission scheduling policies (F3) + CPU-gate recheck (fork)
	$(RUNEXP) experiments/opt01_admission/run.py $(ARGS)
opt02:                ## optimisation: WasmBox module cache (P6) / cgroup pool (P7) (fork)
	$(RUNEXP) experiments/opt02_wasmbox/run.py $(ARGS)
opt03:                ## optimisation: dynamic overbooking v2 (fork)
	$(RUNEXP) experiments/opt03_overbooking/run.py $(ARGS)
opt04:                ## optimisation: S sidecar memory / containerConcurrency under overload (stock)
	$(RUNEXP) experiments/opt04_s_overload/run.py $(ARGS)
opt06:                ## optimisation: P8 resident cgroup worker threads under Exp07 load (stock)
	$(RUNEXP) experiments/opt06_cgroup_workers/run.py $(ARGS)
analyze-opt06:
	$(PY) scripts/analyze_opt06.py
wasmbox-opt-image:
	bash scripts/build_wasmbox_opt.sh
analyze-opt:
	$(PY) scripts/analyze_opt.py

dry-run:
	for e in 01 02 03 04 05 06 07 08; do $(MAKE) -s exp$$e ARGS=--dry-run RUNEXP=$(PY); done

analyze:              ## rebuild CSV + figures from raw results only
	$(PY) scripts/analyze.py

report:               ## status table, figure index, summary
	$(PY) scripts/report.py

clean-ns:
	bash scripts/clean_ns.sh

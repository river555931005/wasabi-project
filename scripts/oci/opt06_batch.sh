#!/usr/bin/env bash
# opt06 batch (P8 resident cgroup worker threads). Stock Knative (Exp07 group S).
# Prerequisite: `make wasmbox-opt-image` after patches/wasmbox/0006 (P8), so deployment/images.yaml has P1-P8.
# Non-fdm variants first, then the *_fdm variants with the host cgroup2 mount toggled; each pass twice
# (2nd = resume: retries invalid runs only). The mount is restored on exit.
set -euo pipefail
cd "$(dirname "$0")/../.."   # project root, wherever it is cloned
NONFDM=nocg_cache,base,cachepool,cacheworkers
FDM=cachepool_fdm,cacheworkers_fdm
trap 'bash scripts/cgroup_favordynmods.sh off || true' EXIT
[[ "$(kubectl -n knative-serving get cm wasabi-flavor -o jsonpath='{.data.flavor}')" == stock ]] || { make knative-stock; make smoke; }
# the opt image must be built from the current patch series (incl. P8)
SHA=$(cat patches/wasmbox/*.patch | sha256sum | cut -c1-12)
grep -q "^# patches-sha: ${SHA}$" deployment/images.yaml || { echo "images.yaml not built from current patches; run make wasmbox-opt-image"; exit 1; }
bash scripts/cgroup_favordynmods.sh off
for pass in 1 2; do
  echo "--- pass $pass opt06 non-fdm $(date -u)"; OPT06_VARIANTS=$NONFDM make opt06 || true
  echo "--- pass $pass opt06 fdm $(date -u)"; bash scripts/cgroup_favordynmods.sh on
  OPT06_VARIANTS=$FDM make opt06 || true
  bash scripts/cgroup_favordynmods.sh off
done
echo "=== analyze $(date -u)"; make analyze-opt06 | tee /tmp/opt06_analyze.txt
# the passes above tolerate failures (pass 2 retries invalid runs); the batch only succeeds if none remain
grep -q "^invalid runs: 0 of" /tmp/opt06_analyze.txt || { echo "opt06: invalid runs remain"; exit 1; }
echo "opt06 batch done $(date -u)"

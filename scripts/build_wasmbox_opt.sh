#!/usr/bin/env bash
# Rebuild ONLY the WasmBox image with all patches (P1-P8; P6/P7/P8 are opt-in, default off) for the
# optimisation experiments. The formal-run image reference is kept in deployment/images.formal.yaml.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"; cd "$ROOT"
REGISTRY=${REGISTRY:-localhost:5000}
[[ -f deployment/images.formal.yaml ]] || cp deployment/images.yaml deployment/images.formal.yaml
SHA=$(cat patches/wasmbox/*.patch | sha256sum | cut -c1-12)
rm -rf build/wasmbox-src
git clone --quiet --shared --no-checkout upstream/wasabi/wasmbox build/wasmbox-src
git -C build/wasmbox-src checkout --quiet "$(git -C upstream/wasabi/wasmbox rev-parse HEAD)"
for p in "$ROOT"/patches/wasmbox/*.patch; do git -C build/wasmbox-src apply --index "$p"; echo "applied $p"; done
# gate: unit tests of the patched cgroup code (P8 worker pool; stdlib only), race detector, in the builder image
docker run --rm -v "$ROOT/build/wasmbox-src":/src -w /src golang:1.22   go test -race -count=3 -timeout 300s ./internal/cgroup_manager/ || { echo "wasmbox cgroup_manager tests failed"; exit 1; }
docker buildx build --load -t "${REGISTRY}/wasmbox:opt-${SHA}" build/wasmbox-src
docker push "${REGISTRY}/wasmbox:opt-${SHA}"
D=$(docker inspect --format '{{index .RepoDigests 0}}' "${REGISTRY}/wasmbox:opt-${SHA}")
NATIVE=$(grep '^native:' deployment/images.formal.yaml | awk '{print $2}')
cat > deployment/images.yaml <<YAML
# optimisation experiments: WasmBox rebuilt with every patches/wasmbox/*.patch by scripts/build_wasmbox_opt.sh
# (opt01-opt05 used the P1-P7 build; opt06 needs P8). formal runs used deployment/images.formal.yaml
# patches-sha: ${SHA}
native: ${NATIVE}
wasmbox: ${D}
YAML
echo "wasmbox-opt ${D}" >> docs/image-digests.txt
sudo crictl pull "${D}"
echo "wasmbox opt image: ${D}"

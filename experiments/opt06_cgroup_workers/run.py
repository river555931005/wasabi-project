"""opt06 — P8 resident cgroup worker threads under the Exp07 concurrent load.

opt05 showed that the per-request threaded-cgroup cost under concurrency (4.1 ms P50 / 12 ms P99 for the
setup step) is the thread migration (cgroup.threads write, cgroup_threadgroup_rwsem), which the P7 pool
cannot avoid and which only the host-wide cgroup2 `favordynmods` mount removed. P8 moves each worker
thread once, at creation, and per request only rewrites cpu.max. This compares P6+P8 against P6+P7 and
against favordynmods on the same image in the same batch, with II (no cgroup, P6) as the lower bound, and
re-checks isolation (A = 100/200 %) and quota enforcement (250/500/1000m) with reused worker cgroups.

OPT06_VARIANTS=a,b restricts the variants (the batch runs the *_fdm variants with the mount toggled).
"""
from __future__ import annotations

import os
import platform
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "lib"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "exp07_isolation"))
from run import Exp07  # noqa: E402
from wasabi_exp import manifests  # noqa: E402
from wasabi_exp.common import load_yaml  # noqa: E402
from wasabi_exp.harness import case, ROOT  # noqa: E402


def host_favordynmods() -> bool:
    for line in open("/proc/mounts"):
        f = line.split()
        if len(f) > 3 and f[1] == "/sys/fs/cgroup" and f[2] == "cgroup2":
            return "favordynmods" in f[3].split(",")
    return False


class Opt06(Exp07):
    name = "opt06_cgroup_workers"
    exp_dir = Path(__file__).resolve().parent
    _c = None

    def cases(self):
        o = self.cfg["opt"]
        only = [x for x in os.environ.get("OPT06_VARIANTS", "").split(",") if x]
        out = []
        for v, lvl in o["noisy"]:
            if only and v not in only:
                continue
            sc = "II" if o["variants"][v].get("per_request_cgroup") is False else "III"
            out.append(case(id=f"{sc}__A{lvl:03d}__{v}", group="S", family="noisy", scenario=sc, level=lvl,
                            variant=v))
        for v in o["microbench"]:
            if only and v not in only:
                continue
            out.append(case(id=f"quota_microbench__{v}", group="S", family="microbench", variant=v,
                            per_request_cgroup=True))
        return out

    def _variant(self, c):
        return self.cfg["opt"]["variants"][c["variant"]]

    def group_spec(self, group, apps, overrides=None, label="run"):
        over = dict(overrides or {})
        if self._c is not None:
            v = {k: x for k, x in self._variant(self._c).items() if k != "host_favordynmods"}
            over["wasmbox"] = {**over.get("wasmbox", {}), **v}
        return super().group_spec(group, apps, over, label)

    def _deploy(self, rd, kube, c):
        self._c = c
        ref = load_yaml(ROOT / "deployment" / "images.yaml")["wasmbox"]
        manifests.IMAGES["wasmbox"] = ref
        v = self._variant(c)
        fdm = host_favordynmods()
        rd.meta.update(wasmbox_image=ref, kernel=platform.release(), variant=c["variant"],
                       wasmbox_env={k: x for k, x in v.items() if k != "host_favordynmods"},
                       host_cgroup2_favordynmods=fdm)
        if fdm != bool(v.get("host_favordynmods")):
            raise RuntimeError(f"host favordynmods={fdm}, variant {c['variant']} needs {bool(v.get('host_favordynmods'))}")
        return super()._deploy(rd, kube, c)


if __name__ == "__main__":
    sys.exit(Opt06().main())

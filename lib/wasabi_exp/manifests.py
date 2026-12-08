"""KService manifest generation for groups N / W / S / F (spec §1).

All groups share: Burstable QoS (requests < limits — required by WasmBox's
hard-coded kubepods-burstable cgroup path, applied to N as well for parity),
same ingress, same HTTP contract, same module PV, same autoscaler knobs where
they exist. Differences are explicit fields of `GroupSpec` and are saved with
every run.
"""
from __future__ import annotations

from dataclasses import dataclass, field, asdict
from typing import Any

import re

import yaml

from .common import ROOT, load_yaml


class _K8sDumper(yaml.SafeDumper):
    """Kubernetes parses YAML 1.1 (go-yaml): bare y/Y/n/N/yes/on/off… become booleans. PyYAML only quotes
    true/false/yes/no, so e.g. the group label "N" was decoded as a bool. Quote every such string."""


_YAML11_BOOLISH = re.compile(r"^(y|Y|yes|Yes|YES|n|N|no|No|NO|true|True|TRUE|false|False|FALSE|on|On|ON|off|Off|OFF|~|null|Null|NULL)$")


def _str_repr(dumper, data):
    style = "'" if _YAML11_BOOLISH.match(data) else None
    return dumper.represent_scalar("tag:yaml.org,2002:str", data, style=style)


_K8sDumper.add_representer(str, _str_repr)


def dump(obj) -> str:
    """YAML for kubectl (YAML-1.1-safe string quoting)."""
    return yaml.dump(obj, Dumper=_K8sDumper, sort_keys=False)

ENV = load_yaml(ROOT / "deployment" / "env.yaml")
IMAGES = load_yaml(ROOT / "deployment" / "images.yaml") if (ROOT / "deployment" / "images.yaml").exists() else {
    "native": f"{ENV['registry']}/wasabi-native:dev", "wasmbox": f"{ENV['registry']}/wasmbox:dev"}

FLAVOR = {"N": "stock", "W": "stock", "S": "stock", "F": "fork", "F-abl": "fork"}


@dataclass
class Resources:
    cpu_request: str = "500m"
    cpu_limit: str = "1000m"
    mem_request: str = "256Mi"
    mem_limit: str = "512Mi"


@dataclass
class Scaling:
    min_scale: int = 1
    max_scale: int = 1
    initial_scale: int = 1
    metric: str = "concurrency"          # concurrency | rps | memory (fork only)
    target: float | None = None
    target_utilization: int | None = None
    container_concurrency: int = 0       # 0 = unlimited (Knative default)
    window: str = "60s"
    panic_window_pct: float = 10.0
    panic_threshold_pct: float = 200.0
    retention: str = "0s"                # scale-to-zero-pod-retention-period
    target_burst_capacity: str | None = None


@dataclass
class Superpod:                           # fork-only RevisionSpec fields (docs/upstream_analysis.md K2)
    concurrent_resource_request: int = 8000
    queue_depth_resource_units: int = 16000
    resource_utilization_threshold: float = 10000   # 10000 == CPU gate off (fork default)


@dataclass
class WasmBoxEnv:
    honor_resource_headers: bool = True   # P3; False == upstream hard-coded 1000/1000
    per_request_cgroup: bool = True       # P3; False == Exp07 scenario II
    eager_free: bool = True               # P5; False == upstream (linear memory freed only by Go finalizers → leak/OOM, W13)
    log_level: str = "info"
    reporting_period_ms: int = 50
    metrics_window: int = 5
    memory_limit_mb: int = 650000         # upstream value (readiness effectively disabled, W11)
    module_cache: bool = False            # P6 opt-in (optimisation experiments only); env added only when True
    cgroup_pool: bool = False             # P7 opt-in (optimisation experiments only); env added only when True
    cgroup_workers: bool = False          # P8 opt-in: resident worker threads (opt06); env added only when True
    cgroup_workers_max: int = 256         # P8 CGROUP_WORKERS_MAX (only emitted with cgroup_workers)
    cgroup_workers_prewarm: int = 0       # P8 CGROUP_WORKERS_PREWARM (only emitted with cgroup_workers)


@dataclass
class GroupSpec:
    group: str                            # N | W | S | F | F-abl
    apps: list[dict]                      # [{"app_id":..., "kind":...}]
    resources: Resources = field(default_factory=Resources)
    scaling: Scaling = field(default_factory=Scaling)
    superpod: Superpod | None = None
    wasmbox: WasmBoxEnv = field(default_factory=WasmBoxEnv)
    run_label: str = "run"
    extra_annotations: dict = field(default_factory=dict)
    shared_name: str | None = None        # S/F service name override (Exp07 scenario IV uses W)

    def to_dict(self) -> dict:
        return asdict(self)


def _annotations(s: Scaling, group: str, extra: dict) -> dict:
    a = {
        "autoscaling.knative.dev/min-scale": str(s.min_scale),
        "autoscaling.knative.dev/max-scale": str(s.max_scale),
        "autoscaling.knative.dev/initial-scale": str(s.initial_scale),
        "autoscaling.knative.dev/metric": s.metric,
        "autoscaling.knative.dev/window": s.window,
        "autoscaling.knative.dev/panic-window-percentage": str(s.panic_window_pct),
        "autoscaling.knative.dev/panic-threshold-percentage": str(s.panic_threshold_pct),
        "autoscaling.knative.dev/scale-to-zero-pod-retention-period": s.retention,
    }
    if s.target is not None:
        a["autoscaling.knative.dev/target"] = str(s.target)
    if s.target_utilization is not None:
        a["autoscaling.knative.dev/target-utilization-percentage"] = str(s.target_utilization)
    if s.target_burst_capacity is not None:
        a["autoscaling.knative.dev/target-burst-capacity"] = s.target_burst_capacity
    if group in ("F", "F-abl"):
        a["features.knative.dev/superpod"] = "Enabled"
    if s.metric == "memory" and group not in ("F", "F-abl"):
        raise ValueError("metric=memory exists only in the fork (group F)")
    a.update(extra)
    return a


def _res(r: Resources) -> dict:
    return {"requests": {"cpu": r.cpu_request, "memory": r.mem_request},
            "limits": {"cpu": r.cpu_limit, "memory": r.mem_limit}}


def _labels(spec: GroupSpec, app: str | None) -> dict:
    l = {"wasabi-exp/managed": "true", "wasabi-exp/group": spec.group.replace("-", ""),
         "wasabi-exp/run": spec.run_label}
    if app:
        l["wasabi-exp/app"] = app
    return l


def _wasmbox_container(spec: GroupSpec, sub_path: str) -> dict:
    w = spec.wasmbox
    env = {
        "LOG_LEVEL": w.log_level, "WEBSERVER_HOST": "", "WEBSERVER_PORT": "8095",
        "WASM_RUNTIME": "wasmtime", "READINESS_WINDOW": "5", "READINESS_UTILIZATION_TRESHOLD": "0.9",
        "READINESS_RAND_TRESHOLD": "40", "GC_UTILIZATION_TRESHOLD": "0.9",
        "MEMORY_LIMIT": str(w.memory_limit_mb), "HEALTHCHECK_HOST": "", "HEALTHCHECK_PORT": "8086",
        "METRICS_COLLECTION_WINDOW": str(w.metrics_window), "REPORTING_PERIOD_MS": str(w.reporting_period_ms),
        "QP_HOST": "ws://127.0.0.1", "QP_PORT": "9096", "MAX_RETRIES": "5", "RETRY_DELAY_SEC": "2",
        "ENABLE_MEM_PRE_ALLOCATION": "false", "MEM_PRE_ALLOCATION_RATIO": "0.2",
        "HONOR_RESOURCE_HEADERS": str(w.honor_resource_headers).lower(),
        "PER_REQUEST_CGROUP": str(w.per_request_cgroup).lower(),
        "WASM_EAGER_FREE": str(w.eager_free).lower(),
    }
    if w.module_cache:   # P6 — only emitted when enabled, so formal-experiment manifests are unchanged
        env["WASM_MODULE_CACHE"] = "true"
    if w.cgroup_pool:    # P7
        env["CGROUP_POOL"] = "true"
    if w.cgroup_workers:  # P8 (needs PER_REQUEST_CGROUP=true; takes precedence over P7)
        env["CGROUP_WORKERS"] = "true"
        env["CGROUP_WORKERS_MAX"] = str(w.cgroup_workers_max)
        env["CGROUP_WORKERS_PREWARM"] = str(w.cgroup_workers_prewarm)
    envl = [{"name": k, "value": v} for k, v in env.items()]
    envl.insert(1, {"name": "POD_UID", "valueFrom": {"fieldRef": {"fieldPath": "metadata.uid"}}})
    return {
        "image": IMAGES["wasmbox"], "imagePullPolicy": "IfNotPresent",
        "ports": [{"containerPort": 8095}],
        "readinessProbe": {"httpGet": {"port": 8086, "path": "/ready"}, "periodSeconds": 1},
        "resources": _res(spec.resources), "env": envl,
        "volumeMounts": [{"mountPath": "/data", "name": "wasm-cgroup"},
                         {"mountPath": "/functions", "name": "modules", "subPath": sub_path, "readOnly": True}],
    }


def _volumes() -> list[dict]:
    return [{"name": "wasm-cgroup", "persistentVolumeClaim": {"claimName": "wasm-cgroup-pv-claim"}},
            {"name": "modules", "persistentVolumeClaim": {"claimName": "wasmws-wasm-pvc", "readOnly": True}}]


def _ksvc(name: str, spec: GroupSpec, container: dict, volumes: list | None, app: str | None) -> dict:
    tspec: dict[str, Any] = {"containerConcurrency": spec.scaling.container_concurrency,
                             "containers": [container]}
    if volumes:
        tspec["volumes"] = volumes
    if spec.superpod is not None:
        if spec.group not in ("F", "F-abl"):
            raise ValueError("superpod fields need the fork (group F)")
        tspec["concurrentResourceRequest"] = spec.superpod.concurrent_resource_request
        tspec["queueDepthResourceUnits"] = spec.superpod.queue_depth_resource_units
        tspec["resourceUtilizationThreshold"] = spec.superpod.resource_utilization_threshold
    return {
        "apiVersion": "serving.knative.dev/v1", "kind": "Service",
        "metadata": {"name": name, "labels": _labels(spec, app)},
        "spec": {"template": {
            "metadata": {"labels": _labels(spec, app),
                         "annotations": _annotations(spec.scaling, spec.group, spec.extra_annotations)},
            "spec": tspec}},
    }


def service_name(group: str, app_id: str | None = None, shared_name: str | None = None) -> str:
    g = group.lower().replace("-", "")
    if group in ("S", "F", "F-abl"):
        return shared_name or f"{g}-shared"
    return f"{g}-{app_id}".lower().replace("_", "-")[:60]


def build(spec: GroupSpec) -> tuple[str, dict[str, dict]]:
    """Returns (multi-doc YAML, routing) where routing[app_id] = {service, path, host}."""
    docs, routing = [], {}
    dom = f"{ENV['namespace']}.{ENV['domain']}"
    if spec.group == "N":
        for a in spec.apps:
            name = service_name("N", a["app_id"])
            c = {"image": IMAGES["native"], "imagePullPolicy": "IfNotPresent", "ports": [{"containerPort": 8080}],
                 "env": [{"name": "APP_KIND", "value": a["kind"]}], "resources": _res(spec.resources),
                 "readinessProbe": {"httpGet": {"path": "/healthz", "port": 8080}, "periodSeconds": 1}}
            docs.append(_ksvc(name, spec, c, None, a["app_id"]))
            routing[a["app_id"]] = {"service": name, "path": f"/{a['app_id']}", "host": f"{name}.{dom}"}
    elif spec.group == "W":
        for a in spec.apps:
            name = service_name("W", a["app_id"])
            c = _wasmbox_container(spec, f"per-app/{a['app_id']}")   # exactly one module visible
            docs.append(_ksvc(name, spec, c, _volumes(), a["app_id"]))
            routing[a["app_id"]] = {"service": name, "path": f"/{a['app_id']}.cwasm", "host": f"{name}.{dom}"}
    elif spec.group in ("S", "F", "F-abl"):
        name = service_name(spec.group, shared_name=spec.shared_name)
        c = _wasmbox_container(spec, "all")
        docs.append(_ksvc(name, spec, c, _volumes(), None))
        for a in spec.apps:
            routing[a["app_id"]] = {"service": name, "path": f"/{a['app_id']}.cwasm", "host": f"{name}.{dom}"}
    else:
        raise ValueError(spec.group)
    return yaml.dump_all(docs, Dumper=_K8sDumper, sort_keys=False), routing


def from_config(group: str, apps: list[dict], cfg: dict, run_label: str) -> GroupSpec:
    """Build a GroupSpec from an experiment config block `groups.<G>`."""
    g = dict(cfg.get(group) or cfg.get("default") or {})
    spec = GroupSpec(group=group, apps=apps, run_label=run_label,
                     resources=Resources(**g.get("resources", {})),
                     scaling=Scaling(**g.get("scaling", {})),
                     wasmbox=WasmBoxEnv(**g.get("wasmbox", {})),
                     extra_annotations=g.get("annotations", {}),
                     shared_name=g.get("shared_name"))
    if "superpod" in g:
        spec.superpod = Superpod(**g["superpod"])
    return spec

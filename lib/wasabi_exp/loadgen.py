"""Open-loop trace replayer (spec §2.5): requests are sent at their scheduled
time regardless of outstanding responses (no closed-loop queue hiding).

Input schedule rows: scheduled_ms, app_id, class, input_id, memory_request, cpu_quota
Output: requests.csv (spec §12 columns + server timing columns) and loadgen-summary.json.

Conservation: offered = sent + dropped;  sent = completed(any HTTP status) + failed(transport/timeout)
A request is *dropped* (never sent) when the generator is late by more than
`max_lag_ms` or the client in-flight cap is hit — both are client limitations
and are reported, never silently skipped.
"""
from __future__ import annotations

import argparse
import asyncio
import csv
import json
import os
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

import aiohttp

from .common import ROOT, load_yaml


def raise_nofile_limit() -> int:
    """Raise the soft fd limit to the hard limit. With the default soft limit (1024) an overloaded
    target makes outstanding requests exhaust fds, and new connects fail inside the *client*
    (EMFILE -> ClientConnectorError) — a client artifact that was counted as server failure
    (2026-12-05, runbook item 15). Returns the resulting soft limit (recorded in the summary)."""
    try:
        import resource
    except ImportError:   # non-POSIX dev host (unit tests on Windows); experiments run on Linux
        return -1
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    if hard == resource.RLIM_INFINITY or soft < hard:
        target = hard if hard != resource.RLIM_INFINITY else 1048576
        try:
            resource.setrlimit(resource.RLIMIT_NOFILE, (target, hard))
        except (ValueError, OSError):
            pass
    return resource.getrlimit(resource.RLIMIT_NOFILE)[0]

GOLDEN_PATH = ROOT / "workloads" / "golden.json"

COLUMNS = ["request_id", "app_id", "class", "input_id", "scheduled_ms", "send_ms", "finish_ms", "latency_ms",
           "http_status", "correct", "error", "queue_ms", "pod", "server_exec_ms", "module_load_us",
           "instantiate_us", "call_us", "server_recv_unix_us", "server_proc_start_unix_us", "memory_request",
           "cpu_quota", "send_lag_ms", "wasmbox_breakdown"]
# wasmbox_breakdown (optimisation experiments, P6/P7 headers): "engine_us|cgroup_setup_us|cgroup_release_us|exec_us|cache_hit";
# P8 images append "|workers_mode|worker_new" (worker|fallback|off, true|false); older images end after cache_hit.
# NA when the image does not send those headers (all formal runs).


@dataclass
class Req:
    scheduled_ms: float
    app_id: str
    cls: str
    input_id: str
    memory_request: float | None = None
    cpu_quota: int | None = None


def load_golden() -> dict[str, str]:
    if not GOLDEN_PATH.exists():
        raise FileNotFoundError("workloads/golden.json missing — run `make build` first")
    return json.loads(GOLDEN_PATH.read_text(encoding="utf-8"))


def read_schedule(path: Path) -> list[Req]:
    out = []
    with open(path, newline="", encoding="utf-8") as f:
        for r in csv.DictReader(f):
            out.append(Req(float(r.get("scheduled_ms") or r["timestamp_ms"]), r["app_id"],
                           r.get("class") or r.get("workload", ""), r["input_id"],
                           float(r["memory_request"]) if r.get("memory_request") not in (None, "", "NA") else None,
                           int(float(r["cpu_quota"])) if r.get("cpu_quota") not in (None, "", "NA") else None))
    out.sort(key=lambda x: x.scheduled_ms)
    return out


class LoadGen:
    def __init__(self, routing: dict[str, dict], inputs: dict, golden: dict[str, str], out_dir: Path,
                 timeout_s: float = 30.0, max_lag_ms: float = 1000.0, max_inflight: int = 20000,
                 ingress_url: str | None = None, stop_event=None):
        env = load_yaml(ROOT / "deployment" / "env.yaml")
        self.ingress = (ingress_url or env["ingress_url"]).rstrip("/")
        self.routing, self.inputs, self.golden = routing, inputs, golden
        self.out_dir = out_dir
        self.timeout_s, self.max_lag_ms, self.max_inflight = timeout_s, max_lag_ms, max_inflight
        self.inflight = 0
        self.rows: list[dict] = []
        self.stop_event = stop_event   # threading.Event: safety stop → remaining requests recorded as dropped

    async def _one(self, sess: aiohttp.ClientSession, r: Req, t0: float) -> None:
        rid = uuid.uuid4().hex[:16]
        row = {c: "NA" for c in COLUMNS}
        row.update(request_id=rid, app_id=r.app_id, **{"class": r.cls}, input_id=r.input_id,
                   scheduled_ms=round(r.scheduled_ms, 3),
                   memory_request=r.memory_request if r.memory_request is not None else "NA",
                   cpu_quota=r.cpu_quota if r.cpu_quota is not None else "NA")
        delay = t0 + r.scheduled_ms / 1000.0 - time.monotonic()
        if delay > 0:
            await asyncio.sleep(delay)
        lag = (time.monotonic() - t0) * 1000.0 - r.scheduled_ms
        row["send_lag_ms"] = round(lag, 3)
        if lag > self.max_lag_ms:
            row.update(error="dropped:generator_lag", correct=False)
            self.rows.append(row)
            return
        if self.stop_event is not None and self.stop_event.is_set():
            row.update(error="dropped:safety_stop", correct=False)
            self.rows.append(row)
            return
        if self.inflight >= self.max_inflight:
            row.update(error="dropped:client_inflight_cap", correct=False)
            self.rows.append(row)
            return
        route = self.routing[r.app_id]
        headers = {"Host": route["host"], "Content-Type": "application/json"}
        if r.memory_request is not None:
            headers["Memory-Request"] = str(r.memory_request)
        if r.cpu_quota is not None:
            headers["cpu_quota"] = str(r.cpu_quota)
        body = json.dumps({"parameter": self.inputs[r.input_id]["param"]})
        self.inflight += 1
        send = time.monotonic()
        row["send_ms"] = round((send - t0) * 1000.0, 3)
        try:
            async with sess.post(self.ingress + route["path"], data=body, headers=headers,
                                 timeout=aiohttp.ClientTimeout(total=self.timeout_s)) as resp:
                text = await resp.text()
                fin = time.monotonic()
                row["http_status"] = resp.status
                h = resp.headers
                row["pod"] = h.get("Pod", "NA")
                row["server_exec_ms"] = h.get("Execution-Time", "NA")
                row["module_load_us"] = h.get("Wasmbox-Module-Load-Us", "NA")
                row["instantiate_us"] = h.get("Wasmbox-Instantiate-Us", "NA")
                row["call_us"] = h.get("Wasmbox-Call-Us", "NA")
                row["server_recv_unix_us"] = h.get("Wasmbox-Recv-Unix-Us", "NA")
                row["server_proc_start_unix_us"] = h.get("Wasmbox-Process-Start-Unix-Us", "NA")
                if "Wasmbox-Cgroup-Setup-Us" in h:
                    row["wasmbox_breakdown"] = "|".join(h.get(k, "NA") for k in (
                        "Wasmbox-Engine-Us", "Wasmbox-Cgroup-Setup-Us", "Wasmbox-Cgroup-Release-Us",
                        "Wasmbox-Exec-Us", "Wasmbox-Module-Cache-Hit"))
                    if "Wasmbox-Cgroup-Workers" in h:  # P8
                        row["wasmbox_breakdown"] += "|" + h["Wasmbox-Cgroup-Workers"] + "|" + h.get("Wasmbox-Worker-New", "NA")
                if resp.status == 200:
                    got = text.removeprefix("WASM output: ").strip()
                    exp = self.golden.get(r.input_id)
                    ok = exp is not None and got == exp
                    row["correct"] = ok
                    row["error"] = "" if ok else f"wrong_output:{got[:80]}"
                else:
                    row["correct"] = False
                    row["error"] = f"http_{resp.status}:{(h.get('Wasmbox-Error') or text)[:80].strip()}"
        except asyncio.TimeoutError:
            fin = time.monotonic()
            row.update(correct=False, error="timeout")
        except aiohttp.ClientError as e:
            fin = time.monotonic()
            msg = " ".join(str(e).split())[:100]
            row.update(correct=False, error=f"transport:{type(e).__name__}:{msg}")
        finally:
            self.inflight -= 1
        row["finish_ms"] = round((fin - t0) * 1000.0, 3)
        row["latency_ms"] = round((fin - send) * 1000.0, 3)
        self.rows.append(row)

    async def run(self, schedule: list[Req], t0_wall: float | None = None, write: bool = True) -> dict:
        self.nofile_soft = raise_nofile_limit()   # per process (spawned shards included)
        conn = aiohttp.TCPConnector(limit=0, ttl_dns_cache=300, keepalive_timeout=60)
        if t0_wall is None:   # single process: small lead so the first requests are not late
            t0_wall = time.time() + 0.5
        t0 = time.monotonic() + (t0_wall - time.time())   # shared wall-clock origin across shard processes
        async with aiohttp.ClientSession(connector=conn) as sess:
            tasks = [asyncio.create_task(self._one(sess, r, t0)) for r in schedule]
            await asyncio.gather(*tasks)
        return self._write(schedule, t0_wall) if write else {}

    def _write(self, schedule: list[Req], t0_wall: float) -> dict:
        self.out_dir.mkdir(parents=True, exist_ok=True)
        rows = sorted(self.rows, key=lambda r: r["scheduled_ms"])
        with open(self.out_dir / "requests.csv", "w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=COLUMNS)
            w.writeheader()
            w.writerows(rows)
        offered = len(schedule)
        dropped = sum(1 for r in rows if str(r["error"]).startswith("dropped:"))
        sent = offered - dropped
        completed = sum(1 for r in rows if r["http_status"] != "NA")
        failed_transport = sum(1 for r in rows if r["error"] in ("timeout",) or str(r["error"]).startswith("transport:"))
        correct = sum(1 for r in rows if r["correct"] is True)
        http_err = sum(1 for r in rows if r["http_status"] not in ("NA", 200))
        summary = {"t0_unix": t0_wall, "offered": offered, "sent": sent, "dropped": dropped,
                   "completed": completed, "failed_transport_or_timeout": failed_transport,
                   "http_errors": http_err, "correct": correct,
                   "conservation_ok": offered == sent + dropped and sent == completed + failed_transport,
                   "max_send_lag_ms": max((float(r["send_lag_ms"]) for r in rows if r["send_lag_ms"] != "NA"), default=None),
                   "client_nofile_soft": raise_nofile_limit()}
        (self.out_dir / "loadgen-summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
        return summary


def _shard_worker(args: tuple) -> list[dict]:
    shard, routing, inputs, golden, out_dir, kw, t0_wall = args
    lg = LoadGen(routing, inputs, golden, out_dir, **kw)
    asyncio.run(lg.run(shard, t0_wall=t0_wall, write=False))
    return lg.rows


def replay(schedule: list[Req], routing: dict, out_dir: Path, procs: int = 1,
           inputs: dict | None = None, golden: dict | None = None, **kw) -> dict:
    """procs > 1: the open-loop schedule is split round-robin over `procs` client processes that share
    one wall-clock origin (one asyncio loop per client CPU), and their rows are merged into one
    requests.csv / summary. Used where a single event loop cannot keep up (Exp03 overload points)."""
    inputs = inputs if inputs is not None else load_yaml(ROOT / "workloads" / "inputs.yaml")["inputs"]
    golden = golden if golden is not None else load_golden()
    lg = LoadGen(routing, inputs, golden, out_dir, **kw)
    if procs <= 1:
        return asyncio.run(lg.run(schedule))
    import multiprocessing as mp
    if kw.get("stop_event") is not None:
        raise ValueError("stop_event is not supported with procs > 1")
    # spawn, not fork: the parent runs collector/watcher threads. The lead covers interpreter start-up;
    # any residual start-up delay shows up as send_lag_ms, never hidden.
    t0_wall = time.time() + 4.0
    shards = [schedule[i::procs] for i in range(procs)]
    with mp.get_context("spawn").Pool(procs) as pool:
        parts = pool.map(_shard_worker, [(s, routing, inputs, golden, out_dir, kw, t0_wall) for s in shards])
    lg.rows = [r for p in parts for r in p]
    s = lg._write(schedule, t0_wall)
    s["client_procs"] = procs
    (out_dir / "loadgen-summary.json").write_text(json.dumps(s, indent=2), encoding="utf-8")
    return s


def main() -> None:  # standalone use: python -m wasabi_exp.loadgen schedule.csv routing.json out/
    ap = argparse.ArgumentParser()
    ap.add_argument("schedule")
    ap.add_argument("routing")
    ap.add_argument("out")
    ap.add_argument("--timeout", type=float, default=30)
    a = ap.parse_args()
    s = replay(read_schedule(Path(a.schedule)), json.loads(Path(a.routing).read_text()), Path(a.out), timeout_s=a.timeout)
    print(json.dumps(s, indent=2))


if __name__ == "__main__":
    main()


def merge_samples(run_dir: Path) -> int:
    """Concatenate samples/<tag>/requests.csv into run_dir/requests.csv with a `sample` column
    (single-request experiments such as Exp01 replay each sample separately)."""
    rows = []
    for p in sorted((run_dir / "samples").glob("*/requests.csv")):
        t0 = json.loads((p.parent / "loadgen-summary.json").read_text())["t0_unix"]
        with open(p, newline="", encoding="utf-8") as f:
            for r in csv.DictReader(f):
                r["sample"] = p.parent.name
                r["t0_unix"] = t0
                rows.append(r)
    with open(run_dir / "requests.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=COLUMNS + ["sample", "t0_unix"])
        w.writeheader()
        w.writerows(rows)
    return len(rows)

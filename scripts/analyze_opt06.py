"""opt06 (P8 resident cgroup worker threads): app B latency (Exp07 metric), WasmBox cgroup-setup breakdown,
worker usage and quota enforcement per run.

Writes results/csv/opt06_cgroup_workers_{runs,summary,quota}.csv. Only valid runs are summarised.
wasmbox_breakdown = engine_us|cgroup_setup_us|cgroup_release_us|exec_us|cache_hit[|workers_mode|worker_new].
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
RAW = ROOT / "results" / "raw" / "opt06_cgroup_workers"
OUT = ROOT / "results" / "csv"


def breakdown(d: pd.DataFrame) -> pd.DataFrame:
    x = d["wasmbox_breakdown"].dropna().astype(str).str.split("|", expand=True)
    for i in range(7):
        if i not in x:
            x[i] = None
    num = x[[0, 1, 2, 3]].apply(pd.to_numeric, errors="coerce")
    num.columns = ["engine_us", "cgroup_setup_us", "cgroup_release_us", "exec_us"]
    num["workers_mode"] = x[5].fillna("NA")
    num["worker_new"] = x[6].fillna("NA")
    return num


def one(req: Path) -> tuple[dict, list[dict]]:
    m = json.loads((req.parent / "metadata.json").read_text())
    d = pd.read_csv(req, low_memory=False)
    case = req.parent.parent.name
    rec = {"case": case, "run_id": req.parent.name, "validity": m.get("validity"), "variant": m.get("variant"),
           "kernel": m.get("kernel"), "favordynmods": bool(m.get("host_cgroup2_favordynmods", False)),
           "n_sent": len(d), "n_ok": int((d["correct"] == True).sum())}  # noqa: E712
    quota = []
    if case.startswith("quota_microbench"):
        ok = d[d["correct"] == True]  # noqa: E712
        for q, g in ok.groupby("cpu_quota"):
            quota.append({"case": case, "run_id": req.parent.name, "validity": m.get("validity"),
                          "quota_mc": int(q), "n": len(g),
                          "server_exec_ms_median": pd.to_numeric(g["server_exec_ms"], errors="coerce").median()})
        return rec, quota
    b = d[(d["app_id"] == "appB") & (d["correct"] == True)]  # noqa: E712
    rec.update(n_b=len(b), b_p50_ms=b["latency_ms"].median(), b_p99_ms=b["latency_ms"].quantile(0.99),
               b_fail=1 - len(b) / max(1, int((d["app_id"] == "appB").sum())))
    if "wasmbox_breakdown" in b and b["wasmbox_breakdown"].notna().any():
        x = breakdown(b)
        rec.update(cgroup_setup_us_p50=x["cgroup_setup_us"].median(),
                   cgroup_setup_us_p99=x["cgroup_setup_us"].quantile(0.99),
                   cgroup_release_us_p50=x["cgroup_release_us"].median(),
                   exec_us_p50=x["exec_us"].median(),
                   worker_share=(x["workers_mode"] == "worker").mean(),
                   fallback_share=(x["workers_mode"] == "fallback").mean(),
                   worker_new=int((x["worker_new"] == "true").sum()))
    return rec, quota


def main() -> int:
    rows, quota = [], []
    for req in sorted(RAW.glob("*/r[0-9][0-9]/requests.csv")):
        r, q = one(req)
        rows.append(r)
        quota += q
    if not rows:
        print("no opt06 data")
        return 1
    r = pd.DataFrame(rows)
    r.to_csv(OUT / "opt06_cgroup_workers_runs.csv", index=False)
    v = r[(r["validity"] == "valid") & ~r["case"].str.startswith("quota_microbench")]
    mets = [c for c in ["b_p50_ms", "b_p99_ms", "b_fail", "cgroup_setup_us_p50", "cgroup_setup_us_p99",
                        "cgroup_release_us_p50", "exec_us_p50", "worker_share", "fallback_share", "worker_new"]
            if c in v]
    s = v.groupby("case")[mets].median()
    s["n_runs"] = v.groupby("case").size()
    s.reset_index().to_csv(OUT / "opt06_cgroup_workers_summary.csv", index=False)
    print(s.round(3).to_string())
    if quota:
        q = pd.DataFrame(quota)
        q = q[q["validity"] == "valid"]
        qs = q.groupby(["case", "quota_mc"])["server_exec_ms_median"].median().unstack()
        qs.reset_index().to_csv(OUT / "opt06_cgroup_workers_quota.csv", index=False)
        print(qs.round(1).to_string())
    print(f"invalid runs: {int((r['validity'] != 'valid').sum())} of {len(r)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

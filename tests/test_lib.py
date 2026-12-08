"""Unit tests for analysis/trace/policy logic (no cluster needed).
Fixtures here are synthetic TEST data only — they never enter results/."""
import math
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
from wasabi_exp import stats, traces, policy, manifests  # noqa: E402


# ----------------------------------------------------------------- stats
def _df(rows):
    df = pd.DataFrame(rows, columns=["scheduled_ms", "latency_ms", "http_status", "correct", "error"])
    df["correct"] = df["correct"].astype(bool)
    df["error"] = df["error"].fillna("")
    return df


def test_quantiles_empty_and_nan():
    q = stats.quantiles([])
    assert all(math.isnan(v) for v in q.values())
    q = stats.quantiles([float("nan"), 1.0, 2.0, 3.0])
    assert q["p50"] == 2.0


def test_run_summary_conservation_and_rates():
    df = _df([
        (0, 10, 200, True, ""), (100, 20, 200, True, ""), (200, None, None, False, "dropped:generator_lag"),
        (300, 30000, None, False, "timeout"), (400, 5, 503, False, "http_503:queue full"),
        (500, 7, 200, False, "wrong_output:x"),
    ])
    s = stats.run_summary(df, duration_s=1.0)
    assert s["offered"] == 6 and s["dropped"] == 1 and s["sent"] == 5
    assert s["correct"] == 2 and s["timeouts"] == 1 and s["http_errors"] == 1 and s["wrong_output"] == 1
    assert s["conservation_ok"]
    assert s["failure_rate"] == pytest.approx(4 / 6)
    assert s["p50"] == 15.0  # only successful requests


def test_run_summary_all_failed_has_nan_quantiles():
    df = _df([(0, None, None, False, "timeout"), (1, None, None, False, "timeout")])
    s = stats.run_summary(df, duration_s=1)
    assert math.isnan(s["p99"]) and s["success_rate"] == 0


def test_across_runs_single_and_empty():
    assert stats.across_runs([])["n_runs"] == 0
    r = stats.across_runs([5.0])
    assert r["median"] == 5.0 and math.isnan(r["ci_lo"])
    r = stats.across_runs([1.0, 2.0, 3.0])
    assert r["median"] == 2.0 and "unreliable" in r["ci_note"]


def test_ratio_and_saving_zero_safe():
    assert math.isnan(stats.ratio(10, 0))
    assert stats.ratio(10, 5) == 2
    assert math.isnan(stats.saving(0, 5))
    assert stats.saving(10, 4) == pytest.approx(0.6)


def test_integrate_duplicates_and_nan():
    # duplicate t=1 collapses (last wins), NaN contributes 0
    v = stats.integrate([0, 1, 1, 2, 3], [2.0, 5.0, 4.0, float("nan"), 9.0])
    assert v == pytest.approx(2 * 1 + 4 * 1 + 0 * 1)
    assert stats.integrate([], []) == 0.0
    assert stats.integrate([5], [3]) == 0.0


# ----------------------------------------------------------------- traces
def test_constant_and_piecewise():
    a = traces.constant_arrivals(10, 2)
    assert len(a) == 20 and a[0] == pytest.approx(50.0)
    p = traces.piecewise_arrivals([(1, 10), (1, 0), (1, 20)])
    assert len(p) == 30 and p.max() < 3000


@pytest.mark.parametrize("pattern", ["uniform", "independent", "correlated"])
def test_synthetic_equal_counts(pattern):
    apps = traces.synthetic_pattern(pattern, n_apps=20, duration_s=600, mean_rps_per_app=2.0,
                                    burst_ratio=10, cycle_s=60, burst_s=10, seed=7)
    counts = {len(v) for v in apps.values()}
    assert counts == {1200}
    assert all(v.max() < 600_000 for v in apps.values())


def test_synthetic_determinism_and_correlation_ordering():
    kw = dict(n_apps=20, duration_s=600, mean_rps_per_app=2.0, burst_ratio=10, cycle_s=60, burst_s=10, seed=3)
    a1 = traces.synthetic_pattern("independent", **kw)
    a2 = traces.synthetic_pattern("independent", **kw)
    assert all(np.array_equal(a1[k], a2[k]) for k in a1)
    mix = [{"class": "light", "weight": 1}]
    classes = {"light": {"input": "prime-low", "memory_request": 32, "cpu_quota": 500}}
    res = {}
    for pat in ["uniform", "independent", "correlated"]:
        arr = traces.synthetic_pattern(pat, **kw)
        rows = [(t, a) for a, ts in arr.items() for t in ts]
        df = pd.DataFrame(rows, columns=["timestamp_ms", "app_id"])
        res[pat] = traces.trace_stats(df, 1.0, 600)
    assert res["correlated"]["aggregate_cv"] > res["independent"]["aggregate_cv"] > res["uniform"]["aggregate_cv"] * 0.99
    assert res["correlated"]["pairwise_pearson_mean"] > 0.9
    assert abs(res["independent"]["pairwise_pearson_mean"]) < 0.3
    assert res["correlated"]["peak_multiplexing_gain"] < res["independent"]["peak_multiplexing_gain"]


def test_trace_stats_constant_series_na():
    df = pd.DataFrame({"timestamp_ms": [100, 1100, 2100, 500], "app_id": ["a", "a", "a", "b"]})
    s = traces.trace_stats(df, 1.0, 3)
    assert s["pairwise_pearson_na_pairs"] == 1  # 'a' is constant (1 per bin) → NA


def test_rates_to_arrivals_exact_count():
    rng = np.random.default_rng(0)
    a = traces.rates_to_arrivals(np.array([1.0, 0.0, 3.0]), 1.0, 7, rng)
    assert len(a) == 7 and not ((a >= 1000) & (a < 2000)).any()


def test_rates_to_arrivals_no_tail_starvation():
    # 0.8 req/bin everywhere except bursts: every 10-bin window must still receive ~8 requests
    rate = traces.per_app_burst_rate(60, 10, 8.0, 0.8, 0.0, 600)
    a = traces.rates_to_arrivals(rate, 1.0, 1200, np.random.default_rng(1))
    assert len(a) == 1200
    per_bin = np.bincount((a // 1000).astype(int), minlength=600)
    low_bins = rate < 1
    win = per_bin[low_bins].reshape(-1, 10).sum(axis=1)
    assert win.min() >= 7 and win.max() <= 9
    assert abs(per_bin[~low_bins].mean() - 8.0) < 0.5


def test_assign_workloads_counts():
    m = traces.assign_workloads([f"a{i}" for i in range(10)],
                                [{"class": "x", "weight": 1}, {"class": "y", "weight": 1}], 1)
    assert sorted(v["class"] for v in m.values()).count("x") == 5


# ----------------------------------------------------------------- policy
def test_policy_bounds_hysteresis_cooldown():
    p = policy.DynamicOverbooking(policy.PolicyConfig(budget_mib=1000, ewma_alpha=1.0))
    # 3 windows of low usage + pressure → +0.25
    for i in range(2):
        assert p.step(i, 0.3, True, False)["r_new"] == 1.0
    assert p.step(2, 0.3, True, False)["r_new"] == 1.25
    # streak restarts after an increase: windows 3,4 hold, window 5 increases again
    assert [p.step(i, 0.3, True, False)["r_new"] for i in (3, 4, 5)] == [1.25, 1.25, 1.5]
    # cooldown isolated (need_windows=1): after a change, 2 windows may not increase
    q = policy.DynamicOverbooking(policy.PolicyConfig(budget_mib=1000, ewma_alpha=1.0, need_windows=1,
                                                      cooldown_windows=2))
    assert [q.step(i, 0.3, True, False)["r_new"] for i in range(5)] == [1.25, 1.25, 1.25, 1.5, 1.5]
    p.st.r = 1.25
    # usage high → immediate -0.5, clamped at 1.0
    assert p.step(10, 0.9, False, False)["r_new"] == 1.0
    assert p.step(11, 0.9, False, False)["reason"] == "usage_high_at_bound"
    # OOM → decrease even at low usage
    p.st.r = 2.0
    assert p.step(12, 0.1, True, True)["r_new"] == 1.5


def test_policy_never_exceeds_max_and_cap_units():
    p = policy.DynamicOverbooking(policy.PolicyConfig(budget_mib=2000, ewma_alpha=1.0, cooldown_windows=0, need_windows=1))
    for i in range(100):
        p.step(i, 0.1, True, False)
    assert p.st.r == 3.0 and p.cap_units() == 6000


def test_policy_ewma_damps_single_spike():
    p = policy.DynamicOverbooking(policy.PolicyConfig(budget_mib=1000, ewma_alpha=0.3))
    p.st.r = 2.0
    p.step(0, 0.5, False, False)
    rec = p.step(1, 0.95, False, False)  # ewma = 0.3*0.95+0.7*0.5 = 0.635 < 0.8
    assert rec["r_new"] == 2.0


def test_policy_rejects_bad_config():
    with pytest.raises(ValueError):
        policy.DynamicOverbooking(policy.PolicyConfig(budget_mib=1, r_init=0.5))


# ----------------------------------------------------------------- manifests
def test_manifest_groups_and_guards():
    apps = [{"app_id": "app000", "kind": "hello"}, {"app_id": "app001", "kind": "prime"}]
    for g, n_docs in (("N", 2), ("W", 2), ("S", 1)):
        y, routing = manifests.build(manifests.GroupSpec(group=g, apps=apps))
        docs = list(yaml.safe_load_all(y))
        assert len(docs) == n_docs and set(routing) == {"app000", "app001"}
        for d in docs:
            c = d["spec"]["template"]["spec"]["containers"][0]["resources"]
            assert c["requests"]["cpu"] != c["limits"]["cpu"]  # Burstable
    # W exposes exactly one module per service
    y, _ = manifests.build(manifests.GroupSpec(group="W", apps=apps))
    mounts = [d["spec"]["template"]["spec"]["containers"][0]["volumeMounts"][1]["subPath"] for d in yaml.safe_load_all(y)]
    assert mounts == ["per-app/app000", "per-app/app001"]
    # F gets superpod fields + annotation; S must not
    spec = manifests.GroupSpec(group="F", apps=apps, superpod=manifests.Superpod(1000, 2000, 6.5),
                               scaling=manifests.Scaling(metric="memory"))
    d = next(yaml.safe_load_all(manifests.build(spec)[0]))
    assert d["spec"]["template"]["spec"]["concurrentResourceRequest"] == 1000
    assert d["spec"]["template"]["metadata"]["annotations"]["features.knative.dev/superpod"] == "Enabled"
    with pytest.raises(ValueError):
        manifests.build(manifests.GroupSpec(group="S", apps=apps, superpod=manifests.Superpod()))
    with pytest.raises(ValueError):
        manifests.build(manifests.GroupSpec(group="N", apps=apps, scaling=manifests.Scaling(metric="memory")))


def test_manifest_yaml11_boolish_labels_are_quoted():
    """Kubernetes decodes bare N/y/on as bool (YAML 1.1); group label 'N' broke kubectl apply."""
    import yaml as _y
    from wasabi_exp import manifests as m
    out, _ = m.build(m.GroupSpec(group="N", apps=[{"app_id": "a", "kind": "hello"}], run_label="t"))
    assert "wasabi-exp/group: 'N'" in out
    assert "'y'" in m.dump({"k": "y"}) and _y.safe_load(m.dump({"k": "N"}))["k"] == "N"


def test_thread_subclasses_do_not_shadow_thread_internals():
    """`self._stop = Event()` in a Thread subclass breaks Thread.join() ('Event' object is not callable)."""
    import inspect, threading
    from wasabi_exp import collector, kube, queuepoll
    internals = {n for n in vars(threading.Thread) if n.startswith("_") and not n.startswith("__")}
    for mod in (collector, kube, queuepoll):
        for _, cls in inspect.getmembers(mod, inspect.isclass):
            if issubclass(cls, threading.Thread) and cls is not threading.Thread:
                src = inspect.getsource(cls)
                bad = [n for n in internals if f"self.{n} =" in src]
                assert not bad, (cls.__name__, bad)


def test_policy_projected_peak_guard_blocks_unsafe_raise():
    """opt03 v2: a raise is blocked when the recent peak, scaled to the new ratio, would exceed the limit."""
    kw = dict(budget_mib=1000, ewma_alpha=1.0, need_windows=1, cooldown_windows=0)
    v1 = policy.DynamicOverbooking(policy.PolicyConfig(**kw))
    v2 = policy.DynamicOverbooking(policy.PolicyConfig(guard="projected_peak", projected_peak_max=0.85, **kw))
    # low average (0.3) but recent peak 0.72 (synchronized spikes at r=1.0): 0.72 * 1.25 = 0.9 > 0.85
    r1 = v1.step(0, 0.3, True, False, window_peak_frac=0.72)
    r2 = v2.step(0, 0.3, True, False, window_peak_frac=0.72)
    assert r1["r_new"] == 1.25 and r2["r_new"] == 1.0 and r2["reason"] == "raise_blocked_projected_peak"
    # low peak (0.21, low_actual): both raise
    v3 = policy.DynamicOverbooking(policy.PolicyConfig(guard="projected_peak", **kw))
    assert v3.step(0, 0.2, True, False, window_peak_frac=0.21)["r_new"] == 1.25
    # OOM still forces a decrease under v2
    v3.step(1, 0.2, True, False, window_peak_frac=0.21)
    assert v3.step(2, 0.2, False, True, window_peak_frac=0.99)["reason"] == "oom_or_restart"


def test_policy_default_guard_unchanged():
    p = policy.DynamicOverbooking(policy.PolicyConfig(budget_mib=1000))
    assert p.cfg.guard == "ewma"


def test_manifest_p8_cgroup_workers_env_opt_in():
    apps = [{"app_id": "app000", "kind": "prime"}]

    def env(**w):
        spec = manifests.GroupSpec(group="S", apps=apps, wasmbox=manifests.WasmBoxEnv(**w))
        d = next(yaml.safe_load_all(manifests.build(spec)[0]))
        return {e["name"]: e.get("value") for e in d["spec"]["template"]["spec"]["containers"][0]["env"]}
    # default: formal manifests unchanged (no P8 env at all)
    assert not any(k.startswith("CGROUP_WORKERS") for k in env())
    e = env(module_cache=True, cgroup_workers=True, cgroup_workers_max=64, cgroup_workers_prewarm=4)
    assert e["CGROUP_WORKERS"] == "true" and e["CGROUP_WORKERS_MAX"] == "64" and e["CGROUP_WORKERS_PREWARM"] == "4"
    assert e["PER_REQUEST_CGROUP"] == "true" and e["WASM_MODULE_CACHE"] == "true"

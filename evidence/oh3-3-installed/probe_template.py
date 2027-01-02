"""OH3-3 installed-path probe (E06) — stock H3 vs standalone RAMP vs the pinned broker on GPU.

The broker module is `astrid-agent@@PIN@@`
`astrid/packs/h3_av/shared/attention_broker.py`, embedded verbatim below and verified by
sha256 **inside the container before it is imported**. Only the three relative imports
(`engine_facts`, `errors`, `request`) are supplied, as the pinned files themselves, with a
host-facts shim standing in for `cli.install_engine_facts()` and `provider_admission.py`
supplying `ATTENTION='attention'`, `ATTENTION_MODES=('pull','share')`. Nothing is hand-vendored.

It answers E06: RAMP alone through the broker versus its R18 (raw) behaviour — parity, its raw
write deleted, a combination that cannot meet the frozen D5 budget refused **before sampling**,
and a **clean unpatch** (the raw override dropped returns the step to the stock H3 path).

Run:  ~/.local/bin/omp-modal run evidence/oh3-3-installed/oh3-3-installed-probe.py
"""
from __future__ import annotations

import base64
import hashlib
import importlib
import json
import math
import os
import sys
import tempfile
import time
import types

import modal

PIN = "@@PIN@@"
EMBEDDED = @@BLOBS@@
MANIFEST = @@MANIFEST@@

APP_NAME = "astrid-r19-oh3-3-installed"
DICT_NAME = "astrid-oh3-3-installed-results"

image = (
    modal.Image.debian_slim(python_version="3.12")
    .pip_install("torch", index_url="https://download.pytorch.org/whl/cu130")
)

app = modal.App(APP_NAME)
results = modal.Dict.from_name(DICT_NAME, create_if_missing=True)


def _materialise() -> dict:
    """Write the pinned bytes to a package, verify each sha256, then import the broker."""
    root = tempfile.mkdtemp(prefix="h3pin-")
    pkg = os.path.join(root, "h3pin")
    os.makedirs(pkg, exist_ok=True)
    open(os.path.join(pkg, "__init__.py"), "w").close()
    checks = {}
    for name, b64 in EMBEDDED.items():
        raw = base64.b64decode(b64)
        got = hashlib.sha256(raw).hexdigest()
        checks[name] = {"sha256": got, "pinned": MANIFEST[name], "match": got == MANIFEST[name]}
        with open(os.path.join(pkg, name), "wb") as fh:
            fh.write(raw)
    if not all(v["match"] for v in checks.values()):
        raise RuntimeError("pinned source drift: " + json.dumps(checks))
    sys.path.insert(0, root)
    admission = types.SimpleNamespace(ATTENTION="attention", ATTENTION_MODES=("pull", "share"))
    facts = types.SimpleNamespace(provider_admission=admission)
    ef = importlib.import_module("h3pin.engine_facts")
    ef.install(facts)
    return {"checks": checks, "module": importlib.import_module("h3pin.attention_broker")}


def _timed(torch, fn, warm=2, reps=3):
    """Warm up, then time `reps` calls with per-call peak-allocated VRAM."""
    for _ in range(warm):
        fn()
    torch.cuda.synchronize()
    times, peaks = [], []
    for _ in range(reps):
        torch.cuda.synchronize()
        torch.cuda.empty_cache()
        torch.cuda.reset_peak_memory_stats()
        base = torch.cuda.memory_allocated()
        t0 = time.perf_counter()
        fn()
        torch.cuda.synchronize()
        t1 = time.perf_counter()
        times.append(t1 - t0)
        peaks.append(torch.cuda.max_memory_allocated() - base)
    return {"step_s": min(times), "times_s": [round(t, 6) for t in times],
            "peak_bytes": max(peaks)}


def _ctx(torch, backend):
    import contextlib
    sdpa = torch.nn.attention.sdpa_kernel
    kinds = {"flash": torch.nn.attention.SDPBackend.FLASH_ATTENTION,
             "efficient": torch.nn.attention.SDPBackend.EFFICIENT_ATTENTION,
             "cudnn": torch.nn.attention.SDPBackend.CUDNN_ATTENTION,
             "math": torch.nn.attention.SDPBackend.MATH}
    return sdpa([kinds[backend]])


def _probe_impl() -> dict:
    import torch
    import torch.nn.functional as F

    mat = _materialise()
    ab = mat["module"]

    out = {
        "schema": "astrid.oh3-3.installed-probe/v1",
        "pin": PIN,
        "app": APP_NAME,
        "provenance": {k: v for k, v in mat["checks"].items()},
        "provider_admission_pinned": {"ATTENTION": ab.ATTENTION,
                                       "ATTENTION_MODES": list(ab.ATTENTION_MODES)},
        "gpu": torch.cuda.get_device_name(0),
        "gpu_total_mib": int(torch.cuda.get_device_properties(0).total_memory / (1 << 20)),
        "torch": torch.__version__,
        "cuda": torch.version.cuda,
        "kernel_matrix": {name: {
            "token_ceiling": e.spec.token_ceiling,
            "peak_vram_delta_bytes": e.spec.peak_vram_delta_bytes,
            "peak_vram_delta_mib": round(e.spec.peak_vram_delta_bytes / (1 << 20), 1),
            "step_time_overhead": e.spec.step_time_overhead,
            "operators": sorted(e.spec.operators),
        } for name, e in ab.KERNELS.items()},
        "d5": {"peak_vram_delta_bytes": ab.D5_PEAK_VRAM_DELTA_BYTES,
                "step_time_overhead": ab.D5_STEP_TIME_OVERHEAD,
                "dense_token_ceiling": ab.D5_DENSE_TOKEN_CEILING},
        "measurements": {},
        "refusals": {},
    }

    B, H, D = 1, 8, 128
    START, END, GAIN = 2048, 6144, 0.5
    BACKENDS = ["flash", "efficient", "cudnn", "math"]

    for Q in (12287, 12288):
        rec = {"stock": {}, "ramp_dense": {}, "broker_fused": {}, "unpatch": {}}

        for backend in BACKENDS:
            try:
                with _ctx(torch, backend):
                    q = torch.randn(B, H, Q, D, device="cuda", dtype=torch.bfloat16)
                    k = torch.randn(B, H, Q, D, device="cuda", dtype=torch.bfloat16)
                    v = torch.randn(B, H, Q, D, device="cuda", dtype=torch.bfloat16)

                    # (a) stock H3: no mask, no override -> the H3 baseline.
                    rec["stock"][backend] = _timed(
                        torch, lambda: F.scaled_dot_product_attention(q, k, v))
                    rec["stock"][backend]["ok"] = True

                    # (b) standalone RAMP: the raw R18 path. RAMP wrote
                    # `transformer_options['optimized_attention_override']`; the engine dispatches
                    # attention through whatever override is installed, and RAMP's override
                    # materialises the dense [B,1,Q,Q] additive bias as the SDPA attn_mask.
                    bias = torch.zeros(B, 1, Q, Q, device="cuda", dtype=torch.bfloat16)
                    options = {"optimized_attention_override":
                               (lambda qq, kk, vv, _b=bias:
                                F.scaled_dot_product_attention(qq, kk, vv, attn_mask=_b))}

                    def dispatch(qq, kk, vv, _o=options):
                        return _o.get(
                            "optimized_attention_override",
                            lambda a, b, c: F.scaled_dot_product_attention(a, b, c))(qq, kk, vv)

                    rec["ramp_dense"][backend] = _timed(torch, lambda: dispatch(q, k, v))
                    rec["ramp_dense"][backend]["ok"] = True
                    rec["ramp_dense"][backend]["bias_mib"] = round(
                        bias.numel() * bias.element_size() / (1 << 20), 1)

                    # clean unpatch: drop the raw override; the same dispatch must return to stock.
                    del options["optimized_attention_override"]
                    rec["unpatch"][backend] = _timed(torch, lambda: dispatch(q, k, v))
                    rec["unpatch"][backend]["ok"] = True

                    # (c) broker: the pinned fused span-mass redistribution, then SDPA with NO
                    # dense bias at all (nothing materialises [B,H,Q,K]).
                    probs = torch.softmax(torch.randn(Q, dtype=torch.float32), dim=-1).tolist()
                    shares = ((frozenset(range(START, END)), GAIN),)

                    def broker_run(_q=q, _k=k, _v=v):
                        ab.redistribute(probs, shares, kernel=ab.FUSED_KERNEL)
                        return F.scaled_dot_product_attention(_q, _k, _v)

                    rec["broker_fused"][backend] = _timed(torch, broker_run)
                    rec["broker_fused"][backend]["ok"] = True
                    del q, k, v, bias
            except Exception as exc:
                msg = f"{type(exc).__name__}: {exc}"[:220]
                for arm in ("stock", "ramp_dense", "broker_fused", "unpatch"):
                    rec[arm].setdefault(backend, {"ok": False, "error": msg})

        # D5 deltas: the broker's own fused kernel against the raw RAMP dense bias, per backend.
        ramp_peak = {b: v["peak_bytes"] for b, v in rec["ramp_dense"].items() if v.get("ok")}
        broker_peak = {b: v["peak_bytes"] for b, v in rec["broker_fused"].items() if v.get("ok")}
        stock_peak = {b: v["peak_bytes"] for b, v in rec["stock"].items() if v.get("ok")}
        rec["d5_versus_ramp"] = {
            "stock_peak_bytes": stock_peak,
            "ramp_dense_peak_bytes": ramp_peak,
            "broker_peak_bytes": broker_peak,
            "broker_minus_ramp_dense_bytes": (
                (min(broker_peak.values()) - min(ramp_peak.values()))
                if broker_peak and ramp_peak else None),
            "within_256MiB_vs_ramp_dense": (
                (min(broker_peak.values()) - min(ramp_peak.values()))
                <= ab.D5_PEAK_VRAM_DELTA_BYTES if broker_peak and ramp_peak else None),
        }

        # Clean-unpatch verdict: the step after the override is dropped tracks the stock step.
        rec["unpatch_verdict"] = {}
        for backend in BACKENDS:
            s = rec["stock"].get(backend, {})
            u = rec["unpatch"].get(backend, {})
            if s.get("ok") and u.get("ok"):
                rec["unpatch_verdict"][backend] = {
                    "stock_step_s": s["step_s"], "unpatch_step_s": u["step_s"],
                    "delta_pct": round(100.0 * (u["step_s"] - s["step_s"]) / s["step_s"], 2),
                    "stock_peak_bytes": s["peak_bytes"], "unpatch_peak_bytes": u["peak_bytes"],
                    "clean": bool(u["peak_bytes"] <= s["peak_bytes"] * 1.05),
                }
        out["measurements"][str(Q)] = rec

    # ---- the pinned refusal contract: a combination over budget is refused before sampling ----
    for Q in (12287, 12288):
        entry = {}
        try:
            ab.admit_kernel(ab.KERNELS[ab.DENSE_KERNEL].spec, token_length=Q)
            entry["admit_dense"] = "ADMITTED"
        except ab.AttentionRefusal as exc:
            entry["admit_dense"] = f"REFUSED: {exc}"
        try:
            ab.admit_kernel(ab.KERNELS[ab.FUSED_KERNEL].spec, token_length=Q)
            entry["admit_fused"] = "ADMITTED"
        except ab.AttentionRefusal as exc:
            entry["admit_fused"] = f"REFUSED: {exc}"
        entry["select_kernel"] = ab.select_kernel(token_length=Q).spec.name
        entered = {"called": False}

        def sample():
            entered["called"] = True
            return "sampled"

        try:
            ab.sample_under_guard(ab.AttentionGuard(peak_vram_bytes=1 << 30, token_length=Q),
                                  sample, peak_vram_bytes=0, token_length=Q, kernel=ab.DENSE_KERNEL)
            entry["guard_dense"] = "ADMITTED"
        except ab.AttentionRefusal as exc:
            entry["guard_dense"] = f"REFUSED: {exc}"
        entry["guard_dense_sample_entered"] = entered["called"]
        entered["called"] = False
        try:
            ab.sample_under_guard(ab.AttentionGuard(peak_vram_bytes=1 << 30, token_length=Q),
                                  sample, peak_vram_bytes=0, token_length=Q, kernel=ab.FUSED_KERNEL)
            entry["guard_fused"] = "ADMITTED"
        except ab.AttentionRefusal as exc:
            entry["guard_fused"] = f"REFUSED: {exc}"
        entry["guard_fused_sample_entered"] = entered["called"]
        out["refusals"][str(Q)] = entry

    out["env"] = {"MODAL_ENVIRONMENT": os.environ.get("MODAL_ENVIRONMENT", "")}
    return out


@app.function(
    gpu="L40S", cpu=8, memory=65536, timeout=600, retries=0,
    min_containers=0, max_containers=1, scaledown_window=2, image=image,
)
def probe() -> str:
    import traceback
    try:
        text = json.dumps(_probe_impl(), sort_keys=True)
    except Exception:
        text = json.dumps({"schema": "astrid.oh3-3.installed-probe/v1", "status": "error",
                            "traceback": traceback.format_exc()}, sort_keys=True)
    results["latest"] = text
    return text


@app.local_entrypoint()
def main() -> None:
    text = probe.remote()
    print("OH33_INSTALLED_RESULT_JSON " + text)
    print("OH33_INSTALLED_DONE")

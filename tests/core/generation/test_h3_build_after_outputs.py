"""Proof node ``h3_contribution_build_and_after_outputs_end_to_end`` (Plan 32 T6b-3).

``find_entry("h3")`` is the ``vibecomfy.workflows`` contribution, not an action entry. The
production engine methods (``ComfyUIEngine.prepare`` / ``run`` / ``finish``) run its real
``build`` and ``after_outputs`` on CPU: build prepares and compiles once and saves its state in
the job directory; after_outputs composes and verifies from that state without preparing or
compiling again.
"""
import hashlib
import json
import subprocess
from copy import deepcopy
from pathlib import Path

import pytest

from astrid.core.execution.build_commitment import retain_context
from astrid.core.generation import entries
from astrid.core.generation import engine_facts  # noqa: F401  (the facts the engine hands the hooks)
from tests.helpers.steerable_motion import host_root, import_module

# Every test here runs the stock generator: the pinned Steerable Motion snapshot.
pytestmark = [pytest.mark.usefixtures("steerable_motion_host"), pytest.mark.timeout(900)]

REQUEST = Path(__file__).resolve().parents[2] / "fixtures" / "h3_cpu" / "request.v2.json"


def _native_request():
    request = json.loads(REQUEST.read_text())
    # The timeline prefix selects continuation without the legacy public switch.
    del request["continuation"]
    return request


def _write_request(tmp_path, request):
    path = tmp_path / "request.json"
    path.write_text(json.dumps(request))
    return path


def _seal(receipt):
    receipt.pop("receipt_digest", None)
    receipt["receipt_digest"] = hashlib.sha256(json.dumps(
        receipt, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()
    return receipt


def fixture_receipt_for_native_snapshot(snapshot):
    """Synthetic identity-matched data, not a CPU-kit run or measured cost."""
    document = snapshot.as_dict()
    owners = sorted(document["selected"])
    assert owners
    # Native contributions declare zero additional evaluations. These test
    # counters are fixed fixture values, not measurements inferred from cost.
    assert all(document["footprints"][owner]["cost"][0] == 0 for owner in owners)
    engine = {"comfyui": {"repository": "https://example.invalid/fixture.git",
                          "revision": "b" * 40}, "packages": {"torch": "fixture"}}
    adapters = {owner: {"source_tree_sha256": "c" * 64,
                        "adapter_sha256": "d" * 64, "symbol": "fixture_apply"}
                for owner in owners}

    def probe(selected):
        return _seal({"api": 1, "status": "verified compiles", "kit_sha256": "a" * 64,
                      "snapshot_digest": snapshot.digest, "selected": selected,
                      "engine": engine, "adapters": {owner: adapters[owner] for owner in selected},
                      "observed": {"model_calls": 1, "baseline_model_calls": 1,
                                   "worker_routes_reachable": False},
                      "findings": [], "limits": ["synthetic projection fixture; no executed kit or live proof"],
                      "individual_measurements": []})

    receipt = probe(owners)
    if len(owners) > 1:
        receipt["individual_measurements"] = [probe([owner]) for owner in owners]
        _seal(receipt)
    # This fixture stands in for the host's independent expected record.
    expected = {"receipt_digest": receipt["receipt_digest"], "kit_sha256": "a" * 64,
                "engine": deepcopy(engine), "adapters": deepcopy(adapters)}
    return receipt, expected


def _admitted_context(proposal):
    retained = retain_context({"build_commitment": proposal}, task_id="task-1", attempt_id="attempt-1")
    return retained.for_role("vibecomfy_run:0")


def _video(path, *, seconds=3, size="1024x576", frames=None):
    command = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i", f"color=c=blue:s={size}:r=24:d={seconds}",
               "-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}"]
    if frames:
        command += ["-frames:v", str(frames)]
    subprocess.run([*command, "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(path)],
                   check=True, timeout=120)
    return path


def test_h3_is_the_contribution_not_an_action_entry():
    entry = entries.find_entry("h3")
    assert entry["source"] == "user-entry" and entry["contribution"] == "steerable_motion.h3"
    assert "action" not in entry
    assert entry["hooks_declared"] == ["build", "after_outputs"]
    assert [(p["name"], p["type"]) for p in entry["inputs"]] == [
        ("request", "file"), ("asset_map", "file_map"), ("prompt", "string"), ("image_ref", "file"),
        ("video_ref", "file"), ("frames", "integer"), ("seed", "integer"), ("steps", "integer")]
    assert all(isinstance(need, dict) for need in entry["needs"])
    description = entries.describe_entry("h3", mode="i2v", _native=True)
    assert description["source"] == "workflow" and "action" not in description
    assert [p["name"] for p in description["inputs"]] == [
        "request", "asset_map", "prompt", "image_ref", "video_ref", "frames", "seed", "steps"]


def test_h3_contribution_build_and_after_outputs_end_to_end(tmp_path, steerable_motion_host):
    engine = entries.engine_table()["comfyui"]
    entry = entries.find_entry("h3")
    source = _video(tmp_path / "source.mp4", frames=57)
    request = _native_request()
    asset_map = {request["media"][0]["asset"]["id"]: str(source), "source": str(source)}
    inputs = {"request": str(_write_request(tmp_path, request)), "asset_map": asset_map}
    job_dir = tmp_path / "job"

    built = entries.build_entry(entry, inputs, job_dir)
    assert built is not None and {"workflow", "bindings", "plan"} <= set(built)
    assert built["plan"]["request_digest"] and built["bindings"]
    assert built["plan"]["resolved_job_view"]["job_digest"] == built["plan"]["job_digest"]
    assert built["plan"]["resolved_job_view"]["compilation_digest"] == built["plan"]["compilation_digest"]
    assert built["plan"]["resolved_job_view"]["contribution_snapshot_digest"] == built["plan"]["contribution_snapshot_digest"]
    assert built["plan"]["resolved_job_view"]["providers"] == built["plan"]["providers"]
    assert built["plan"]["resolved_job_view"]["provider_requirements"] == built["plan"]["provider_requirements"]
    assert built["plan"]["resolved_job_view"]["raw_sampled_frame_count"] == 90
    assert built["plan"]["resolved_job_view"]["delivered_frame_count"] == 96
    state = job_dir / "h3" / "build-state.json"
    assert state.is_file()

    hooks = entries.entry_hooks(entry)
    assert set(hooks) == {"build", "after_outputs"}
    generated = _video(tmp_path / "generated.mp4", seconds=4.5)
    calls = []

    class Local:
        def ensure_running(self):
            return "http://127.0.0.1:8188"

        def submit(self, url, workflow):
            calls.append(("submit", workflow))
            return [str(generated)]

    class NoCommands:
        def __getattr__(self, name):
            return lambda *a, **k: None

    job = {**entries.entry_job(entry, inputs, job_dir, hooks=hooks),
           "manifest": {"models": [], "extra": {"nodes": []}},
           "execution_context": _admitted_context(built["transport"].build_commitment)}
    original_commands = engine.commands
    engine.commands = NoCommands()
    try:
        outputs = engine.run(job, Local())  # prepare (build), align, submit, finish (after_outputs)
    finally:
        engine.commands = original_commands
    assert [c[0] for c in calls] == ["submit"] and calls[0][1] is not None
    assert outputs and Path(outputs[0]).is_file() and Path(outputs[0]) != generated

    # after_outputs alone must not run prepare or compile again: it reads build's saved state.
    import importlib
    stages = import_module(steerable_motion_host, "generation.stages")
    original = stages.compile_stages
    stages.compile_stages = lambda *a, **k: pytest.fail("after_outputs re-ran prepare/compile")
    try:
        again = engine.finish(job, [str(generated)])
    finally:
        stages.compile_stages = original
    assert again and Path(again[0]).is_file()


def test_the_run_actions_after_outputs_spec_composes_the_candidate(tmp_path):
    """vibecomfy.run's ``--after-outputs-job`` (what the facade passes) resolves h3's hook and composes."""
    import importlib
    entry = entries.find_entry("h3")
    source = _video(tmp_path / "source.mp4", frames=57)
    request = _native_request()
    inputs = {"request": str(_write_request(tmp_path, request)), "asset_map": {request["media"][0]["asset"]["id"]: str(source), "source": str(source)}}
    job_dir = tmp_path / "job"
    built = entries.build_entry(entry, inputs, job_dir)
    job = entries.entry_job(entry, inputs, job_dir, hooks={})
    spec = json.dumps({"entry": "h3", "job_dir": str(job_dir), "inputs": job["inputs"], "files": job["files"],
                       "execution_context": _admitted_context(built["transport"].build_commitment)})
    run = importlib.import_module("astrid.packs.vibecomfy.actions.run.run")
    after_outputs = run._after_outputs(spec)
    generated = _video(tmp_path / "generated.mp4", seconds=4.5)
    produced = after_outputs([generated])
    assert Path(produced[0]).is_file() and Path(produced[0]) != generated
    evidence = produced.producer_evidence
    for key in ("request_digest", "job_digest", "compilation_digest", "contribution_snapshot_digest", "canvas"):
        assert evidence["view"][key] == built["plan"]["resolved_job_view"][key]
    assert evidence["view"]["requested_grants"] == built["plan"]["resolved_job_view"]["requested_grants"]
    assert "/tmp/" not in str(evidence["view"])
    assert run._after_outputs("{}") is None


def test_settled_hook_refuses_same_digest_resolved_view_corruption(tmp_path):
    import importlib

    entry = entries.find_entry("h3")
    source = _video(tmp_path / "source.mp4", frames=57)
    request = _native_request()
    inputs = {"request": str(_write_request(tmp_path, request)),
              "asset_map": {request["media"][0]["asset"]["id"]: str(source), "source": str(source)}}
    job_dir = tmp_path / "job"
    built = entries.build_entry(entry, inputs, job_dir)
    context = _admitted_context(built["transport"].build_commitment)
    state_path = job_dir / "h3" / "build-state.json"
    state = json.loads(state_path.read_text())
    # Preserve every digest label and alter one view field the prior hook trusted.
    state["plan"]["resolved_job_view"]["prompt"] = "altered while digests stay unchanged"
    state_path.write_text(json.dumps(state))
    job = entries.entry_job(entry, inputs, job_dir, hooks={})
    spec = json.dumps({"entry": "h3", "job_dir": str(job_dir),
                       "inputs": job["inputs"], "files": job["files"], "execution_context": context})
    run = importlib.import_module("astrid.packs.vibecomfy.actions.run.run")
    generated = _video(tmp_path / "generated.mp4", seconds=4.5)
    with pytest.raises(ValueError, match="admitted build commitment"):
        run._after_outputs(spec)([generated])


@pytest.mark.parametrize("receipt_case", ["absent-receipt", "unverified", "verified", "absent-labels"])
def test_managed_settlement_readback_keeps_exact_resolved_view_after_scratch_removal(
        tmp_path, monkeypatch, receipt_case, steerable_motion_host):
    import hashlib
    import importlib
    import shutil
    from types import SimpleNamespace

    entry = entries.find_entry("h3")
    hooks = entries.entry_hooks(entry)
    if receipt_case == "absent-labels":
        generation = import_module(steerable_motion_host, "h3.generation")
        original_assembly = generation.prepare_socket_assembly

        def assembly_without_labels(*args, **kwargs):
            result = original_assembly(*args, **kwargs)
            del result["receipt_labels"]
            return result

        monkeypatch.setattr(generation, "prepare_socket_assembly", assembly_without_labels)

    from astrid.sdk.results import InvocationResult, _reconstruct_generation_result
    from tests.test_producer_evidence_f06 import _managed_payload, _write_production

    prompt = "A kite with <Image 1>; reference https://example.com/a?q=1"
    source = _video(tmp_path / "source.mp4", frames=57)
    request = _native_request()
    request["prompt"] = prompt
    request["media"].append({"id": "reference", "asset": {"id": "reference", "modality": "image"},
                             "role": "reference", "modality": "image"})
    image = tmp_path / "reference.png"
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi",
                    "-i", "color=c=red:s=64x64", "-frames:v", "1", str(image)],
                   check=True, timeout=120)
    request_path = _write_request(tmp_path, request)
    inputs = {"request": str(request_path),
              "asset_map": {request["media"][0]["asset"]["id"]: str(source), "source": str(source),
                            "reference": str(image)}}
    job_dir = tmp_path / "job"
    engine = entries.engine_table()["comfyui"]
    stages = import_module(steerable_motion_host, "generation.stages")
    serialized = []
    original_serializer = stages._sealed_plan

    def observe_serializer(*args, **kwargs):
        plan = original_serializer(*args, **kwargs)
        serialized.append(plan["resolved_job_view"])
        return plan

    monkeypatch.setattr(stages, "_sealed_plan", observe_serializer)
    with monkeypatch.context() as host:
        if receipt_case in {"verified", "unverified"}:
            snapshot_from_job = import_module(steerable_motion_host, "providers.contributions").snapshot_from_job

            baseline = engine.dry_run(entries.entry_job(entry, inputs, tmp_path / "baseline", hooks=hooks))
            snapshot = snapshot_from_job(baseline["plan"]["resolved_job_view"]["job"])
            receipt, expected = fixture_receipt_for_native_snapshot(snapshot)
            proof = {"receipt": receipt}
            if receipt_case == "verified":
                proof["expected"] = expected
            facts = SimpleNamespace(**{**vars(engine_facts.comfyui_facts()), "extension_facts": {
                "steerable_motion.testkit_proofs": {snapshot.digest: proof},
            }})
            host.setattr(engine_facts, "comfyui_facts", lambda: facts)
        serialized.clear()  # Exclude the optional test-kit baseline dry run.
        built = engine.dry_run(entries.entry_job(entry, inputs, job_dir, hooks=hooks))
    compilation = json.loads((job_dir / "h3/retained-compilation/compilation.json").read_text())
    dry_view = built["plan"]["resolved_job_view"]
    assert serialized and all(view == dry_view for view in serialized)
    assert dry_view["canvas"] == {"width": 1024, "height": 576}
    assert dry_view["delivered_frame_count"] == 96
    assert "observed_delivery" not in dry_view
    assert "observed_delivery" not in built["plan"]
    labels = dry_view["contribution_receipt_labels"]
    if receipt_case == "absent-labels":
        assert "receipt_labels" not in compilation["socket_assembly"]
    else:
        assert labels == compilation["socket_assembly"]["receipt_labels"]
    assert labels["cost"]["declared_evaluations_per_step"] == dry_view["job"]["contribution_snapshot"]["document"]["cost"]
    if receipt_case == "verified":
        assert labels["combination_status"] == "verified"
        assert labels["cost"]["measured_additional_evaluations"] == {
            "step_index": 0, "value": 0, "scope": "tiny CPU test-kit step"}
        assert labels["testkit"]["limits"] == ["synthetic projection fixture; no executed kit or live proof"]
        assert labels["testkit"]["scope"] == "verified compilation in the CPU test kit"
    else:
        assert labels["combination_status"] == "untested"
        assert labels["cost"]["measured_additional_evaluations"] is None
        assert labels["testkit"] is None
    assert dry_view["job"]["contribution_snapshot"]["document"]["combination_status"] == "untested"

    # The submitted after_outputs hook must reconstruct the same serialized
    # view from authenticated build state; no alternative view writer.
    serialized.clear()
    proposed = stages.build_commitment_proposal(stages.load_build_state(job_dir / "h3"))
    context = _admitted_context(proposed)
    job = entries.entry_job(entry, inputs, job_dir, hooks={})
    spec = json.dumps({"entry": "h3", "job_dir": str(job_dir),
                       "inputs": job["inputs"], "files": job["files"], "execution_context": context})
    run = importlib.import_module("astrid.packs.vibecomfy.actions.run.run")
    after_outputs = run._after_outputs(spec)
    generated = _video(tmp_path / "generated.mp4", seconds=4.5)
    producer_root = tmp_path / "producer"
    payload = _managed_payload(producer_root)
    payload["evidence"]["producer"]["secret"] = "SENSITIVE_SENTINEL"
    media = generated.read_bytes()
    (producer_root / payload["outputs"][0]["path"]).write_bytes(media)
    payload["outputs"][0].update(bytes=len(media), sha256=hashlib.sha256(media).hexdigest())
    production = _write_production(producer_root, payload)
    host_root = tmp_path / "host"
    manifest = run._materialize_managed_generation_result(
        host_root, production, task_identity="task-1", attempt_identity="attempt-1",
        workflow_path=request_path, after_outputs=after_outputs,
    )
    managed = manifest["managed_generation_result"]
    assert "secret" not in managed["evidence"]["producer"]
    association = next(row for row in manifest["outputs"] if row["output_port"] == "result_manifest")
    stored_envelope = (host_root / "outputs" / "managed-generation-result.json").read_bytes()
    envelope_digest = hashlib.sha256(stored_envelope).hexdigest()
    assert association["content_hash"] == f"sha256:{envelope_digest}"
    # Model the Runtime CAS boundary: read back the exact bytes by the settled
    # object digest after local scratch is gone, then parse those stored bytes.
    cas = {association["content_hash"]: stored_envelope}
    shutil.rmtree(job_dir)
    shutil.rmtree(host_root)
    shutil.rmtree(producer_root)
    assert not any(root.exists() for root in (job_dir, host_root, producer_root))
    stored_bytes = cas[association["content_hash"]]
    assert hashlib.sha256(stored_bytes).hexdigest() == envelope_digest
    stored_manifest = json.loads(stored_bytes)
    assert stored_manifest == managed
    assert stored_bytes == json.dumps(stored_manifest, sort_keys=True, separators=(",", ":"),
                                      ensure_ascii=False).encode("utf-8")
    primary_output = next(row for row in stored_manifest["outputs"] if row.get("ordinal") == 0)
    primary_association = {"output_port": "vibecomfy_run", "ordinal": 0, "role": "artifact",
                           "content_hash": f"sha256:{primary_output['sha256']}", "task_id": "task-1",
                           "attempt_id": "attempt-1"}
    manifest_association = {"output_port": "result_manifest", "object_id": f"sha256:{envelope_digest}",
                            "task_id": "task-1", "attempt_id": "attempt-1"}
    raw = {"task": {"task_id": "task-1", "attempt_id": "attempt-1", "state": "succeeded", "result": {
        "payload": {"manifest": {"managed_generation_result": stored_manifest,
                                     "producer_hook_evidence_required": manifest["producer_hook_evidence_required"]}},
        "result_manifest": manifest_association,
    }}, "managed_outputs": [primary_association, manifest_association]}
    result = InvocationResult("vibecomfy.run", "executor", "command", True,
                              kernel_task_id="task-1", kernel_attempt_id="attempt-1", raw_result=raw)
    reconstructed = _reconstruct_generation_result(result)
    evidence = reconstructed.manifest["_producer_hook_evidence"]
    assert serialized == [dry_view]
    assert evidence["value"]["observed_delivery"] == {
        "video": {"width": 1024, "height": 576, "frames": 96},
        "basis": "verified_candidate",
    }
    assert evidence["authority"] == {
        "task_id": "task-1", "attempt_id": "attempt-1",
        "primary_output_sha256": primary_output["sha256"],
    }
    view = evidence["value"]["view"]
    assert view["contribution_receipt_labels"] == labels
    assert view["prompt"] == prompt
    assert built["plan"]["resolved_job_view"]["prompt"] == prompt
    assert view["resource_estimate"] == built["plan"]["resource_estimate"]
    assert view["providers"] == built["plan"]["providers"]
    dry_view = built["plan"]["resolved_job_view"]
    # The sealed view must survive settlement unchanged; only decoded
    # reference measurements and actual delivered audio spans may enrich it.
    assert {key: value for key, value in view.items() if key not in {"references", "audio"}} == {
        key: value for key, value in dry_view.items() if key not in {"references", "audio"}}
    assert {key: value for key, value in view.get("audio", {}).items()
            if key != "actual_delivered_sample_spans"} == dry_view.get("audio", {})
    assert len(view["references"]) == len(built["plan"]["resolved_job_view"]["references"])
    for settled, dry_run in zip(view["references"], built["plan"]["resolved_job_view"]["references"]):
        assert all(settled.get(key) == value for key, value in dry_run.items())
    assert all(row["purpose"] and row["mechanism"] for row in view["references"])
    assert "/tmp/" not in str(view)
    assert "SENSITIVE_SENTINEL" not in str(reconstructed.to_dict())

    # Output associations alone cannot count as a matching resolved-job view.
    from copy import deepcopy
    outputs_only = deepcopy(raw)
    del outputs_only["task"]["result"]["payload"]
    fallback = _reconstruct_generation_result(InvocationResult(
        "vibecomfy.run", "executor", "command", True, kernel_task_id="task-1",
        kernel_attempt_id="attempt-1", raw_result=outputs_only))
    assert fallback.manifest is None

    # A declared view with the stored envelope missing must refuse, not fall back.
    missing = deepcopy(raw)
    del missing["task"]["result"]["payload"]["manifest"]["managed_generation_result"]
    with pytest.raises(Exception, match="evidence is unavailable"):
        _reconstruct_generation_result(InvocationResult(
            "vibecomfy.run", "executor", "command", True, kernel_task_id="task-1",
            kernel_attempt_id="attempt-1", raw_result=missing))


def test_h3_builds_the_same_request_from_the_kinds_plain_inputs(tmp_path, steerable_motion_host):
    """A prompt with one media file is the request document h3 would be handed: no second path."""
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "h3_hooks_plain", host_root(steerable_motion_host) / "extensions/vibecomfy.workflows/hooks.py")
    hooks = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(hooks)

    class Facts:
        @staticmethod
        def measure_source_av(path):
            return {"video_frames": 60}

    request_module = import_module(steerable_motion_host, "generation.request")
    document, assets = hooks._plain_request({"prompt": "a kite", "frames": 72, "seed": 7}, {"image_ref": "/x/look.png"}, Facts)
    assert assets == {"image_ref": "/x/look.png"}
    value = request_module.normalize_request(document).value
    expected = {"version": 2, "prompt": "a kite", "duration": 3.0, "settings": {"seed": 7},
                "media": [{"id": "look", "asset": "image_ref", "role": "reference", "modality": "image"}]}
    assert request_module.normalize_request(document).canonical == request_module.normalize_request(expected).canonical

    document, assets = hooks._plain_request({"prompt": "as water"}, {"video_ref": "/x/clip.mp4"}, Facts)
    assert assets == {"video_ref": "/x/clip.mp4"}
    value = request_module.normalize_request(document).value
    expected = {"version": 2, "prompt": "as water", "duration": 2.5, "settings": {},
                "media": [{"id": "source", "asset": "video_ref", "role": "timeline", "modality": "video",
                           "at": {"frame": 0}, "range": [0.0, 2.5], "edit": [
                               {"stream": "video", "during": [0.0, 2.5], "mask": {"full_frame": True}}]}]}
    assert request_module.normalize_request(document).canonical == request_module.normalize_request(expected).canonical

    for bad in ({}, {"prompt": "x"}, {"prompt": "x", "image_ref": "a.png", "video_ref": "b.mp4"}, {"image_ref": "a.png"}):
        with pytest.raises(ValueError, match="request.*or a prompt with exactly one of"):
            hooks._plain_request(bad, {}, Facts)


@pytest.mark.parametrize("change", ["request", "asset"])
def test_h3_rebuild_refuses_different_input_without_overwriting_custody(tmp_path, change):
    entry = entries.find_entry("h3")
    source = _video(tmp_path / "source.mp4", frames=57)
    request = _native_request()
    asset_map = {request["media"][0]["asset"]["id"]: str(source), "source": str(source)}
    inputs = {"request": str(_write_request(tmp_path, request)), "asset_map": asset_map}
    job = tmp_path / "job"
    entries.build_entry(entry, inputs, job)
    state_path = job / "h3" / "build-state.json"
    before = state_path.read_bytes()
    if change == "asset":
        source.write_bytes(source.read_bytes() + b"changed")
    else:
        request["prompt"] = "A different request"
        changed_request = tmp_path / "changed.json"
        changed_request.write_text(json.dumps(request))
        inputs["request"] = str(changed_request)
    with pytest.raises(ValueError, match="output directory already exists"):
        entries.build_entry(entry, inputs, job)
    assert state_path.read_bytes() == before

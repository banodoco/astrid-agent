"""Independent admission expectations across honest H3 build and reload paths."""
from __future__ import annotations

import copy
import hashlib
import json
import subprocess
from pathlib import Path

import pytest

from astrid.packs.h3_av.shared import compile as compiler
from astrid.packs.h3_av.shared import stages
from astrid.packs.h3_av.shared.prepare import prepare_request
from astrid.packs.h3_av.shared.request import normalize_request
from tests.packs.h3_av import test_rs1_custody

admitted_build = test_rs1_custody.admitted_build


def _context(state, *, task="task-a", attempt="attempt-a"):
    from astrid.core.execution.build_commitment import retain_context

    proposal = stages.build_commitment_proposal(state)
    retained = retain_context({"build_commitment": proposal}, task_id=task, attempt_id=attempt)
    return retained.for_role("vibecomfy_run:0")


def _rewrite_manifest(root, state, mutate):
    path = Path(state["preparation"]["compiled"]["manifest_path"])
    manifest = json.loads(path.read_text())
    mutate(manifest)
    payload = {key: value for key, value in manifest.items()
               if key not in {"workflow", "managed_assets", "compilation_digest", "manifest_path"}}
    payload["workflow"] = {name: {"sha256": row["sha256"]} for name, row in manifest["workflow"].items()}
    if "managed_assets" in manifest:
        managed = manifest["managed_assets"]
        payload["managed_assets"] = {"sha256": managed["sha256"], "manifest": managed["manifest"]}
    manifest["compilation_digest"] = hashlib.sha256(compiler._canonical_bytes(payload)).hexdigest()
    path.write_text(json.dumps(manifest))
    state["plan"]["compilation_digest"] = manifest["compilation_digest"]
    state["preparation"]["compiled"]["compilation_digest"] = manifest["compilation_digest"]
    state["plan"]["workflow_inputs_sha256"] = stages.stable_digest(manifest["workflow_inputs"])
    if "resolved_job_view" in state["plan"]:
        # A coordinated replacement also rebuilds U9's local view. Refusal
        # must still depend on the independently retained admission below.
        state["plan"]["resolved_job_view"] = stages._sealed_plan(
            manifest, preparation=state["preparation"])["resolved_job_view"]
    (root / stages.STATE_NAME).write_text(json.dumps(state))


def test_reopened_build_uses_retained_admission_and_current_attempt(admitted_build):
    root, state = admitted_build
    first = _context(state)
    second = _context(state, attempt="attempt-b")
    assert first["expected_digest"] == second["expected_digest"]
    assert first["attempt_id"] != second["attempt_id"]
    for expected in (first, second):
        loaded = stages.load_build_state(root, execution_context=expected)
        returned = loaded["verified_build_commitment"]
        assert returned["computed_digest"] == expected["expected_digest"]
        assert returned["task_id"] == expected["task_id"]
        assert returned["attempt_id"] == expected["attempt_id"]
        assert returned["output_role"] == "vibecomfy_run:0"
    assert "verified_build_commitment" not in json.loads((root / stages.STATE_NAME).read_text())


@pytest.mark.parametrize("change", ["replace", "remove"])
def test_resolved_view_compilation_identity_is_checked_before_canonical_projection(admitted_build, change):
    root, state = admitted_build
    expected = _context(state)
    view = state["plan"]["resolved_job_view"]
    if change == "replace":
        view["compilation_digest"] = "0" * 64
    else:
        del view["compilation_digest"]
    (root / stages.STATE_NAME).write_text(json.dumps(state))
    with pytest.raises(ValueError, match="resolved.job view compilation identity"):
        stages.load_build_state(root, execution_context=expected)


@pytest.mark.parametrize("changed", ["workflow_inputs", "resource_estimate", "reference_view", "socket_assembly"])
def test_coordinated_mutable_reseal_cannot_replace_retained_admission(admitted_build, changed):
    root, state = admitted_build
    expected = _context(state)
    original_job = state["preparation"]["job_digest"]
    if changed == "resource_estimate":
        state["preparation"]["resource_estimate"]["target_raw_rgb_bytes"] = 1
        state["plan"]["resource_estimate"] = copy.deepcopy(state["preparation"]["resource_estimate"])
    elif changed == "reference_view":
        state["plan"]["reference_view"] = {"references": [], "target_frame_cap": 1}

    def mutate(manifest):
        if changed == "workflow_inputs":
            manifest["workflow_inputs"]["seed"] += 1
        elif changed == "resource_estimate":
            manifest["resource_estimate"] = state["preparation"]["resource_estimate"]
        elif changed == "socket_assembly":
            manifest["socket_assembly"] = {
                "providers": [{"id": "fixture", "lowering": "fixture.lowering",
                               "node": {"id": "FixtureNode", "revision": "a" * 40},
                               "ports": {"mask": "permission_mask_0"}, "parameters": {"strength": 0.5}}],
                "arrangement": "fixture", "frame_map": [0, 2, 4],
            }

    _rewrite_manifest(root, state, mutate)
    # Every scratch-side consistency check succeeds on the rehashed proposal.
    # This establishes that refusal below depends on the independent anchor.
    rebuilt = stages.load_build_state(root)
    replacement = stages.build_commitment_proposal(rebuilt)
    assert replacement["digest"] != expected["expected_digest"]
    assert state["preparation"]["job_digest"] == original_job
    state["execution_context"] = {**expected, "expected_digest": replacement["digest"]}
    state["verified_build_commitment"] = {"computed_digest": replacement["digest"]}
    (root / stages.STATE_NAME).write_text(json.dumps(state))
    with pytest.raises(ValueError, match="admitted build commitment"):
        stages.load_build_state(root, execution_context=expected)


def test_rehashed_permission_archive_still_requires_the_original_admission(admitted_build):
    import zipfile

    from PIL import Image

    root, state = admitted_build
    expected = _context(state)
    original_job = state["preparation"]["job_digest"]
    permission = next(row for row in state["preparation"]["assets"]
                      if row.get("binding", "").startswith("permission_mask_"))
    assert Image.open(permission["path"]).convert("L").getpixel((48, 32)) == 0
    Image.new("L", (64, 64), 255).save(permission["path"])
    data = Path(permission["path"]).read_bytes()
    permission.update(sha256=hashlib.sha256(data).hexdigest(), size=len(data))

    def reseal(manifest):
        managed = manifest["managed_assets"]
        with zipfile.ZipFile(managed["path"]) as archive:
            members = {name: archive.read(name) for name in archive.namelist()}
        member = next(row["member"] for row in managed["manifest"]["assets"]
                      if row["binding"] == permission["binding"])
        # Sampling and composition may bind the same archived raster twice.
        for record in managed["manifest"]["assets"]:
            if record["member"] == member:
                record.update(sha256=permission["sha256"], size=permission["size"])
                if record.get("lineage", {}).get("kind") == "source_bytes":
                    record["lineage"]["sha256"] = "sha256:" + permission["sha256"]
        members[member] = data
        members["manifest.json"] = compiler._canonical_bytes(managed["manifest"])
        with zipfile.ZipFile(managed["path"], "w") as archive:
            for name, payload in members.items():
                archive.writestr(name, payload)
        managed["sha256"] = hashlib.sha256(Path(managed["path"]).read_bytes()).hexdigest()

    _rewrite_manifest(root, state, reseal)
    # The raster, archive, byte metadata and compilation have been coordinated,
    # so consistency alone cannot authenticate the original half-frame grant.
    rebuilt = stages.load_build_state(root)
    assert state["preparation"]["job_digest"] == original_job
    assert stages.build_commitment_proposal(rebuilt)["digest"] != expected["expected_digest"]
    with pytest.raises(ValueError, match="admitted build commitment"):
        stages.load_build_state(root, execution_context=expected)


@pytest.mark.parametrize("field", ["compiled", "plan"])
def test_admitted_reload_cannot_downgrade_to_an_uncompiled_proposal(admitted_build, field):
    root, state = admitted_build
    expected = _context(state)
    if field == "compiled":
        del state["preparation"]["compiled"]
    else:
        state["plan"] = {}
    (root / stages.STATE_NAME).write_text(json.dumps(state))
    with pytest.raises(ValueError):
        stages.load_build_state(root, execution_context=expected)


@pytest.mark.parametrize("field", ["continuation", "lead_in"])
def test_outer_take_controls_cannot_replace_admitted_intent(admitted_build, field):
    root, state = admitted_build
    expected = _context(state)
    # A typed continuation: the placed second leaves a generated suffix.
    state["request"]["duration"] = 2
    state["request"]["output"]["size"] = [1024, 576]
    state["request"]["media"][0]["edit"] = []
    if field == "lead_in":
        state["request"]["output"]["lead_in"] = "keep"
    changed = normalize_request(state["request"])
    state["request_digest"] = changed.digest
    (root / stages.STATE_NAME).write_text(json.dumps(state))
    with pytest.raises(ValueError, match="original intent"):
        stages.load_build_state(root, execution_context=expected)


def test_frozen_worker_rebuild_matches_admitted_commitment(admitted_build, tmp_path, monkeypatch):
    from astrid.packs.h3_av.shared import contributions

    root, state = admitted_build
    expected = _context(state)
    preparation = state["preparation"]
    source = Path(state["source"])
    digest = preparation["source_conform"]["output"]["sha256"]
    envelope = {
        "version": 2, "request_digest": state["request_digest"], "asset": "source",
        "conform": preparation["source_conform"],
        "contribution_snapshot": preparation["job"]["contribution_snapshot"],
        "managed_source": {"digest": "sha256:" + digest, "sha256": digest,
                           "bytes": source.stat().st_size, "filename": source.name},
    }

    def no_readmission(*_args, **_kwargs):
        pytest.fail("worker re-admitted providers instead of using the frozen snapshot")

    monkeypatch.setattr(contributions, "snapshot_for_job", no_readmission)
    request = normalize_request(state["request"])
    worker = prepare_request(request, asset_map={"source": str(source)}, frozen_source=envelope,
                             out_dir=tmp_path / "worker-prepare")
    compilation = compiler.compile_preparation(worker, out_dir=tmp_path / "worker-compile")
    worker_root = tmp_path / "worker-state"
    stages.save_build_state(worker_root, request=request, document=state["request"],
                            preparation=worker, source=str(source),
                            plan=stages._sealed_plan(compilation, preparation=worker))
    loaded = stages.load_build_state(worker_root, execution_context=expected)
    assert loaded["verified_build_commitment"]["computed_digest"] == expected["expected_digest"]
    assert loaded["preparation"]["job_digest"] == preparation["job_digest"]


def test_real_hooks_preserve_commitment_across_controller_and_worker_roots(admitted_build, tmp_path):
    from astrid.core.execution.build_commitment import retain_context
    from astrid.core.generation import entries
    from astrid.core.generation.engine_facts import comfyui_facts

    root, state = admitted_build
    request_file = tmp_path / "public-request.json"
    request_file.write_text(json.dumps(state["request"]))
    hooks = entries.entry_hooks(entries.find_entry("h3"))
    published = []

    def publish_source(path, expected):
        data = path.read_bytes()
        assert hashlib.sha256(data).hexdigest() == expected
        published.append(expected)
        return path, {"digest": "sha256:" + expected, "sha256": expected,
                      "bytes": len(data), "filename": path.name}

    controller = hooks["build"](
        {"request": str(request_file), "asset_map": {"source": str(root.parent / "source.mkv")}},
        {}, tmp_path / "controller", engine=comfyui_facts(), publish_source=publish_source)
    transport = controller["transport"]
    assert len(published) == 1 and transport.remote is not None
    retained = retain_context({"build_commitment": transport.build_commitment},
                              task_id="admitted-task", attempt_id="current-attempt")
    worker = hooks["build"](
        transport.remote.inputs, {}, tmp_path / "worker", engine=comfyui_facts(),
        execution_context=retained.for_role("vibecomfy_run:0"))
    assert worker["transport"].build_commitment == transport.build_commitment
    assert worker["plan"]["job_digest"] == controller["plan"]["job_digest"]


def test_reopened_remote_handoff_rejects_rehashed_outer_intent(tmp_path, monkeypatch):
    from astrid.packs.h3_av.shared.handoff import _h3_remote_handoff
    from tests.packs.h3_av.test_remote_prepared_source_handoff import _controller_plan

    plan, _, _, _, _ = _controller_plan(tmp_path, monkeypatch)
    saved = Path(plan["job_dir"]) / "h3" / stages.STATE_NAME
    state = json.loads(saved.read_text())
    state["request"]["prompt"] = "Unrelated remote prompt"
    state["request_digest"] = normalize_request(state["request"]).digest
    saved.write_text(json.dumps(state))
    handoff_dir = tmp_path / "handoff"
    handoff_dir.mkdir()

    with pytest.raises(ValueError, match="outer request differs from admitted original intent"):
        _h3_remote_handoff(plan, handoff_dir)
    assert not list(handoff_dir.iterdir())


def test_direct_h3_after_outputs_refuses_missing_host_context(admitted_build, tmp_path, monkeypatch):
    import importlib

    from astrid.core.generation import entries
    from astrid.core.generation.engine_facts import comfyui_facts

    root, state = admitted_build
    request_file = tmp_path / "request.json"
    request_file.write_text(json.dumps(state["request"]))
    hooks = entries.entry_hooks(entries.find_entry("h3"))
    job = tmp_path / "job"
    engine = comfyui_facts()
    hooks["build"]({"request": str(request_file), "asset_map": {"source": str(root.parent / "source.mkv")}},
                   {}, job, engine=engine)
    pack = hooks["after_outputs"].__globals__["_PACK"]
    monkeypatch.setattr(importlib.import_module(f"{pack}.shared.compose"), "compose_candidate",
                        lambda **_: pytest.fail("composition started without host custody"))
    with pytest.raises(ValueError, match="requires a complete trusted build execution context"):
        hooks["after_outputs"](job, {}, {}, [state["source"]], engine=engine)
    assert not (job / "h3" / "compose").exists()
    assert not (job / "h3" / "verify.json").exists()
    assert not (job / "h3" / "take.json").exists()


@pytest.mark.parametrize("mask_kind", ["rectangle", "file"])
def test_admitted_hook_composition_preserves_protected_pixels_and_returns_computed_identity(
        admitted_build, tmp_path, mask_kind):
    from PIL import Image

    from astrid.core.execution.build_commitment import retain_context, verify_output_commitments
    from astrid.core.generation import entries
    from astrid.core.generation.engine_facts import comfyui_facts

    root, state = admitted_build
    document = copy.deepcopy(state["request"])
    inputs = {"source": str(root.parent / "source.mkv")}
    if mask_kind == "file":
        mask = Image.new("L", (64, 64), 0)
        mask.paste(255, (0, 0, 32, 64))
        mask.save(tmp_path / "mask.png")
        document["media"][0]["edit"][0]["mask"] = {"asset": "mask"}
        inputs["mask"] = str(tmp_path / "mask.png")
    request_file = tmp_path / "request.json"
    request_file.write_text(json.dumps(document))
    hooks = entries.entry_hooks(entries.find_entry("h3"))
    job = tmp_path / "job"
    built = hooks["build"]({"request": str(request_file), "asset_map": inputs}, {}, job,
                           engine=comfyui_facts())
    retained = retain_context({"build_commitment": built["transport"].build_commitment},
                              task_id="admitted-task", attempt_id="admitted-attempt")
    candidate = tmp_path / "generated.mkv"
    subprocess.run([
        "ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "color=c=red:s=64x64:r=24:d=1",
        "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo", "-frames:v", "24", "-t", "1",
        "-c:v", "ffv1", "-pix_fmt", "gbrp", "-c:a", "pcm_s16le", str(candidate),
    ], check=True, capture_output=True, timeout=60)
    result = hooks["after_outputs"](job, {}, {}, [str(candidate)], engine=comfyui_facts(),
                                    execution_context=retained.for_role("vibecomfy_run:0"))
    assert isinstance(result, list)
    returned = result.build_commitments["vibecomfy_run:0"]
    verify_output_commitments(retained, [{"output_role": "vibecomfy_run:0", "build_commitment": returned}])
    assert "expected_digest" not in returned
    saved = json.loads((job / "h3" / stages.STATE_NAME).read_text())

    def picture(path):
        data = subprocess.run(["ffmpeg", "-v", "error", "-i", str(path), "-frames:v", "1",
                               "-pix_fmt", "rgb24", "-f", "rawvideo", "-"],
                              check=True, capture_output=True, timeout=60).stdout
        return Image.frombytes("RGB", (64, 64), data)

    original, composed = picture(saved["source"]), picture(result[0])
    assert original.crop((32, 0, 64, 64)).tobytes() == composed.crop((32, 0, 64, 64)).tobytes()
    assert original.crop((0, 0, 32, 64)).tobytes() != composed.crop((0, 0, 32, 64)).tobytes()


@pytest.mark.parametrize("changed", ["outer_request", "permission", "reference"])
def test_changed_hook_build_is_refused_before_composition(admitted_build, tmp_path, monkeypatch, changed):
    import importlib

    from astrid.core.execution.build_commitment import retain_context
    from astrid.core.generation import entries
    from astrid.core.generation.engine_facts import comfyui_facts

    root, state = admitted_build
    request_file = tmp_path / "request.json"
    request_file.write_text(json.dumps(state["request"]))
    hooks = entries.entry_hooks(entries.find_entry("h3"))
    job = tmp_path / "job"
    built = hooks["build"]({"request": str(request_file), "asset_map": {"source": str(root.parent / "source.mkv")}},
                           {}, job, engine=comfyui_facts())
    retained = retain_context({"build_commitment": built["transport"].build_commitment},
                              task_id="admitted-task", attempt_id="admitted-attempt")
    path = job / "h3" / stages.STATE_NAME
    state = json.loads(path.read_text())
    if changed == "outer_request":
        state["request"]["prompt"] = "Different admitted intent"
        state["request_digest"] = normalize_request(state["request"]).digest
    elif changed == "permission":
        row = next(row for row in state["preparation"]["assets"] if row.get("binding") == "permission_mask_0")
        row["derivation"]["occurrence_id"] = "unrelated-occurrence"
    else:
        row = state["reference_assets"]["source_video"]
        (job / "h3" / "managed" / row["member"]).write_bytes(b"substituted extracted reference")
    path.write_text(json.dumps(state))
    compose = importlib.import_module("_h3_av_pack.shared.compose")
    monkeypatch.setattr(compose, "compose_candidate", lambda **_kwargs: pytest.fail("composed a changed admission"))
    with pytest.raises(ValueError):
        hooks["after_outputs"](job, {}, {}, [str(tmp_path / "not-consumed.mkv")], engine=comfyui_facts(),
                                execution_context=retained.for_role("vibecomfy_run:0"))


@pytest.mark.parametrize(("change", "refusal"), [
    ("extra_output", "one output role"),
    ("missing_state", "build state is missing"),
    ("resealed_state", "admitted build commitment"),
], ids=["extra_output", "missing_state", "resealed_state"])
def test_h3_hook_checks_admitted_build_through_output_return(admitted_build, tmp_path, monkeypatch, change, refusal):
    import importlib

    from astrid.core.execution.build_commitment import retain_context
    from astrid.core.generation import entries
    from astrid.core.generation.engine_facts import comfyui_facts

    root, state = admitted_build
    request_file = tmp_path / "request.json"
    request_file.write_text(json.dumps(state["request"]))
    hooks = entries.entry_hooks(entries.find_entry("h3"))
    job = tmp_path / "job"
    engine = comfyui_facts()
    built = hooks["build"]({"request": str(request_file), "asset_map": {"source": str(root.parent / "source.mkv")}},
                           {}, job, engine=engine)
    retained = retain_context({"build_commitment": built["transport"].build_commitment},
                              task_id="admitted-task", attempt_id="current-attempt")
    work = job / "h3"
    saved = work / stages.STATE_NAME
    outputs = [state["source"]]
    if change == "extra_output":
        outputs.append(state["source"])

    def compose(**kwargs):
        if change == "extra_output":
            pytest.fail("composition started with an unadmitted output role")
        if change == "missing_state":
            saved.unlink()
        else:
            replacement = json.loads(saved.read_text())
            record = replacement["preparation"]["compiled"]
            alternate = work / "substituted-compilation.json"
            alternate.write_bytes(Path(record["manifest_path"]).read_bytes())
            record["manifest_path"] = str(alternate)
            _rewrite_manifest(work, replacement, lambda manifest: manifest["workflow_inputs"].update(
                seed=manifest["workflow_inputs"]["seed"] + 1))
            changed = stages.load_build_state(work)
            assert stages.build_commitment_proposal(changed) != built["transport"].build_commitment
        return {"candidate": {"path": kwargs["generated"]}}

    pack = hooks["after_outputs"].__globals__["_PACK"]
    monkeypatch.setattr(importlib.import_module(f"{pack}.shared.compose"), "compose_candidate", compose)
    monkeypatch.setattr(importlib.import_module(f"{pack}.shared.verify"), "verify_candidate", lambda **_: {})
    monkeypatch.setattr(importlib.import_module(f"{pack}.shared.stages"),
                        "_settled_reference_view", lambda *_args, **_kwargs: {})
    with pytest.raises(ValueError, match=refusal):
        hooks["after_outputs"](job, {}, {}, outputs, engine=engine,
                                execution_context=retained.for_role("vibecomfy_run:0"))
    assert not (work / "verify.json").exists()
    assert not (work / "take.json").exists()


def test_genuine_ordered_child_reloads_under_its_own_admitted_intent(admitted_build, tmp_path):
    """Child compatibility; retained ordered execution is a separate open claim."""
    from astrid.packs.h3_av.shared.spec import sampling_request, sampling_request_document

    root, _state = admitted_build
    parent = normalize_request({
        "version": 1, "operation": "edit", "source": {"asset": "source", "range": [0, 1]},
        "output": {"duration": 1}, "content": {"prompt": "Two ordered edits"},
        "changes": {"video": [
            {"during": [0, 0.5], "area": {"full_frame": True}, "action": "generate"},
            {"during": [0.5, 1], "area": {"full_frame": True}, "action": "generate"},
        ], "audio": []}, "references": [], "overrides": {},
    })
    children = []
    for index in range(2):
        document = sampling_request_document(parent, index)
        child = sampling_request(parent, index)
        assert child.digest == normalize_request(document).digest and child.digest != parent.digest
        preparation = prepare_request(child, asset_map={"source": str(root.parent / "source.mkv")},
                                      out_dir=tmp_path / f"child-{index}" / "prepare")
        compilation = compiler.compile_preparation(preparation, out_dir=tmp_path / f"child-{index}" / "compile")
        source = next(row["path"] for row in preparation["assets"] if row["asset"] == "source")
        child_root = tmp_path / f"child-{index}" / "build"
        stages.save_build_state(child_root, request=child, document=document, preparation=preparation,
                                source=source, plan=stages._sealed_plan(compilation, preparation=preparation))
        state = json.loads((child_root / stages.STATE_NAME).read_text())
        context = _context(state, task=f"child-{index}")
        loaded = stages.load_build_state(child_root, execution_context=context)
        assert loaded["request_object"].digest == child.digest
        assert loaded["preparation"]["intent_digest"] == child.digest
        children.append((child_root, context))

    (first_root, first_context), (second_root, second_context) = children
    assert first_context["expected_digest"] != second_context["expected_digest"]
    for child_root, sibling_context in ((first_root, second_context), (second_root, first_context)):
        with pytest.raises(ValueError, match="admitted build commitment"):
            stages.load_build_state(child_root, execution_context=sibling_context)

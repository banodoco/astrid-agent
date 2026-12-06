"""RS1b custody regressions, from honestly admitted CPU media.

These tests deliberately require refusal from the existing reload boundary.
They do not supply a scratch-side replacement for host admission authority.
"""
import hashlib
import json
import subprocess
from pathlib import Path

import pytest
from PIL import Image

from astrid.packs.h3_av.shared import stages
from astrid.packs.h3_av.shared.compile import compile_preparation
from astrid.packs.h3_av.shared.prepare import prepare_request
from astrid.packs.h3_av.shared.request import normalize_request


@pytest.fixture
def admitted_build(tmp_path):
    source = tmp_path / "source.mkv"
    subprocess.run([
        "ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
        "color=c=blue:s=64x64:r=24:d=1", "-f", "lavfi", "-i",
        "anullsrc=r=48000:cl=stereo", "-frames:v", "24", "-t", "1",
        "-c:v", "ffv1", "-pix_fmt", "gbrp", "-c:a", "pcm_s16le", str(source),
    ], check=True, capture_output=True, timeout=60)
    document = {
        "version": 2, "prompt": "Change left half", "duration": 1,
        "output": {"size": [64, 64]}, "settings": {"turbo": {"enabled": False}},
        "media": [{"id": "source", "asset": "source", "role": "timeline",
                   "modality": "video", "at": {"frame": 0}, "range": [0, 1],
                   "edit": [{"stream": "video", "during": [0, 1],
                             "mask": {"rectangle": [0, 0, 32, 64], "canvas": [64, 64]}}]}],
    }
    request = normalize_request(document)
    preparation = prepare_request(request, asset_map={"source": str(source)}, out_dir=tmp_path / "prepare")
    compilation = compile_preparation(preparation, out_dir=tmp_path / "compile")
    prepared_source = next(row["path"] for row in preparation["assets"]
                           if row.get("sha256") == preparation["occurrence_bindings"][0]["prepared_sha256"])
    root = tmp_path / "build"
    stages.save_build_state(root, request=request, document=document, preparation=preparation,
                            source=prepared_source, plan=stages._sealed_plan(compilation, preparation=preparation))
    # Establish genuine reachability before any mutation; do not forge a job.
    loaded = stages.load_build_state(root)
    assert loaded["request_object"].digest == request.digest
    assert loaded["preparation"]["job_digest"] == preparation["job_digest"]
    return root, json.loads((root / stages.STATE_NAME).read_text())


def _write(root, state):
    (root / stages.STATE_NAME).write_text(json.dumps(state))


def test_rs19_untouched_reopened_build_preserves_intent(admitted_build):
    root, state = admitted_build
    loaded = stages.load_build_state(root)
    assert loaded["preparation"]["job_digest"] == state["preparation"]["job_digest"]
    assert loaded["plan"]["compilation_digest"] == state["plan"]["compilation_digest"]
    assert loaded["request_object"].value["prompt"] == "Change left half"


@pytest.mark.parametrize("replacement", [None, "0" * 64])
def test_rs19_reload_refuses_missing_or_changed_compilation(admitted_build, replacement):
    root, state = admitted_build
    if replacement is None:
        del state["plan"]["compilation_digest"]
    else:
        state["plan"]["compilation_digest"] = replacement
    _write(root, state)
    with pytest.raises(ValueError):
        stages.load_build_state(root)


def test_rs110_reload_refuses_independently_valid_outer_request(admitted_build):
    root, state = admitted_build
    original_job = state["preparation"]["job_digest"]
    state["request"]["prompt"] = "An unrelated request"
    state["request_digest"] = normalize_request(state["request"]).digest
    assert state["preparation"]["job_digest"] == original_job
    _write(root, state)
    with pytest.raises(ValueError):
        stages.load_build_state(root)


def test_rs18_reload_refuses_derived_permission_replacement_with_matching_metadata(admitted_build):
    root, state = admitted_build
    original_job = state["preparation"]["job_digest"]
    record = next(row for row in state["preparation"]["assets"]
                  if row.get("binding", "").startswith("permission_mask_"))
    original = Image.open(record["path"]).convert("L")
    assert original.getpixel((48, 32)) == 0
    Image.new("L", (64, 64), 255).save(record["path"])
    data = Path(record["path"]).read_bytes()
    record.update(sha256=hashlib.sha256(data).hexdigest(), size=len(data))
    assert state["preparation"]["job_digest"] == original_job
    _write(root, state)
    with pytest.raises(ValueError):
        stages.load_build_state(root)


def test_rs19_reload_refuses_coordinated_mutable_manifest_state_and_masks(admitted_build):
    """Rehashing every mutable view cannot replace independent host authority."""
    from astrid.packs.h3_av.shared import compile as compiler

    root, state = admitted_build
    preparation = state["preparation"]
    original_job = preparation["job_digest"]
    record = next(row for row in preparation["assets"]
                  if row.get("binding", "").startswith("permission_mask_"))
    Image.new("L", (64, 64), 255).save(record["path"])
    data = Path(record["path"]).read_bytes()
    record.update(sha256=hashlib.sha256(data).hexdigest(), size=len(data))
    schedule = preparation["mask_schedule"]
    schedule["video"]["changes"][0]["area"] = {"full_frame": True}
    schedule["digest"] = hashlib.sha256(json.dumps(
        {key: value for key, value in schedule.items() if key != "digest"},
        sort_keys=True, separators=(",", ":"),
    ).encode()).hexdigest()
    # The transparent estimate is also mutable independently of the sealed job.
    assert preparation["resource_estimate"]["target_raw_rgb_bytes"] > 1
    preparation["resource_estimate"]["target_raw_rgb_bytes"] = 1
    state["plan"]["resource_estimate"] = preparation["resource_estimate"]
    manifest_path = root.parent / "compile" / "compilation.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["workflow_inputs"]["seed"] += 1
    manifest["resource_estimate"] = preparation["resource_estimate"]
    payload = {key: value for key, value in manifest.items()
               if key not in {"workflow", "managed_assets", "compilation_digest", "manifest_path"}}
    payload["workflow"] = {name: {"sha256": row["sha256"]} for name, row in manifest["workflow"].items()}
    if "managed_assets" in manifest:
        managed = manifest["managed_assets"]
        payload["managed_assets"] = {"sha256": managed["sha256"], "manifest": managed["manifest"]}
    manifest["compilation_digest"] = hashlib.sha256(compiler._canonical_bytes(payload)).hexdigest()
    manifest_path.write_text(json.dumps(manifest))
    state["plan"]["compilation_digest"] = manifest["compilation_digest"]
    state["plan"]["workflow_inputs_sha256"] = stages.stable_digest(manifest["workflow_inputs"])
    assert preparation["job_digest"] == original_job
    _write(root, state)
    with pytest.raises(ValueError):
        stages.load_build_state(root)


def test_rs19_frozen_remote_snapshot_restores_without_provider_readmission(admitted_build, tmp_path, monkeypatch):
    """CPU envelope round trip only; no claim of remote host settlement proof."""
    from astrid.packs.h3_av.shared import contributions

    root, state = admitted_build
    preparation = state["preparation"]
    source = Path(state["source"])
    conform = preparation["source_conform"]
    digest = conform["output"]["sha256"]
    envelope = {
        "version": 2, "request_digest": state["request_digest"], "asset": "source",
        "conform": conform, "contribution_snapshot": preparation["job"]["contribution_snapshot"],
        "managed_source": {"digest": "sha256:" + digest, "sha256": digest,
                           "bytes": source.stat().st_size, "filename": source.name},
    }
    def readmission(*_args, **_kwargs):
        pytest.fail("remote worker re-admitted providers")
    monkeypatch.setattr(contributions, "snapshot_for_job", readmission)
    request = normalize_request(state["request"])
    restored = prepare_request(request, asset_map={"source": str(source)},
                               frozen_source=envelope, out_dir=tmp_path / "worker-prepare")
    assert restored["job"]["contribution_snapshot"] == envelope["contribution_snapshot"]
    compilation = compile_preparation(restored, out_dir=tmp_path / "worker-compile")
    worker_root = tmp_path / "worker-state"
    stages.save_build_state(worker_root, request=request, document=state["request"],
                            preparation=restored, source=str(source),
                            plan=stages._sealed_plan(compilation, preparation=restored))
    loaded = stages.load_build_state(worker_root)
    assert loaded["preparation"]["job"]["contribution_snapshot"] == envelope["contribution_snapshot"]
    assert loaded["request_object"].digest == state["request_digest"]


@pytest.mark.parametrize("change", ["missing", "locator", "selector", "occurrence", "index"])
def test_rs18_reload_refuses_derived_permission_locator_or_association_substitution(admitted_build, change):
    root, state = admitted_build
    original_job = state["preparation"]["job_digest"]
    record = next(row for row in state["preparation"]["assets"]
                  if row.get("binding", "").startswith("permission_mask_"))
    if change == "missing":
        Path(record["path"]).unlink()
    elif change == "locator":
        substitute = root / "substituted.png"
        Image.new("L", (64, 64), 255).save(substitute)
        data = substitute.read_bytes()
        record.update(path=str(substitute), sha256=hashlib.sha256(data).hexdigest(), size=len(data))
    else:
        key = {"selector": "selector", "occurrence": "occurrence_id", "index": "index"}[change]
        record["derivation"][key] = {"full_frame": True} if change == "selector" else "another-grant"
    assert state["preparation"]["job_digest"] == original_job
    _write(root, state)
    with pytest.raises(ValueError):
        stages.load_build_state(root)


def _reseal_schedule(schedule):
    schedule.pop("digest", None)
    schedule["digest"] = stages.stable_digest(schedule).removeprefix("sha256:")


@pytest.mark.parametrize(("change", "refusal"), [
    ("dropped", "prepared permission set differs from its compilation"),
    ("shadowed", "prepared permission asset identities are duplicated"),
    ("orphan", "scheduled video permission differs from its sealed grant"),
], ids=["dropped", "shadowed", "orphan"])
def test_rs18_reload_refuses_detached_permission_handoff(admitted_build, change, refusal):
    root, state = admitted_build
    prepared = state["preparation"]
    original_job = prepared["job_digest"]
    assets = prepared["assets"]
    changes = prepared["mask_schedule"]["video"]["changes"]
    record = next(row for row in assets if row.get("binding", "").startswith("permission_mask_"))
    if change == "dropped":
        assets.remove(record)
        changes[0].pop("prepared_mask_asset")
    elif change == "shadowed":
        replacement = root / "shadow-mask.png"
        Image.new("L", (64, 64), 255).save(replacement)
        payload = replacement.read_bytes()
        assets.append({"asset": record["asset"], "status": "resolved", "path": str(replacement),
                       "sha256": hashlib.sha256(payload).hexdigest(), "size": len(payload)})
    else:
        orphan = {**changes[0], "index": 99, "area": {"full_frame": True}}
        orphan.pop("prepared_mask_asset")
        changes.append(orphan)
    _reseal_schedule(prepared["mask_schedule"])
    assert prepared["job_digest"] == original_job
    _write(root, state)

    with pytest.raises(ValueError, match=refusal):
        stages.load_build_state(root)


def _admit_mask_build(tmp_path, document, assets):
    from astrid.core.execution.build_commitment import retain_context

    request = normalize_request(document)
    prepared = prepare_request(request, asset_map=assets, out_dir=tmp_path / "pair-prepare")
    compilation = compile_preparation(prepared, out_dir=tmp_path / "pair-compile")
    source = next(row["path"] for row in prepared["assets"] if row["asset"] == "source")
    pair_root = tmp_path / "pair"
    stages.save_build_state(pair_root, request=request, document=document, preparation=prepared,
                            source=source, plan=stages._sealed_plan(compilation, preparation=prepared))
    saved = json.loads((pair_root / stages.STATE_NAME).read_text())
    admitted = retain_context({"build_commitment": stages.build_commitment_proposal(saved)},
                              task_id="mask-pair", attempt_id="original-attempt")
    context = admitted.for_role("vibecomfy_run:0")
    assert stages.load_build_state(pair_root, execution_context=context)["request_object"].digest == request.digest
    return pair_root, saved, context


def test_rs18_reload_refuses_reciprocal_permission_swap(admitted_build, tmp_path):
    root, state = admitted_build
    document = state["request"]
    document["media"][0]["edit"] = [
        {"stream": "video", "during": [0, 0.5], "mask": {"rectangle": [0, 0, 32, 64], "canvas": [64, 64]}},
        {"stream": "video", "during": [0.5, 1], "mask": {"rectangle": [32, 0, 32, 64], "canvas": [64, 64]}},
    ]
    pair_root, saved, context = _admit_mask_build(tmp_path, document, {"source": str(root.parent / "source.mkv")})

    prepared = saved["preparation"]
    first, second = prepared["mask_schedule"]["video"]["changes"]
    assets = {row["asset"]: row for row in prepared["assets"]}
    left, right = assets[first["prepared_mask_asset"]], assets[second["prepared_mask_asset"]]
    assert left["sha256"] != right["sha256"]
    first["prepared_mask_asset"], second["prepared_mask_asset"] = right["asset"], left["asset"]
    left["derivation"], right["derivation"] = right["derivation"], left["derivation"]
    _reseal_schedule(prepared["mask_schedule"])
    _write(pair_root, saved)

    for expected in (None, context):
        with pytest.raises(ValueError, match="permission differs from its sealed grant selector or occurrence"):
            stages.load_build_state(pair_root, execution_context=expected)


def test_rs18_moving_permission_keeps_its_slot_before_static_permission(admitted_build, tmp_path):
    root, state = admitted_build
    moving = tmp_path / "moving-mask.mkv"
    frames = []
    for frame_index in range(24):
        frame = bytearray(64 * 64)
        if 2 <= frame_index < 10:
            for row in range(64):
                start = row * 64 + frame_index
                frame[start:start + 24] = b"\xff" * 24
        frames.append(frame)
    subprocess.run([
        "ffmpeg", "-v", "error", "-y", "-f", "rawvideo", "-pix_fmt", "gray", "-s", "64x64", "-r", "24",
        "-i", "-", "-c:v", "ffv1", "-pix_fmt", "gray", str(moving),
    ], input=b"".join(frames), check=True, capture_output=True, timeout=60)
    document = state["request"]
    document["media"][0]["edit"] = [
        {"stream": "video", "during": [0, 0.5], "mask": {"asset": "moving"}},
        {"stream": "video", "during": [0.5, 1], "mask": {"rectangle": [32, 0, 32, 64], "canvas": [64, 64]}},
    ]
    pair_root, saved, context = _admit_mask_build(tmp_path, document,
        {"source": str(root.parent / "source.mkv"), "moving": str(moving)})
    prepared = saved["preparation"]
    changes = prepared["mask_schedule"]["video"]["changes"]
    assert "prepared_mask_asset" not in changes[0]
    derived = next(row for row in prepared["assets"] if row["asset"] == changes[1]["prepared_mask_asset"])
    assert derived["binding"] == "permission_mask_1"

    changes.pop(0)
    _reseal_schedule(prepared["mask_schedule"])
    _write(pair_root, saved)
    for expected in (None, context):
        with pytest.raises(ValueError, match="scheduled video permission is missing its sealed grant"):
            stages.load_build_state(pair_root, execution_context=expected)


def test_rs1_candidate_payload_binds_real_prepared_bytes_and_original_request(admitted_build):
    """Payload computation is a proposal; independent host comparison is separate."""
    import copy
    from astrid.packs.h3_av.shared.custody_payload import build_payload, payload_digest

    root, state = admitted_build
    manifest = json.loads((root.parent / "compile" / "compilation.json").read_text())
    payload = build_payload(state, manifest)
    assert payload["permission_assets"][0]["derivation"]
    assert payload["request_relationship"]["original_request_digest"] == state["request_digest"]
    assert str(root.parent) not in json.dumps(payload)
    expected = payload_digest(payload)
    substituted = copy.deepcopy(state)
    substituted["request"]["prompt"] = "Another request"
    substituted["request_digest"] = normalize_request(substituted["request"]).digest
    with pytest.raises(ValueError, match="original intent"):
        build_payload(substituted, manifest)
    substituted = copy.deepcopy(state)
    substituted["preparation"]["resource_estimate"]["target_raw_rgb_bytes"] = 1
    assert payload_digest(build_payload(substituted, manifest)) != expected
    # Editing derived pixels plus editable hashes yields another proposal,
    # never the expected admission digest. Leave the original job untouched.
    substituted = copy.deepcopy(state)
    record = next(row for row in substituted["preparation"]["assets"]
                  if row.get("binding", "").startswith("permission_mask_"))
    Image.new("L", (64, 64), 255).save(record["path"])
    data = Path(record["path"]).read_bytes()
    record.update(sha256=hashlib.sha256(data).hexdigest(), size=len(data))
    assert substituted["preparation"]["job_digest"] == state["preparation"]["job_digest"]
    assert payload_digest(build_payload(substituted, manifest)) != expected


def test_rs1_candidate_payload_survives_physical_build_relocation(admitted_build, tmp_path):
    import shutil
    from astrid.packs.h3_av.shared.custody_payload import build_payload, payload_digest

    root, state = admitted_build
    original_base = root.parent
    relocated = tmp_path / "relocated"
    # Copy only the actual input/build artifacts; avoid recursively copying the
    # destination into itself. File bytes remain identical across relocation.
    relocated.mkdir()
    for child in original_base.iterdir():
        if child == relocated:
            continue
        target = relocated / child.name
        if child.is_dir():
            shutil.copytree(child, target)
        else:
            shutil.copy2(child, target)
    manifest = json.loads((original_base / "compile" / "compilation.json").read_text())
    expected = payload_digest(build_payload(state, manifest))

    def move(value):
        if isinstance(value, dict):
            return {key: move(item) for key, item in value.items()}
        if isinstance(value, list):
            return [move(item) for item in value]
        if isinstance(value, str) and value.startswith(str(original_base) + "/"):
            return str(relocated) + value[len(str(original_base)):]
        return value

    assert payload_digest(build_payload(move(state), move(manifest))) == expected


@pytest.mark.parametrize("artifact", ["permission", "workflow", "archive"])
def test_rs1_candidate_payload_checks_actual_bytes(admitted_build, artifact):
    from astrid.packs.h3_av.shared.custody_payload import build_payload

    root, state = admitted_build
    manifest = json.loads((root.parent / "compile" / "compilation.json").read_text())
    build_payload(state, manifest)
    if artifact == "permission":
        row = next(row for row in state["preparation"]["assets"]
                   if row.get("binding", "").startswith("permission_mask_"))
    elif artifact == "workflow":
        row = manifest["workflow"]["workflow.py"]
    else:
        row = manifest["managed_assets"]
    Path(row["path"]).write_bytes(b"substituted bytes")
    with pytest.raises(ValueError, match="artifact bytes"):
        build_payload(state, manifest)

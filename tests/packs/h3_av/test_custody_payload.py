"""Serialization definition only; lifecycle authentication remains unimplemented."""
import copy
import json
from pathlib import Path

import pytest
from PIL import Image

from astrid.packs.h3_av.shared.custody_payload import canonical_bytes, payload_digest


@pytest.fixture
def payload():
    return {
        "version": 1, "public_request": {"prompt": "Change left half"},
        "request_relationship": {"original": "request-a", "prepared": "request-b"},
        "resolved_job": {"digest": "job-a"}, "contribution_snapshot": {"digest": "snapshot-a"},
        "compilation": {"digest": "compilation-a"},
        "workflow_members": {"workflow.py": {"sha256": "member-a"}},
        "workflow_inputs": {"source_video": {"sha256": "source-a"}},
        "permission_assets": [{"sha256": "mask-a", "grant": "g1", "occurrence": "o1", "selector": 0}],
        "mask_schedule": {"permissions": ["g1"]}, "reference_identities": [],
        "resource_estimate": {"raw_rgb_bytes": 294912},
    }


def test_canonical_document_is_key_order_independent_and_utf8(payload):
    reversed_keys = dict(reversed(list(payload.items())))
    assert canonical_bytes(payload) == canonical_bytes(reversed_keys)
    payload["public_request"]["prompt"] = "é"
    assert b"\xc3\xa9" in canonical_bytes(payload)


@pytest.mark.parametrize("section", [
    "public_request", "request_relationship", "resolved_job", "contribution_snapshot",
    "compilation", "workflow_members", "workflow_inputs", "mask_schedule", "resource_estimate",
])
def test_every_semantic_section_affects_commitment(payload, section):
    changed = copy.deepcopy(payload)
    changed[section]["changed"] = True
    assert payload_digest(changed) != payload_digest(payload)


@pytest.mark.parametrize("field", ["sha256", "grant", "occurrence", "selector"])
def test_permission_bytes_and_associations_affect_commitment(payload, field):
    changed = copy.deepcopy(payload)
    changed["permission_assets"][0][field] = "substituted"
    assert payload_digest(changed) != payload_digest(payload)


@pytest.mark.parametrize("change", ["missing", "extra", "locator", "nan"])
def test_incomplete_or_unprojected_document_is_rejected(payload, change):
    if change == "missing":
        del payload["mask_schedule"]
    elif change == "extra":
        payload["worker_digest"] = "self-consistent"
    elif change == "locator":
        payload["permission_assets"][0]["path"] = "/worker/mask.png"
    else:
        payload["resource_estimate"]["bytes"] = float("nan")
    with pytest.raises(ValueError):
        canonical_bytes(payload)


@pytest.fixture
def reference_build(tmp_path):
    """An admitted text-plus-image-reference build, with real prepared bytes."""
    from astrid.packs.h3_av.shared import stages
    from astrid.packs.h3_av.shared.compile import compile_preparation
    from astrid.packs.h3_av.shared.prepare import prepare_request
    from astrid.packs.h3_av.shared.request import normalize_request

    base = tmp_path / "controller"
    base.mkdir()
    reference = base / "speaker.png"
    Image.new("RGB", (64, 64), (200, 40, 40)).save(reference)
    document = {
        "version": 2, "prompt": "The speaker in <Picture 1> talks.", "duration": 1,
        "output": {"size": [64, 64]}, "settings": {"seed": 1},
        "media": [{"id": "speaker", "asset": "speaker.png", "role": "reference", "modality": "image"}],
    }
    request = normalize_request(document)
    preparation = prepare_request(request, asset_map={"speaker.png": str(reference)}, out_dir=base / "prepare")
    compilation = compile_preparation(preparation, out_dir=base / "compile")
    root = base / "build"
    stages.save_build_state(root, request=request, document=document, preparation=preparation,
                            source=None, plan=stages._sealed_plan(compilation, preparation=preparation))
    state = json.loads((root / stages.STATE_NAME).read_text())
    manifest = json.loads((base / "compile" / "compilation.json").read_text())
    (measurement,) = state["preparation"]["conditioning_measurements"]
    # The planner records the job-local file it measured: the regression input.
    assert measurement["modality"] == "image"
    assert measurement["bound_file"].startswith(str(base) + "/")
    return base, state, manifest


def _relocate(value, old, new):
    if isinstance(value, dict):
        return {key: _relocate(item, old, new) for key, item in value.items()}
    if isinstance(value, list):
        return [_relocate(item, old, new) for item in value]
    if isinstance(value, str) and value.startswith(str(old) + "/"):
        return str(new) + value[len(str(old)):]
    return value


def test_reference_measurement_binds_bytes_not_job_path(reference_build, tmp_path):
    """Controller admission and worker rebuild run in different job directories.

    A conditioning reference's measured bound_file is job-local, so it must be
    committed by content identity: moving the job keeps the commitment, while
    other bytes at the bound file change it.
    """
    import shutil

    from astrid.packs.h3_av.shared.custody_payload import build_payload

    base, state, manifest = reference_build
    expected = payload_digest(build_payload(state, manifest))
    worker = tmp_path / "worker"
    shutil.copytree(base, worker)
    moved_state, moved_manifest = _relocate(state, base, worker), _relocate(manifest, base, worker)
    assert moved_state["preparation"]["conditioning_measurements"][0]["bound_file"].startswith(str(worker) + "/")
    payload = build_payload(moved_state, moved_manifest)
    assert payload_digest(payload) == expected
    assert str(base) not in json.dumps(payload) and str(worker) not in json.dumps(payload)

    bound = Path(moved_state["preparation"]["conditioning_measurements"][0]["bound_file"])
    substituted = bound.with_name("substituted.png")
    shutil.copyfile(bound, substituted)
    moved_state["preparation"]["conditioning_measurements"][0]["bound_file"] = str(substituted)
    assert payload_digest(build_payload(moved_state, moved_manifest)) == expected
    Image.new("RGB", (64, 64), (40, 200, 40)).save(substituted)
    assert payload_digest(build_payload(moved_state, moved_manifest)) != expected


def test_stray_bound_file_locator_is_refused(payload, reference_build):
    from astrid.packs.h3_av.shared.custody_payload import build_payload

    payload["resolved_job"]["bound_file"] = "/worker/h3/plan/assets/speaker.png"
    with pytest.raises(ValueError, match="unprojected locator"):
        canonical_bytes(payload)
    _, state, manifest = reference_build
    state["plan"]["stray"] = {"bound_file": state["preparation"]["conditioning_measurements"][0]["bound_file"]}
    with pytest.raises(ValueError, match="unknown locator"):
        build_payload(state, manifest)

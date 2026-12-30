"""Public unbound H3 discovery must match the default native video_ref build."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import shutil

import pytest

from astrid.core.generation import entries
from astrid.packs.vibecomfy.production_engine import load_workflow_path, workflow_members
from tests.packs.h3_av.derive_v2v_discovery import default_build, derive, verify_pins

WORKFLOWS = Path(__file__).resolve().parents[3] / "astrid/packs/h3_av/workflows"
BUNDLE = WORKFLOWS / "native_v2v_discovery/_v2v.py"


def test_public_default_matches_native_video_ref_and_audio(tmp_path):
    entry = entries.find_entry("h3")
    unbound = entries.requirements(entry, {})
    verify_pins(unbound)
    built = default_build(tmp_path)
    assert entries.requirements({**entry, "workflow": built["workflow"]}, {}) == unbound
    assert Path(built["bundle"]) != BUNDLE.parent
    prepared = json.loads((tmp_path / "h3/preparation.json").read_text())
    assert prepared["source_conform"]["decoded_av"]["has_audio"] is True
    source, = prepared["request"]["media"]
    assert source["asset"] == "video_ref" and source["resolved_range"] == [0, 24]
    edit, = source["edit"]
    assert edit["stream"] == "video" and edit["mask"]["full_frame"]
    assert edit["resolved"]["range"] == [0, 24]
    api = built["workflow"].compile("api", run_inputs=built["bindings"])
    sampler, = [v["inputs"] for v in api.values() if v["class_type"] == "H3V2VGranularFractionalDenoise"]
    assert sampler["audio_strength"] == 0
    concat = api[sampler["source_audio"][0]]
    assert concat["class_type"] == "AudioConcat"
    assert api[concat["inputs"]["audio1"][0]]["class_type"] == "VHS_LoadVideoFFmpeg"
    for name, content in derive(built).items():
        assert (BUNDLE.parent / name).read_bytes() == content, f"regenerate {name} via derive_v2v_discovery"


def test_attached_graph_precedes_discovery(tmp_path):
    request = tmp_path / "request.json"
    request.write_text(json.dumps({
        "version": 2, "prompt": "A lake.", "duration": 1,
        "settings": {"turbo": {"enabled": False}}, "media": [],
    }))
    entry = entries.find_entry("h3")
    inputs = {"request": str(request)}
    attached = entries.attach_hooks(entry, inputs, tmp_path)
    manifest = entries.requirements({**attached, "bundle": str(tmp_path / "absent")}, inputs)
    assert len(manifest["models"]) == 4
    assert all(row["subdir"] != "loras" for row in manifest["models"])
    assert len(entries.requirements(entry, {})["models"]) == 5


def test_private_bundle_is_readable_without_advertising_another_entry(tmp_path):
    from vibecomfy.registry.ready import ready_template_discovery

    rows = [entry for entry in entries.user_entries() if entry.get("contribution") == "h3_av.h3"]
    entry, = rows
    assert entry["id"] == "h3" and entry["default_mode"] == "v2v"
    assert entry["modes"] == ["i2v", "v2v", "video-edit"]
    assert entries.bundle_path(entry) == BUNDLE
    assert entry["hooks_declared"] == ["build", "after_outputs"]
    assert not any(row.path.parent == BUNDLE.parent
                   for row in ready_template_discovery(roots=[WORKFLOWS]).records)
    assert all(path.is_file() for path, _ in workflow_members(BUNDLE).values())
    loaded = load_workflow_path(BUNDLE, tmp_path)
    graph = loaded.resolved.workflow
    assert {"source_video", "mask_0"} <= {name for name, spec in graph.inputs.items() if spec.required}
    assert entries.requirements({**entry, "workflow": graph}, {}) == entries.requirements(entry, {})


@pytest.mark.parametrize("fault", ["missing_digest", "wrong_size", "conflicting_node"])
def test_discovery_refuses_incomplete_or_conflicting_pins(tmp_path, fault):
    entry = entries.find_entry("h3")
    manifest = entries.requirements(entry, {})
    model = manifest["models"][0]
    pin = manifest["extra"]["nodes"][0]["commit"]
    old, new = {
        "missing_digest": (repr(model["sha256"]), "None"),
        "wrong_size": (str(model["size"]), str(model["size"] + 1)),
        "conflicting_node": (pin, "a" * 40),
    }[fault]
    path = tmp_path / BUNDLE.name
    shutil.copytree(BUNDLE.parent, tmp_path, dirs_exist_ok=True)
    original = path.read_text()
    assert old in original
    path.write_text(original.replace(old, new, 1))
    with pytest.raises(ValueError, match="H3 discovery metadata differs"):
        entries.requirements({**entry, "bundle": str(path)}, {})


def test_archived_workflow_and_masks_are_unchanged():
    archive = WORKFLOWS / "lanpaint_h3_av_generalized"
    expected = {
        "mask_full_frame.png": "bcbc6286dd1723da8b2575971fd80890306ad583a60413fa10112475d61d5c31",
        "mask_preserve.png": "051bfbda34c73ac4b83df67bb533090524e543e59b09cf65e65dccd54bb39e05",
        "source.json": "8d0891fa09a62a7acb79cc5177ed6ceb669a959327941133dc41287530c8ecc7",
        "workflow.py": "f7bf09625c8c1f1ca4d02ccb3c7efc982621d5dc80c2c647e4bfd347f47dbfea",
        "workflow.vibe.json": "1c1fe14f12863664628f0f80c4af3399d8eff018d14c36aa50093979b6a97eb5",
    }
    for name, digest in expected.items():
        assert hashlib.sha256((archive / name).read_bytes()).hexdigest() == digest

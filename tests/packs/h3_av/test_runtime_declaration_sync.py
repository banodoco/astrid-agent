from __future__ import annotations

from astrid.packs.h3_av.shared.generation import generation_inputs_from_bindings

import hashlib
import json
import re
import subprocess
from pathlib import Path

import yaml
from PIL import Image

from astrid.core.generation.engine_recipe import load_recipe
from astrid.packs.h3_av.shared.compile import compile_preparation
from astrid.packs.h3_av.shared.generation import build_generation_workflow, native_runtime_requirements
from astrid.packs.h3_av.shared.prepare import prepare_request
from astrid.packs.h3_av.shared.request import normalize_request


PACK = Path(__file__).resolve().parents[3] / "astrid/packs/h3_av"


def _recipe_runtime() -> dict[str, str]:
    recipe = load_recipe("comfyui", "linux-x86_64-cu130")
    source = next(row for row in recipe.sources if row.name == "comfyui")
    # Version read from comfyui_version.py at the immutable source commit.
    assert source.pin.revision == "6bfaacc67c2103481e5f0c84d75257cd0581d86a"
    observed_version = "0.36.0"
    environment = next(row for row in recipe.environments if row.name == recipe.primary_environment)
    lock_ref = environment.requirements.packaged_lock
    assert lock_ref is not None
    lock_path = PACK.parents[1] / lock_ref.path
    lock_bytes = lock_path.read_bytes()
    assert hashlib.sha256(lock_bytes).hexdigest() == lock_ref.sha256
    lock = lock_bytes.decode("utf-8")
    packages = {
        name: "==" + re.search(rf"^{re.escape(name)}==([^\s\\]+)", lock, re.MULTILINE).group(1)
        for name in ("comfy-kitchen", "comfy-aimdo")
    }
    torch = next(row.version for row in environment.final_wheels if row.name == "torch")
    return {
        "comfy_commit": source.pin.revision,
        "comfy_version": f"=={observed_version}",
        "packages": {"torch": f"=={torch}", **packages},
    }


def _assert_runtime(actual: dict, expected: dict[str, str]) -> None:
    assert actual["comfy_commit"] == expected["comfy_commit"]
    assert actual["comfy_version"] == expected["comfy_version"]
    assert actual["packages"] == expected["packages"]


def _compile_v2_context(tmp_path: Path, *, with_reference: bool):
    tmp_path.mkdir(parents=True)
    source = tmp_path / "source.mp4"
    subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
         "color=c=blue:s=1024x576:r=24:d=2", "-f", "lavfi", "-i",
         "sine=frequency=440:sample_rate=48000:duration=2", "-c:v", "libx264", "-pix_fmt",
         "yuv420p", "-c:a", "aac", "-ar", "48000", str(source)],
        check=True,
        capture_output=True,
    )
    media = [{
        "id": "source", "asset": "source.mp4", "role": "timeline", "modality": "video",
        "at": {"frame": 0}, "range": [0, "39/24"],
    }]
    asset_map = {"source.mp4": str(source)}
    if with_reference:
        reference = tmp_path / "reference.png"
        Image.new("RGB", (16, 16), color=(32, 64, 128)).save(reference)
        media.append({"id": "look", "asset": "reference.png", "role": "reference", "modality": "image"})
        asset_map["reference.png"] = str(reference)
    request = normalize_request({
        "version": 2, "prompt": "Continue the source.", "duration": 2,
        "media": media, "settings": {},
    })
    prepared = prepare_request(request, asset_map=asset_map)
    return compile_preparation(prepared, out_dir=tmp_path / "compiled")


def test_active_h3_runtime_declarations_match_the_shared_recipe_and_lock(tmp_path: Path) -> None:
    expected = _recipe_runtime()

    # The generated native-v1/source-free graph is the active built form.
    generated = build_generation_workflow(generation_inputs_from_bindings(
        references=["reference.png"], prompt="A scene.", frames=24,
        model="minimax_h3_ref2va_pruned_int8_convrot.safetensors", steps=8, seed=1,
    ))
    _assert_runtime(generated.metadata["requirements"]["runtime"], expected)
    reference = tmp_path / "generated/reference.png"
    reference.parent.mkdir(parents=True)
    Image.new("RGB", (16, 16), color=(32, 64, 128)).save(reference)
    v1_request = normalize_request({
        "version": 2, "duration": 1, "prompt": "A scene.",
        "media": [{"asset": "reference.png", "role": "reference", "modality": "image"}],
        "settings": {"steps": 8, "seed": 1},
    })
    v1_preparation = prepare_request(v1_request, asset_map={"reference.png": str(reference)})
    v1_compiled = compile_preparation(v1_preparation, out_dir=tmp_path / "generated/compiled")
    assert v1_compiled["workflow"]["workflow.py"]["path"].endswith("workflow-bundle/workflow.py")

    # Compile the maintained prefix graph both with and without a reference.
    # Check the emitted runtime declarations against the pinned engine recipe.
    no_reference = _compile_v2_context(tmp_path / "without-reference", with_reference=False)
    with_reference = _compile_v2_context(tmp_path / "with-reference", with_reference=True)
    assert no_reference["workflow"]["workflow.py"]["path"].endswith(
        "workflow-bundle/workflow.py"
    )
    assert with_reference["workflow"]["workflow.py"]["path"].endswith(
        "workflow-bundle/workflow.py"
    )
    from vibecomfy.security.provenance import Provenance
    from vibecomfy.workflow_bundle import load_bundle

    selected_generated = load_bundle(
        v1_compiled["workflow"]["workflow.py"]["path"], trust=Provenance.AGENT_AUTHORED
    )
    _assert_runtime(selected_generated.workflow.metadata["requirements"]["runtime"], expected)

    _assert_runtime(native_runtime_requirements(), expected)
    for compiled in (no_reference, with_reference):
        selected = load_bundle(
            compiled["workflow"]["workflow.py"]["path"], trust=Provenance.AGENT_AUTHORED
        )
        _assert_runtime(selected.workflow.metadata["requirements"]["runtime"], expected)
        assert "MiniMaxH3AssembleExtension" in {node.class_type for node in selected.workflow.nodes.values()}

    profile = yaml.safe_load((PACK / "profiles/native-v1.yaml").read_text(encoding="utf-8"))
    assert profile["runtime"]["comfy_version"] == expected["comfy_version"]
    for package, version in expected["packages"].items():
        assert profile["runtime"][package] == version

    contribution = yaml.safe_load((PACK / "extensions/vibecomfy.workflows/h3.yaml").read_text())
    manifest = PACK / "extensions/vibecomfy.workflows/h3.yaml"
    bundle = (manifest.parent / contribution["ready_root"] / contribution["entries"][0]["bundle"]).resolve()
    assert bundle == PACK / "workflows/native_v2v_discovery/_v2v.py"
    assert bundle.is_file() and bundle.with_suffix(".vibe.json").is_file()
    assert bundle.with_name("source.json").is_file()
    # Keep the independent three-file guard for the original archive.
    bundle = PACK / "workflows/lanpaint_h3_av_generalized"
    assert all((bundle / name).is_file() for name in ("source.json", "workflow.py", "workflow.vibe.json"))
    assert contribution["build"] == "hooks.py:build"
    assert not (PACK / "workflows/native_h3_continuation").exists()
    assert not (PACK / "workflows/native_h3_continuation_refs").exists()


def test_engine_facts_positional_compatibility_and_canonical_custom_node_sources():
    from astrid.core.generation.engine_facts import EngineFacts, comfyui_facts
    from astrid.core.generation.engine_recipe import load_recipe
    from pathlib import PurePosixPath

    sentinel = object()
    legacy = EngineFacts(*([sentinel] * 10))
    assert legacy.custom_node_sources is None
    actual = comfyui_facts().custom_node_sources()
    expected = {PurePosixPath(source.relative_path).name: source.pin
                for source in load_recipe("comfyui", "linux-x86_64-cu130").sources
                if PurePosixPath(source.relative_path).parent.name == "custom_nodes"}
    assert actual == expected
    assert {"ComfyUI-H3-Motion-Context-MultiRef", "ComfyUI-VideoHelperSuite"} <= set(actual)


def test_nkd_cache_join_is_exact_and_not_a_worker_checkout(tmp_path):
    import os
    import runpy
    import subprocess
    from pathlib import PurePosixPath

    import vibecomfy

    root = Path(os.environ.get("ASTRID_VIBECOMFY_CHECKOUT",
                              Path(vibecomfy.__file__).resolve().parents[1]))
    from astrid.core.generation.vibecomfy_dependency import VIBECOMFY_ENGINE_REVISION

    expected = VIBECOMFY_ENGINE_REVISION
    assert subprocess.check_output(["git", "-C", str(root), "rev-parse", "HEAD"],
                                   text=True).strip() == expected
    assert Path(vibecomfy.__file__).resolve().is_relative_to(root.resolve())
    assert hashlib.sha256((root / "custom_nodes.lock").read_bytes()).hexdigest() == "8ab9112f9050f54f120b292d3256fd80fe851feaf606d26345d3b1a21249a3d6"
    for platform in ("linux-x86_64-cu130", "windows-x86_64-cu130"):
        recipe = load_recipe("comfyui", platform)
        vibe = next(row for row in recipe.sources if row.name == "vibecomfy")
        assert vibe.pin.revision == expected
        assert "ComfyUI-NKD-Basic-Tools" not in {
            PurePosixPath(row.relative_path).name for row in recipe.sources
        }
        assert all("NKD" not in row.name for row in recipe.sources)
    # Execute the pinned VibeComfy capture-reproduction and consumer tests in
    # the exact dependency checkout used by the existing focused-proof job.
    tests = runpy.run_path(str(root / "tests/test_nkd_object_info_cache.py"))
    tests["test_nkd_capture_reproduces_shipped_cache"](tmp_path / "cache")
    tests["test_nkd_cache_consumer_preserves_runtime_node_contract"]()

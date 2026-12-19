from __future__ import annotations

import hashlib
import json
import re
import shutil
from dataclasses import FrozenInstanceError

import pytest

from astrid.core.generation import engine_recipe as recipes
from astrid.core.generation.engine_contracts import DataRef, ModelLockValidationError, RecipeValidationError, UnknownEngine, UnsupportedPlatform, UnsafePathError
from astrid.core.generation.engine_runner_target import _health_facts
from astrid.core.generation.vibecomfy_dependency import VIBECOMFY_ENGINE_REVISION


def _model_ref(tmp_path, value):
    path = tmp_path / "models.json"
    path.write_text(json.dumps(value), encoding="utf-8")
    return DataRef("models.json", hashlib.sha256(path.read_bytes()).hexdigest())


def test_index_roundtrips_windows_and_linux_recipes_with_immutable_values():
    windows = recipes.load_recipe("comfyui", "windows-x86_64-cu130")
    wan_windows = recipes.load_recipe("wan2gp", "windows-x86_64-cu128")
    linux = recipes.load_recipe("comfyui", "linux-x86_64-cu130")
    assert recipes.serialize_recipe(windows) == recipes.serialize_recipe(recipes.load_recipe(windows.engine, windows.platform))
    assert recipes.serialize_recipe(wan_windows) == recipes.serialize_recipe(recipes.load_recipe(wan_windows.engine, wan_windows.platform))
    assert recipes.serialize_recipe(linux) == recipes.serialize_recipe(recipes.load_recipe(linux.engine, linux.platform))
    assert windows.start.bind_host == wan_windows.start.bind_host == linux.start.bind_host == "127.0.0.1"
    assert windows.start.port == linux.start.port == 8188
    assert wan_windows.platform == "windows-x86_64-cu128"
    assert [(wheel.name, wheel.version) for wheel in wan_windows.environments[0].final_wheels] == [
        ("torch", "2.8.0+cu128"), ("torchvision", "0.23.0+cu128"), ("torchaudio", "2.8.0+cu128")]
    assert len(windows.environments[0].final_wheels) == 3
    assert windows.environments[0].requirements.mode == "resolve-once"
    assert {source.name for source in windows.sources} == {"comfyui", "vibecomfy", "h3-motion-context", "videohelpersuite", "comfyui-whisper"}
    models = recipes.load_recipe_model_lock(linux.engine, linux.platform).models
    assert len(models) == 38  # 4a89391f and 2c58a6b2 extend the inventory
    # The original five H3 models remain the leading locked inventory.
    assert [model.bytes for model in models[:5]] == [
        20970379616, 27141342152, 2811065184, 605254808, 1956193000,
    ]
    assert [model.revision for model in models[:5]] == ["e5eb578a89295337b8ff433a035929ce0279e0b6"] * 5
    assert [model.sha256 for model in models[:5]] == [
        "9255f52b6677845ad238f20dfaafa94727053694127ab7f255c048f0f9365779",
        "bc2ced0fbea64757fa9acddccfc0b3f4819d1dcf1da6c124d690d368be283923",
        "52a2c8c73583c86e4f41cdcce3a6ad0ea562987bc0bf3d60a0cef5f5c8e60c0e",
        "8e505d95dd1561d47abd43d4238fd40d9bb1ae9e147ed0a4cba778d76ae4db48",
        "2339acdf19bfe123f46b971ea35d367a84adb85de43627e1eceafa5a5b2b111e",
    ]
    with pytest.raises(TypeError):
        windows.start.env["VIBECOMFY_HEADLESS"] = "0"
    with pytest.raises(FrozenInstanceError):
        windows.sources[0].pin.revision = "0" * 40


def test_unknown_fields_are_rejected_in_a_declared_recipe_row(monkeypatch, tmp_path):
    declaration = tmp_path / "packs/x/extensions/generation.engine/x.yaml"
    declaration.parent.mkdir(parents=True)
    declaration.write_text("recipes:\n  - platform: linux-x86_64-cu130\n    path: packs/x/r.json\n    sha256: abc\n    surprise: 1\n")
    monkeypatch.setattr(recipes, "_ROOT", tmp_path)
    with pytest.raises(RecipeValidationError, match="unknown surprise"):
        recipes.load_recipe_index()


def test_a_platform_may_hold_two_engines_but_a_duplicate_row_is_rejected(monkeypatch, tmp_path):
    folder = tmp_path / "packs/multi/extensions/generation.engine"
    folder.mkdir(parents=True)
    (folder / "comfyui.yaml").write_text(
        "recipes:\n  - platform: linux-x86_64-cu130\n    path: packs/runpod/r.json\n    sha256: " + "a" * 64 + "\n")
    (folder / "wan2gp.yaml").write_text(
        "recipes:\n  - platform: linux-x86_64-cu130\n    path: packs/wan2gp/r.json\n    sha256: " + "b" * 64 + "\n")
    monkeypatch.setattr(recipes, "_ROOT", tmp_path)
    rows = [(row.engine, row.platform) for row in recipes.load_recipe_index().entries]
    assert set(rows) == {("comfyui", "linux-x86_64-cu130"), ("wan2gp", "linux-x86_64-cu130")}
    (folder / "comfyui.yaml").write_text(
        "recipes:\n  - platform: linux-x86_64-cu130\n    path: packs/runpod/a.json\n    sha256: " + "a" * 64 +
        "\n  - platform: linux-x86_64-cu130\n    path: packs/runpod/b.json\n    sha256: " + "b" * 64 + "\n")
    with pytest.raises(RecipeValidationError, match="engine and platform"):
        recipes.load_recipe_index()


def test_windows_comfy_resolve_once_pins_whisper_as_a_constraint():
    recipe = recipes.load_recipe("comfyui", "windows-x86_64-cu130")
    requirements = recipe.environments[0].requirements
    assert requirements.mode == "resolve-once"
    assert "openai-whisper==20250625" in requirements.constraints


def test_windows_whisper_soundfile_dependency_is_in_the_real_recipe():
    recipe = recipes.load_recipe("comfyui", "windows-x86_64-cu130")
    requirements = recipe.environments[0].requirements
    assert "soundfile==0.14.0" in requirements.constraints

    whisper_patch = next(patch for patch in recipe.source_patches if patch.source == "comfyui-whisper")
    replacement = (recipes._ROOT / whisper_patch.replacement).read_text(encoding="utf-8")
    assert re.search(r"^import soundfile\b|^from soundfile\b", replacement, re.MULTILINE)


def test_the_linux_base_engine_is_one_package_owned_row_with_the_merged_locks():
    platform = "linux-x86_64-cu130"
    index = recipes.load_recipe_index()
    entries = {(entry.engine, entry.platform): entry for entry in index.entries}
    assert [key for key in entries if key[1] == platform] == [("comfyui", platform)]
    entry = entries[("comfyui", platform)]
    assert entry.recipe.path == "packs/runpod/recipe.linux-cu130.json"
    assert entry.recipe.sha256 == hashlib.sha256((recipes._ROOT / entry.recipe.path).read_bytes()).hexdigest()

    recipe = recipes.load_recipe("comfyui", platform)
    lock = recipes.load_recipe_model_lock("comfyui", platform)
    requirements = recipe.environments[0].requirements.packaged_lock
    assert requirements.path == "packs/runpod/requirements.linux-cu130.lock"
    assert hashlib.sha256((recipes._ROOT / requirements.path).read_bytes()).hexdigest() == requirements.sha256
    lock_text = (recipes._ROOT / requirements.path).read_text(encoding="utf-8")
    for pin in (  # ComfyUI at VibeComfy's pin brings its own requirements
        "comfyui-frontend-package==1.53.6", "comfyui-workflow-templates==0.11.62",
        "comfyui-embedded-docs==0.5.11", "comfy-aimdo==0.5.5", "comfy-kitchen==0.2.35",
        "opencv-python-headless==5.0.0.93",
    ):
        assert any(line.startswith(pin + " ") for line in lock_text.splitlines())
    assert recipe.models_lock.path == "packs/runpod/models.lock.json"
    assert recipe.sources[0].name == "comfyui"
    argv = list(recipe.start.argv)
    assert argv[argv.index("--models-directory") + 1] == "{models_root}"
    destinations = {model.destination for model in lock.models}
    assert {"diffusion_models/qwen_image_2.1_turbo_int8_convrot.safetensors",
            "text_encoders/qwen3vl_8b_int8_convrot.safetensors",
            "vae/qwen_image_2.1_vae_bf16.safetensors"} <= destinations


def test_plain_comfyui_and_packaged_client_share_vibecomfy_authority():
    plain = recipes.load_recipe("comfyui", "linux-x86_64-cu130")
    packaged = recipes.load_recipe("comfyui", "windows-x86_64-cu130")
    pins = recipes.load_pin_set(plain.pins)
    assert plain.pins == packaged.pins
    for recipe in (plain, packaged):
        bindings = [source for source in recipe.sources if source.name == "vibecomfy"]
        assert len(bindings) == 1
        assert bindings[0].relative_path == "runtime/vibecomfy"
        assert bindings[0].pin == pins["vibecomfy"]
        assert bindings[0].pin.repository == "https://github.com/banodoco/VibeComfy.git"
        assert bindings[0].pin.revision == VIBECOMFY_ENGINE_REVISION
        assert next(s.pin.revision for s in recipe.sources if s.name == "comfyui") == (
            "6bfaacc67c2103481e5f0c84d75257cd0581d86a")
    declarations = sum(path.read_text().count('https://github.com/banodoco/VibeComfy.git')
                       for path in (recipes._ROOT / "packs").rglob("*.json"))
    assert declarations == 2  # the Windows and Linux recipes' shared pin manifests


def test_runpod_linux_recipe_binds_vibecomfy_to_h3_pin():
    recipe = recipes.load_recipe("comfyui", "linux-x86_64-cu130")
    pins = recipes.load_pin_set(recipe.pins)
    bindings = [source for source in recipe.sources if source.name == "vibecomfy"]
    assert len(bindings) == 1
    assert bindings[0].relative_path == "runtime/vibecomfy"
    assert bindings[0].pin == pins["vibecomfy"]
    expected_sources = {
        "comfyui": ("https://github.com/Comfy-Org/ComfyUI.git", "6bfaacc67c2103481e5f0c84d75257cd0581d86a"),
        "vibecomfy": ("https://github.com/banodoco/VibeComfy.git", VIBECOMFY_ENGINE_REVISION),
        "h3-motion-context": ("https://github.com/seitanism/ComfyUI-H3-Motion-Context-MultiRef.git", "361624fb406b63eb6694442eac6c895fc1533a70"),
        "videohelpersuite": ("https://github.com/Kosinkadink/ComfyUI-VideoHelperSuite.git", "4ee72c065db22c9d96c2427954dc69e7b908444b"),
        "comfyui-hunyuanvideo-foley": ("https://github.com/BobRandomNumber/ComfyUI-HunyuanVideo_Foley.git", "b94f7aca877ff2be5bc264b057abee3dac682c1b"),
        "comfyui-whisper": ("https://github.com/yuvraj108c/ComfyUI-Whisper.git", "006a709848259ed3d69e2f9fcfd7a75f6c860ddd"),  # 4a89391f
        "comfyui-qwentts": ("https://github.com/1038lab/ComfyUI-QwenTTS.git", "d8122a8ba835b65fd65c113d2b273b1ad1579293"),
    }
    assert {s.name: (s.pin.repository, s.pin.revision) for s in recipe.sources} == expected_sources


def test_unknown_engine_and_known_unsupported_platform_are_distinct():
    with pytest.raises(UnknownEngine):
        recipes.load_recipe("not-a-pack", "linux-x86_64-cu130")
    with pytest.raises(UnsupportedPlatform):
        recipes.load_recipe("wan2gp", "windows-x86_64-cu130")


def test_invalid_model_lock_schema_is_rejected(monkeypatch, tmp_path):
    monkeypatch.setattr(recipes, "_ROOT", tmp_path)
    ref = _model_ref(tmp_path, {"schema": "wrong", "models": []})
    with pytest.raises(ModelLockValidationError, match="unknown model lock schema"):
        recipes.load_model_lock(ref)


def test_model_path_traversal_is_rejected(monkeypatch, tmp_path):
    monkeypatch.setattr(recipes, "_ROOT", tmp_path)
    lock = {"schema": "astrid.models-lock.v1", "models": [{
        "name": "unsafe", "repository": "owner/repo", "revision": "a" * 40,
        "path": "weights/model.safetensors", "url": None, "destination": "../outside",
        "bytes": 3, "sha256": "b" * 64,
    }]}
    with pytest.raises(UnsafePathError):
        recipes.load_model_lock(_model_ref(tmp_path, lock))


def test_duplicate_model_destinations_are_rejected(monkeypatch, tmp_path):
    monkeypatch.setattr(recipes, "_ROOT", tmp_path)
    row = {"name": "one", "repository": "owner/repo", "revision": "a" * 40,
           "path": "weights/model.safetensors", "url": None, "destination": "weights/model.safetensors",
           "bytes": 3, "sha256": "b" * 64}
    lock = {"schema": "astrid.models-lock.v1", "models": [row, {**row, "name": "two"}]}
    with pytest.raises(ModelLockValidationError, match="duplicate model destination"):
        recipes.load_model_lock(_model_ref(tmp_path, lock))


def test_local_recipe_lookup_does_not_clone_or_call_network(monkeypatch):
    import subprocess
    import urllib.request

    monkeypatch.setattr(subprocess, "run", lambda *_a, **_k: pytest.fail("lookup spawned a process"))
    monkeypatch.setattr(urllib.request, "urlopen", lambda *_a, **_k: pytest.fail("lookup accessed the network"))
    recipe = recipes.load_recipe("comfyui", "linux-x86_64-cu130")
    assert recipe.engine == "comfyui"


def test_engine_errors_expose_the_stable_public_fields():
    with pytest.raises(UnsupportedPlatform) as caught:
        recipes.load_recipe("wan2gp", "linux-x86_64-cu130")
    error = caught.value
    assert (error.code, error.message, error.step_id, error.retryable, error.recovery_handle) == (
        "unsupported_platform", str(error), None, False, None,
    )


def _recipe_workspace(tmp_path, monkeypatch, mutate):
    tmp_path.mkdir(parents=True, exist_ok=True)
    source_root = recipes._ROOT
    packs = tmp_path / "packs"
    shutil.copytree(source_root / "packs", packs)
    declaration = packs / "vibecomfy/extensions/generation.engine/comfyui.yaml"
    row = next(item for item in recipes._index_rows() if item["engine"] == "comfyui" and item["platform"] == "windows-x86_64-cu130")
    recipe_path = packs / row["recipe"]["path"].removeprefix("packs/")
    recipe = json.loads(recipe_path.read_text(encoding="utf-8"))
    mutate(recipe)
    recipe_bytes = json.dumps(recipe, separators=(",", ":"), ensure_ascii=False).encode()
    recipe_path.write_bytes(recipe_bytes)
    declaration.write_text(declaration.read_text(encoding="utf-8").replace(
        row["recipe"]["sha256"], hashlib.sha256(recipe_bytes).hexdigest()), encoding="utf-8")
    monkeypatch.setattr(recipes, "_ROOT", tmp_path)


@pytest.mark.parametrize("schema", ["astrid.engine-recipe.v2", "wrong"])
def test_invalid_recipe_schema_is_rejected(monkeypatch, tmp_path, schema):
    _recipe_workspace(tmp_path, monkeypatch, lambda recipe: recipe.update(schema=schema))
    with pytest.raises(RecipeValidationError, match="unknown recipe schema"):
        recipes.load_recipe("comfyui", "windows-x86_64-cu130")


def test_unknown_recipe_field_is_rejected(monkeypatch, tmp_path):
    _recipe_workspace(tmp_path, monkeypatch, lambda recipe: recipe.update(unreviewed=True))
    with pytest.raises(RecipeValidationError, match="unknown unreviewed"):
        recipes.load_recipe("comfyui", "windows-x86_64-cu130")


@pytest.mark.parametrize("path", ["//outside.invalid/system_stats", "https://outside.invalid/system_stats",
                                    "/system_stats?next=//outside.invalid", "/system_stats#fragment",
                                    r"/system_stats\..\outside", "/system_stats/../outside"])
def test_health_paths_reject_cross_origin_and_non_path_references(monkeypatch, tmp_path, path):
    _recipe_workspace(tmp_path, monkeypatch, lambda recipe: recipe["health"].update(path=path))
    with pytest.raises(RecipeValidationError, match="same-origin absolute URL path"):
        recipes.load_recipe("comfyui", "windows-x86_64-cu130")


@pytest.mark.parametrize("field,value", [
    ("timeout_seconds", True), ("timeout_seconds", 0), ("timeout_seconds", float("nan")),
    ("timeout_seconds", float("inf")), ("poll_interval_seconds", True),
    ("poll_interval_seconds", 0), ("poll_interval_seconds", float("nan")),
    ("poll_interval_seconds", float("inf")),
])
def test_health_durations_must_be_finite_positive_numbers(monkeypatch, tmp_path, field, value):
    _recipe_workspace(tmp_path, monkeypatch, lambda recipe: recipe["health"].update({field: value}))
    with pytest.raises(RecipeValidationError, match="health timeouts"):
        recipes.load_recipe("comfyui", "windows-x86_64-cu130")


def test_pin_set_mapping_is_immutable(monkeypatch):
    recipe = recipes.load_recipe("comfyui", "windows-x86_64-cu130")
    pins = recipes.load_pin_set(recipe.pins)
    with pytest.raises(TypeError):
        pins["other"] = recipe.sources[0].pin


def test_duplicate_source_paths_are_rejected(monkeypatch, tmp_path):
    def duplicate(recipe):
        recipe["source_bindings"][1]["relative_path"] = recipe["source_bindings"][0]["relative_path"]
    _recipe_workspace(tmp_path, monkeypatch, duplicate)
    with pytest.raises(RecipeValidationError, match="duplicate source path"):
        recipes.load_recipe("comfyui", "windows-x86_64-cu130")


def test_malformed_recipe_placeholders_are_rejected(monkeypatch, tmp_path):
    def malformed(recipe):
        recipe["start"]["argv"][0] = "{python"
    _recipe_workspace(tmp_path, monkeypatch, malformed)
    with pytest.raises(RecipeValidationError, match="malformed recipe placeholder"):
        recipes.load_recipe("comfyui", "windows-x86_64-cu130")


def test_duplicate_requirements_source_paths_are_rejected(monkeypatch, tmp_path):
    def duplicate(recipe):
        inputs = recipe["environments"][0]["requirements"]["input_paths"]
        inputs.append(dict(inputs[0]))
    _recipe_workspace(tmp_path, monkeypatch, duplicate)
    with pytest.raises(RecipeValidationError, match="duplicate requirements source path"):
        recipes.load_recipe("comfyui", "windows-x86_64-cu130")


def test_packaged_pin_refresh_composes_all_indexed_engines():
    for entry in recipes.load_recipe_index().entries:
        recipe = recipes.load_recipe(entry.engine, entry.platform)
        assert recipes.load_pin_set(recipe.pins)
    environment = json.loads(
        (recipes._ROOT / "packs/vibecomfy/environment.windows-nvidia.json").read_text()
    )
    windows = recipes.load_recipe("comfyui", "windows-x86_64-cu130")
    assert recipes.load_pin_set(DataRef(**environment["pins"]))["vibecomfy"] == (
        recipes.load_pin_set(windows.pins)["vibecomfy"]
    )


@pytest.mark.parametrize("platform", ["linux-x86_64-cu130", "windows-x86_64-cu130"])
def test_whisper_node_is_required_by_recipe_health(platform):
    recipe = recipes.load_recipe("comfyui", platform)
    object_info = {node: {} for node in recipe.health.required_nodes if node != "Apply Whisper"}

    facts = _health_facts({"system": {}}, object_info, recipe.health.required_nodes)

    assert facts["healthy"] is True
    assert facts["required_nodes_present"] is False


@pytest.mark.parametrize("platform", ["linux-x86_64-cu130", "windows-x86_64-cu130"])
def test_whisper_is_workflow_scoped_not_shared_engine_health(platform):
    recipe = recipes.load_recipe("comfyui", platform)
    object_info = {node: {} for node in recipe.health.required_nodes if node != "Apply Whisper"}

    required = recipes.engine_health_required_nodes(recipe)
    facts = _health_facts({"system": {}}, object_info, required)

    assert "Apply Whisper" not in required
    assert facts["healthy"] is True
    assert facts["required_nodes_present"] is True

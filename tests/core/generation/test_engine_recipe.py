from __future__ import annotations

import hashlib
import json
import re
import shutil
import types
from dataclasses import FrozenInstanceError, replace
from pathlib import Path

import pytest

from astrid.core.generation import entries
from astrid.core.generation import engine_recipe as recipes
from astrid.core.generation.engine_contracts import DataRef, IntegrityError, ModelLockValidationError, RecipeValidationError, UnknownEngine, UnsupportedPlatform, UnsafePathError
from astrid.core.pack.canonical import BundledCatalog, CanonicalPackEntry, CatalogProvenance, ResourceHandle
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


def test_the_linux_platform_holds_the_base_engine_and_the_wan2gp_engine():
    platform = "linux-x86_64-cu130"
    index = recipes.load_recipe_index()
    entries = {(entry.engine, entry.platform): entry for entry in index.entries}
    assert [key for key in entries if key[1] == platform] == [("comfyui", platform), ("wan2gp", platform)]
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
        recipes.load_recipe("wan2gp", "linux-x86_64-cu124")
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


# Declared engine identity and admitted snapshots (Plan 12 W1). A contribution is
# its owner pack and manifest stem together; a bare engine name selects it only
# while one owner declares it, and an admitted snapshot is the only place a
# selection may read.
WAN2GP = "windows-x86_64-cu128"


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _handle(path: Path, pack: Path, kind: str) -> ResourceHandle:
    data = path.read_bytes()
    return ResourceHandle(path.relative_to(pack).as_posix(), pack, path.resolve(), kind, "file", len(data), _sha(data))


def _catalog(root: Path, *owners: str) -> BundledCatalog:
    """An admitted snapshot admitting exactly ``owners``, each at ``<root>/<owner>``."""
    entries_ = []
    for owner in owners:
        pack = root / owner
        resources = tuple(_handle(path, pack, "resource:implementation")
                          for path in sorted(pack.rglob("*")) if path.is_file() and path.name != "pack.yaml")
        entries_.append(CanonicalPackEntry(types.SimpleNamespace(id=owner), CatalogProvenance("installed", owner, pack.resolve()),
                                           _handle(pack / "pack.yaml", pack, "manifest"), resources))
    return BundledCatalog(root, tuple(entries_))


def _wan2gp_workspace(folder: Path) -> Path:
    """A package root holding only the self-contained wan2gp pack (recipe, pins and lock)."""
    shutil.copytree(recipes._ROOT / "packs" / "wan2gp", folder / "packs" / "wan2gp")
    return folder


def _rewritten(pack: Path, mutate) -> None:
    """Rewrite a pack's recipe through ``mutate`` and re-pin its declared digest."""
    recipe_path = pack / "recipe.windows-cu128.json"
    recipe = json.loads(recipe_path.read_text(encoding="utf-8"))
    mutate(recipe)
    recipe_path.write_text(json.dumps(recipe, separators=(",", ":"), ensure_ascii=False), encoding="utf-8")
    declaration = next((pack / "extensions/generation.engine").glob("*.yaml"))
    declared = next(row for row in recipes.parse_recipe_declarations(declaration.read_text(encoding="utf-8"))
                    if row["path"].endswith(recipe_path.name))
    declaration.write_text(declaration.read_text(encoding="utf-8").replace(
        declared["sha256"], _sha(recipe_path.read_bytes())), encoding="utf-8")


def test_a_qualified_engine_selects_its_declaring_contribution_and_the_recipe_keeps_its_name():
    assert recipes.load_recipe("vibecomfy.comfyui", "linux-x86_64-cu130").engine == "comfyui"
    assert recipes.load_recipe("wan2gp.wan2gp", WAN2GP).engine == "wan2gp"
    for selector, message in (("vibecomfy.wan2gp", "engine is not registered in the selected catalog"),
                              ("wan2gp.comfyui", "engine is not registered in the selected catalog"),
                              ("wan2gp..wan2gp", "engine id has invalid syntax"),
                              ("Comfy.UI", "engine id has invalid syntax")):
        with pytest.raises(UnknownEngine) as caught:
            recipes.load_recipe(selector, WAN2GP)
        assert (caught.value.message, caught.value.reason) == (message, message)


def test_an_engine_name_two_owners_declare_is_ambiguous_until_qualified(monkeypatch, tmp_path):
    root = _wan2gp_workspace(tmp_path)
    # A second pack declares the same name for another platform: no duplicate row, but one bare name.
    shutil.copytree(root / "packs/wan2gp", root / "packs/twin")
    twin = root / "packs/twin"
    extra = json.loads((twin / "recipe.windows-cu128.json").read_text(encoding="utf-8"))
    extra["platform"] = "windows-x86_64-cu130"
    (twin / "recipe.windows-cu130.json").write_text(json.dumps(extra), encoding="utf-8")
    (twin / "extensions/generation.engine/wan2gp.yaml").write_text(
        "recipes:\n  - platform: windows-x86_64-cu130\n    path: packs/twin/recipe.windows-cu130.json\n    sha256: "
        + _sha((twin / "recipe.windows-cu130.json").read_bytes()) + "\n", encoding="utf-8")
    monkeypatch.setattr(recipes, "_ROOT", root)
    assert {(row["owner"], row["engine"], row["platform"]) for row in recipes._index_rows()} == {
        ("wan2gp", "wan2gp", WAN2GP), ("wan2gp", "wan2gp", "linux-x86_64-cu130"),
        ("twin", "wan2gp", "windows-x86_64-cu130")}
    # Whatever their platforms, the bare name is refused with the contributions that claim it.
    for refused in (lambda: recipes.load_recipe("wan2gp", WAN2GP), recipes.load_recipe_index):
        with pytest.raises(UnknownEngine, match="more than one contribution: twin.wan2gp, wan2gp.wan2gp") as caught:
            refused()
        assert caught.value.reason == "ambiguous engine name"
    entries.runpod_engines.cache_clear()
    with pytest.raises(UnknownEngine, match="more than one contribution"):
        entries.runpod_engines()
    entries.runpod_engines.cache_clear()
    # The qualified names each resolve exactly one contribution.
    assert recipes.load_recipe("wan2gp.wan2gp", WAN2GP).platform == WAN2GP
    assert recipes.load_recipe("twin.wan2gp", "windows-x86_64-cu130").platform == "windows-x86_64-cu130"
    # An admitted snapshot that admits one owner leaves the other's declaration out entirely.
    admitted = _catalog(root / "packs", "wan2gp")
    assert [entry.platform for entry in recipes.load_recipe_index(registry=admitted).entries] == ["linux-x86_64-cu130", WAN2GP]
    assert recipes.load_recipe("wan2gp", WAN2GP, registry=admitted).platform == WAN2GP


def test_an_admitted_contribution_is_selected_over_a_same_named_bundled_decoy(monkeypatch, tmp_path):
    bundled = _wan2gp_workspace(tmp_path / "bundled")
    installed = tmp_path / "installed"
    shutil.copytree(bundled / "packs/wan2gp", installed / "wan2gp")
    # Only the installed recipe carries the admitted change; the bundled decoy keeps another.
    _rewritten(installed / "wan2gp", lambda recipe: recipe["health"].update(timeout_seconds=99))
    _rewritten(bundled / "packs/wan2gp", lambda recipe: recipe["health"].update(timeout_seconds=7))
    monkeypatch.setattr(recipes, "_ROOT", bundled)
    admitted = _catalog(installed, "wan2gp")
    recipe = recipes.load_recipe("wan2gp", WAN2GP, registry=admitted)
    assert (recipe.engine, recipe.health.timeout_seconds) == ("wan2gp", 99)
    assert [(entry.engine, entry.platform) for entry in recipes.load_recipe_index(registry=admitted).entries] == [("wan2gp", "linux-x86_64-cu130"), ("wan2gp", WAN2GP)]
    # Without an admitted snapshot the bundled declaration is what is selected.
    assert recipes.load_recipe("wan2gp", WAN2GP).health.timeout_seconds == 7


def test_a_selected_recipe_carries_its_declaring_owner_as_identity_not_content(monkeypatch, tmp_path):
    """Plan 12 W1 (a): the declaring owner travels with the selection.

    The recipe keeps its bare ``engine`` name, and the index entry names the pack that
    declares it, so a consumer re-resolves the exact contribution rather than
    re-discovering the engine by bare stem. The owner is identity, never recipe
    content: it does not move the canonical digest.
    """
    bundled = _wan2gp_workspace(tmp_path / "bundled")
    installed = tmp_path / "installed"
    shutil.copytree(bundled / "packs/wan2gp", installed / "wan2gp")
    monkeypatch.setattr(recipes, "_ROOT", bundled)
    admitted = _catalog(installed, "wan2gp")
    recipe = recipes.load_recipe("wan2gp", WAN2GP, registry=admitted)
    assert (recipe.owner, recipe.engine) == ("wan2gp", "wan2gp")
    entry = next(e for e in recipes.load_recipe_index(registry=admitted).entries
                 if (e.engine, e.platform) == (recipe.engine, recipe.platform))
    assert entry.owner == "wan2gp"
    # Identity is outside the serialized recipe, so a different owner is the same digest.
    assert (recipes.serialize_recipe(recipe)
            == recipes.serialize_recipe(replace(recipe, owner="another-pack")))


def test_an_admitted_contribution_never_falls_back_to_a_same_named_bundled_file(monkeypatch, tmp_path):
    bundled = _wan2gp_workspace(tmp_path / "bundled")
    installed = tmp_path / "installed"
    shutil.copytree(bundled / "packs/wan2gp", installed / "wan2gp")
    (installed / "wan2gp/recipe.windows-cu128.json").unlink()  # the bundled file of that name stays valid
    monkeypatch.setattr(recipes, "_ROOT", bundled)
    assert recipes.load_recipe("wan2gp", WAN2GP).engine == "wan2gp"
    with pytest.raises(IntegrityError, match="packaged data is unavailable: packs/wan2gp/recipe.windows-cu128.json") as caught:
        recipes.load_recipe("wan2gp", WAN2GP, registry=_catalog(installed, "wan2gp"))
    assert caught.value.reason == "packaged data is unavailable"


def test_an_engine_whose_owner_is_not_admitted_is_refused(monkeypatch, tmp_path):
    bundled = _wan2gp_workspace(tmp_path / "bundled")
    (tmp_path / "installed/other").mkdir(parents=True)
    (tmp_path / "installed/other/pack.yaml").write_text("id: other\n", encoding="utf-8")
    monkeypatch.setattr(recipes, "_ROOT", bundled)
    admitted = _catalog(tmp_path / "installed", "other")  # wan2gp's owner is not in the snapshot
    assert recipes.load_recipe_index(registry=admitted).entries == ()
    with pytest.raises(UnknownEngine, match="owner the selected catalog does not admit: wan2gp") as caught:
        recipes.load_recipe("wan2gp", WAN2GP, registry=admitted)
    assert caught.value.reason == "engine owner is not admitted"


def test_a_changed_owner_is_refused_before_any_of_its_recipes(monkeypatch, tmp_path):
    root = _wan2gp_workspace(tmp_path)
    monkeypatch.setattr(recipes, "_ROOT", root)
    admitted = _catalog(root / "packs", "wan2gp")
    assert recipes.load_recipe("wan2gp", WAN2GP, registry=admitted).engine == "wan2gp"
    (root / "packs/wan2gp/pack.yaml").write_text("id: wan2gp\n", encoding="utf-8")  # changed after admission
    for refused in (lambda: recipes.load_recipe("wan2gp", WAN2GP, registry=admitted),
                    lambda: recipes.load_recipe_index(registry=admitted)):
        with pytest.raises(IntegrityError, match="packaged data digest mismatch: packs/wan2gp/pack.yaml") as caught:
            refused()
        assert caught.value.reason == "packaged data digest mismatch"


def test_a_digest_substituted_for_a_declared_resource_is_refused(monkeypatch, tmp_path):
    root = _wan2gp_workspace(tmp_path)
    monkeypatch.setattr(recipes, "_ROOT", root)
    packs = root / "packs"
    admitted = _catalog(packs, "wan2gp")
    entry = admitted.entries[0]
    substituted = next(handle for handle in entry.resources if handle.path == "recipe.windows-cu128.json")
    catalog = BundledCatalog(packs, (replace(entry, resources=tuple(
        replace(handle, sha256="0" * 64) if handle is substituted else handle for handle in entry.resources)),))
    with pytest.raises(IntegrityError, match="digest differs from declaration: packs/wan2gp/recipe.windows-cu128.json") as caught:
        recipes.load_recipe("wan2gp", WAN2GP, registry=catalog)
    assert caught.value.reason == "selected pack resource digest differs from declaration"


def test_an_admitted_resource_may_not_escape_its_owner(monkeypatch, tmp_path):
    root = _wan2gp_workspace(tmp_path)
    monkeypatch.setattr(recipes, "_ROOT", root)
    packs, pack = root / "packs", root / "packs/wan2gp"
    entry = _catalog(packs, "wan2gp").entries[0]
    outside = tmp_path / "outside.json"
    outside.write_bytes(b"{}")
    escaped = ResourceHandle("escaped.json", pack, outside.resolve(), "resource:implementation", "file", 2, _sha(b"{}"))
    with pytest.raises(UnsafePathError, match="selected resource escapes its owner: escaped.json"):
        recipes.load_recipe("wan2gp", WAN2GP, registry=BundledCatalog(packs, (replace(entry, resources=(escaped,)),)))
    # A link inside the owner's tree that resolves elsewhere is refused when its bytes are read.
    recipe_path = pack / "recipe.windows-cu128.json"
    moved = tmp_path / "moved-recipe.json"
    shutil.copy(recipe_path, moved)
    recipe_path.unlink()
    recipe_path.symlink_to(moved)
    with pytest.raises(UnsafePathError, match="packaged data path escapes Astrid: packs/wan2gp/" + recipe_path.name) as caught:
        recipes.load_recipe("wan2gp", WAN2GP, registry=BundledCatalog(packs, (replace(entry, resources=entry.resources),)))
    assert caught.value.reason == "packaged data path escapes the package"


def test_an_admitted_engine_declaration_is_read_only_as_a_declared_resource(monkeypatch, tmp_path):
    root = _wan2gp_workspace(tmp_path)
    monkeypatch.setattr(recipes, "_ROOT", root)
    packs, pack = root / "packs", root / "packs/wan2gp"
    entry = _catalog(packs, "wan2gp").entries[0]
    declaration = next((pack / "extensions/generation.engine").glob("*.yaml"))
    key = f"packs/wan2gp/extensions/generation.engine/{declaration.name}"
    # A declaration the admitted snapshot never declared is refused, not read on trust.
    undeclared = replace(entry, resources=tuple(h for h in entry.resources if h.path != declaration.relative_to(pack).as_posix()))
    with pytest.raises(RecipeValidationError, match="engine declaration is not declared by the selected pack catalog: " + key) as caught:
        recipes.load_recipe("wan2gp", WAN2GP, registry=BundledCatalog(packs, (undeclared,)))
    assert caught.value.reason == "resource is not declared by the selected pack catalog"
    # A declaration rewritten after admission is refused at its declared digest.
    declaration.write_text(declaration.read_text(encoding="utf-8") + "\n", encoding="utf-8")
    with pytest.raises(IntegrityError, match="packaged data digest mismatch: " + key) as caught:
        recipes.load_recipe("wan2gp", WAN2GP, registry=BundledCatalog(packs, (entry,)))
    assert caught.value.reason == "packaged data digest mismatch"


def test_a_recipe_whose_pins_are_missing_is_refused(monkeypatch, tmp_path):
    root = _wan2gp_workspace(tmp_path)
    monkeypatch.setattr(recipes, "_ROOT", root)
    (root / "packs/wan2gp/pins.json").unlink()
    with pytest.raises(IntegrityError, match="packaged data is unavailable: packs/wan2gp/pins.json") as caught:
        recipes.load_recipe("wan2gp", WAN2GP)
    assert caught.value.reason == "packaged data is unavailable"


def test_a_cross_pack_recipe_resource_needs_its_own_admitted_owner():
    packs = recipes._ROOT / "packs"
    admitted = _catalog(packs, "vibecomfy", "runpod")
    recipe = recipes.load_recipe("comfyui", "linux-x86_64-cu130", registry=admitted)
    assert (recipe.engine, recipe.start.port) == ("comfyui", 8188)
    # ComfyUI's Linux recipe is owned by runpod, not by the pack that declares the engine.
    only_declarer = _catalog(packs, "vibecomfy")
    with pytest.raises(RecipeValidationError, match="not declared by the selected pack catalog: packs/runpod/recipe.linux-cu130.json") as caught:
        recipes.load_recipe("comfyui", "linux-x86_64-cu130", registry=only_declarer)
    assert caught.value.reason == "resource is not declared by the selected pack catalog"
    with pytest.raises(RecipeValidationError, match="not declared by the selected pack catalog: packs/runpod/recipe.linux-cu130.json"):
        recipes.load_recipe_index(registry=only_declarer)


def test_read_ref_verifies_digest_and_refuses_links_and_escapes(monkeypatch, tmp_path):
    monkeypatch.setattr(recipes, "_ROOT", tmp_path)
    pack = tmp_path / "packs/o"
    pack.mkdir(parents=True)
    data = pack / "r.json"
    data.write_bytes(b"{}")
    ref = DataRef("packs/o/r.json", _sha(b"{}"))
    assert recipes._read_ref(ref) == (data.resolve(), b"{}")
    with pytest.raises(IntegrityError, match="packaged data digest mismatch: packs/o/r.json"):
        recipes._read_ref(DataRef("packs/o/r.json", "0" * 64))
    with pytest.raises(IntegrityError, match="packaged data is unavailable: packs/o/missing.json"):
        recipes._read_ref(DataRef("packs/o/missing.json", _sha(b"{}")))
    with pytest.raises(UnsafePathError):
        recipes._resolve_ref({"path": "packs/o/../r.json", "sha256": _sha(b"{}")}, "ref")
    outside = tmp_path / "outside.json"
    outside.write_bytes(b"{}")
    data.unlink()
    data.symlink_to(outside)
    with pytest.raises(UnsafePathError, match="packaged data path escapes Astrid: packs/o/r.json"):
        recipes._read_ref(ref)


def test_admitted_qualified_selection_survives_planning_helper_and_service(tmp_path):
    import socket
    import time
    from astrid.core.generation import engine_runner as runner
    from astrid.core.generation.engine_execution import create_local_backend

    packs = tmp_path / "installed"
    for owner in ("vibecomfy", "runpod"):
        shutil.copytree(recipes._ROOT / "packs" / owner, packs / owner)
    declaration = packs / "vibecomfy/extensions/generation.engine/comfyui.yaml"
    path = packs / "runpod/recipe.linux-cu130.json"
    original = _sha(path.read_bytes())
    data = json.loads(path.read_bytes())
    data["health"]["timeout_seconds"] = 99
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        data["start"]["port"] = sock.getsockname()[1]
    path.write_text(json.dumps(data), encoding="utf-8")
    declaration.write_text(declaration.read_text().replace(original, _sha(path.read_bytes())))
    twin = packs / "twin"
    shutil.copytree(declaration.parent, twin / "extensions/generation.engine")
    (twin / "pack.yaml").write_text("id: twin\n")
    catalog = _catalog(packs, "vibecomfy", "runpod", "twin")
    platform, engine = "linux-x86_64-cu130", "vibecomfy.comfyui"
    with pytest.raises(UnknownEngine, match="more than one contribution"):
        recipes.load_recipe("comfyui", platform, registry=catalog)
    recipe, _ = recipes.load_recipe_selection(engine, platform, registry=catalog)
    root = tmp_path / "engine"
    root.mkdir()
    plan = runner.plan_install(recipe, root=str(root), placement="local")
    assert plan.recipe_sha256 == recipes.recipe_digest(recipe)
    manifest = runner.helper_manifest(recipe)
    assert manifest["packs/runpod/recipe.linux-cu130.json"] == _sha(path.read_bytes())
    assert "packs/twin/extensions/generation.engine/comfyui.yaml" not in manifest
    deadline = time.monotonic() + 30
    context, adapter = create_local_backend(engine=engine, platform=platform, root=str(root),
                                            placement="local", deadline=deadline, registry=catalog)
    run = runner._Runner(plan, context, adapter, deadline)
    assert run.recipe.health.timeout_seconds == 99
    try:
        assert run.helper("identity") == {"helper_sha256": runner._sha(manifest)}
        assert run.service("probe", launch=run.launch_spec())["state"] == "absent"
        (packs / "runpod/pack.yaml").write_text("id: changed\n")
        with pytest.raises(IntegrityError, match="packaged data digest mismatch"):
            runner.plan_install(recipe, root=str(root), placement="local")
        with pytest.raises(IntegrityError):
            run.helper("identity")
    finally:
        context.service_client.stop_owned(deadline=time.monotonic() + 10)

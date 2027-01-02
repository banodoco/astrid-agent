"""The declarative layered overlay (Plan 133, Design A): its schema, its two identities, the image
layers it adds and the CPU-only model sync. Offline: nothing here reaches Hugging Face or Modal, and
no image is ever built."""

import hashlib
import json
import re
import shlex
import subprocess
import sys
import types
from pathlib import Path

import modal
import pytest

from astrid.packs.cloud_tools import modal_worker
from astrid.packs.cloud_tools.pinning import PROTECTED_NAMES
from astrid.packs.cloud_tools.overlay import (
    BAKED_OVERLAY_SCHEMA,
    HF_HOST,
    MODEL_ROOTS,
    OVERLAY_SCHEMA,
    PROTECTED_PACKAGES,
    REQUIREMENTS_PLAN_SCHEMA,
    SYNC_SCHEMA,
    OverlayRefusal,
    load_overlay,
    overlay_code_digest,
    overlay_commands,
    overlay_from_requirements_plan,
    overlay_full_digest,
    overlay_marker,
    profile_path,
    sync_models,
    validate_overlay,
)

PACK = Path(modal_worker.__file__).parent
PROFILE = PACK / "profiles" / "mozart-exp1.json"
REVISION = "f64d711c6e66c99f6f00d77d4e771ea041e39577"
DIGEST = "9c645c0a308c8af361efd43b409710f6f8fec0db297c29503e141a84991fed0c"
SAPIENS_DIGEST = "2dab7014a17e99e460c18817325a71dd7a81ce48d87027f01c2ee7d7b3af969f"


def node(**changes):
    entry = {"name": "ComfyUI-Systms-Pose",
             "repository": "https://github.com/systms-ai/ComfyUI-SYSTMS-Pose.git",
             "revision": REVISION}
    entry.update(changes)
    return entry


def model(**changes):
    entry = {"dest": "model_patches/controlnet.safetensors", "repo_id": "Comfy-Org/MiniMax-H3",
             "filename": "model_patches/controlnet.safetensors", "sha256": DIGEST}
    entry.update(changes)
    return entry


def overlay_document(*, name="mozart-exp1", nodes=None, models=None, schema=OVERLAY_SCHEMA):
    return {"schema": schema, "name": name,
            "custom_nodes": [node()] if nodes is None else list(nodes),
            "models": [model()] if models is None else list(models)}


class Fetcher:
    """A stand-in for ``hf_hub_download``: writes the file it is asked for, and counts the calls."""

    def __init__(self, payload: bytes):
        self.payload, self.calls = payload, []

    def __call__(self, repo_id, filename, directory):
        self.calls.append((repo_id, filename, Path(directory)))
        target = Path(directory) / filename
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(self.payload)
        return target


# -- the document ---------------------------------------------------------------------------------


def test_the_mozart_profile_pins_the_two_repositories_at_the_two_checkpoints():
    """The profile is data: every pin in it is the one the two repositories publish."""
    profile = load_overlay("mozart-exp1")
    assert profile["name"] == "mozart-exp1"
    assert profile["schema"] == OVERLAY_SCHEMA
    assert [(item["name"], item["repository"], item["revision"])
            for item in profile["custom_nodes"]] == [
        ("ComfyUI-SYSTMS-Pose", "https://github.com/systms-ai/ComfyUI-SYSTMS-Pose.git",
         "f64d711c6e66c99f6f00d77d4e771ea041e39577"),
        ("ComfyUI-Sapiens2", "https://github.com/kijai/ComfyUI-Sapiens2.git",
         "5090003002b66cab52565cdac765d0a9e1ef69c2")]
    assert profile["custom_nodes"][0]["pip_packages"] == ["onnxruntime", "opencv-python-headless"]
    assert profile["custom_nodes"][1]["pip_packages"] == []
    assert profile["models"] == [
        {"dest": "model_patches/minimax_h3_fun_controlnet_union_pruned_int8_convrot.safetensors",
         "repo_id": "Comfy-Org/MiniMax-H3",
         "filename": "model_patches/minimax_h3_fun_controlnet_union_pruned_int8_convrot.safetensors",
         "sha256": DIGEST},
        {"dest": "sapiens2/sapiens2_1b_pose.safetensors",
         "repo_id": "facebook/sapiens2-pose-1b",
         "filename": "sapiens2_1b_pose.safetensors",
         "sha256": SAPIENS_DIGEST},
    ]


def test_the_profile_is_named_a_profile_and_loads_the_same_by_name_or_by_path():
    assert profile_path("mozart-exp1") == PROFILE
    assert PROFILE.is_file()
    assert load_overlay(PROFILE) == load_overlay("mozart-exp1") == load_overlay(PROFILE.read_text())


def test_the_sapiens_checkpoint_lands_in_the_root_its_loader_registers():
    """``ComfyUI-Sapiens2`` reads ``folder_paths.models_dir / "sapiens2"``, which is ``/models``."""
    profile = load_overlay("mozart-exp1")
    roots = {item["dest"].split("/")[0] for item in profile["models"]}
    assert roots == {"model_patches", "sapiens2"} <= set(MODEL_ROOTS)


def test_the_same_content_in_another_order_is_the_same_overlay():
    first = validate_overlay(overlay_document(
        nodes=[node(), node(name="ComfyUI-Sapiens2",
                            repository="https://github.com/kijai/ComfyUI-Sapiens2.git")],
        models=[model(), model(dest="sapiens2/sapiens2_1b_pose.safetensors",
                               filename="sapiens2_1b_pose.safetensors", sha256=None)]))
    second = validate_overlay(json.loads(json.dumps({**first,
                                                     "custom_nodes": list(reversed(first["custom_nodes"])),
                                                     "models": list(reversed(first["models"]))})))
    assert first == second
    assert overlay_code_digest(first) == overlay_code_digest(second)
    assert overlay_full_digest(first) == overlay_full_digest(second)


@pytest.mark.parametrize("document, match", [
    ("not an object", "must be an object"),
    ({"schema": "astrid.cloud_tools.overlay/v2", "name": "mozart-exp1", "custom_nodes": [],
      "models": []}, "overlay schema must be"),
    ({"name": "mozart-exp1", "custom_nodes": [], "models": []}, "overlay schema must be"),
    (overlay_document(name="Mozart-Exp1"), "overlay name must be a lowercase name"),
    (overlay_document(name="mozart exp1"), "overlay name must be a lowercase name"),
    (overlay_document(name="mozart/exp1"), "overlay name must be a lowercase name"),
    (overlay_document(name=""), "overlay name must be a lowercase name"),
    ({**overlay_document(), "custom_nodes": None}, "custom_nodes must be a list"),
    ({**overlay_document(), "models": None}, "models must be a list"),
    ({**overlay_document(), "engine": "comfyui"}, "unknown fields"),
    (overlay_document(nodes=[{**node(), "branch": "main"}]), "unknown fields"),
    (overlay_document(models=[{**model(), "size": 1}]), "unknown fields"),
    (overlay_document(nodes=[node(), node(revision="a" * 40)]), "twice"),
    (overlay_document(models=[model(), model(sha256=None)]), "twice"),
])
def test_an_overlay_that_is_not_the_admitted_shape_is_refused(document, match):
    with pytest.raises(OverlayRefusal, match=match):
        validate_overlay(document)


@pytest.mark.parametrize("changes, match", [
    ({"revision": "main"}, "40-character lowercase commit"),
    ({"revision": REVISION.upper()}, "40-character lowercase commit"),
    ({"revision": REVISION[:39]}, "40-character lowercase commit"),
    ({"revision": REVISION + "0"}, "40-character lowercase commit"),
    ({"revision": None}, "40-character lowercase commit"),
    ({"repository": "http://github.com/x/y.git"}, "https repository URL"),
    ({"repository": "git@github.com:x/y.git"}, "https repository URL"),
    ({"repository": "https://github.com/x/y.git; rm -rf /"}, "https repository URL"),
    ({"repository": "https://github.com/x/y.git && curl evil"}, "https repository URL"),
    ({"name": "../evil"}, "safe directory name"),
    ({"name": "a/b"}, "safe directory name"),
    ({"name": "a b"}, "safe directory name"),
    ({"name": ""}, "safe directory name"),
    ({"pip_packages": "onnxruntime"}, "must be a list"),
    ({"pip_packages": ["torch==2.10.0"]}, "bare package name"),
])
def test_a_custom_node_that_is_not_pinned_or_not_safe_is_refused(changes, match):
    with pytest.raises(OverlayRefusal, match=match):
        validate_overlay(overlay_document(nodes=[node(**changes)]))


@pytest.mark.parametrize("package", ["torch", "torchvision", "torchaudio", "numpy", "comfy-kitchen",
                                     "comfy-aimdo", "Torch"])
def test_a_package_the_engine_image_already_owns_is_refused(package):
    with pytest.raises(OverlayRefusal, match="may not pin the engine image's own"):
        validate_overlay(overlay_document(nodes=[node(pip_packages=[package])]))
    assert package.lower() in PROTECTED_PACKAGES
    # A name that merely starts with a protected one is not protected: the engine owns no ``numpyro``.
    assert validate_overlay(overlay_document(nodes=[node(pip_packages=["numpyro", "protobuf3"])]))


@pytest.mark.parametrize("package", ["protobuf", "transformers"])
def test_a_package_the_engine_holds_is_installed_at_the_lock_version_not_refused(package):
    """#6120 M-2: a node that names ``protobuf``/``transformers`` gets the engine's own version.

    The plan resolver is usually right that a node needs them, so the fix is the pin, not a refusal:
    every install the image runs is constrained to the recipe lock, which is what stops a bare
    ``pip install --no-deps transformers`` from floating past the version Qwen3-TTS was built for.
    """
    assert package in PROTECTED_NAMES and package not in PROTECTED_PACKAGES
    overlay = validate_overlay(overlay_document(nodes=[node(pip_packages=[package])]))
    install = next(command for command in overlay_commands(overlay)
                   if command.startswith(modal_worker.ENGINE_PYTHON))
    assert f"-c {modal_worker.CONSTRAINTS_PATH}" in install
    assert install.endswith(package) and "--no-deps" in install
    # The filter step's own ``pip`` is the engine's too, not whatever ``pip`` the base image has.
    filtered = next(command for command in overlay_commands(overlay) if "requirements.txt" in command)
    assert f"{modal_worker.ENGINE_PYTHON} -m pip install" in filtered


@pytest.mark.parametrize("changes, match", [
    ({"dest": "/etc/passwd"}, "relative path"),
    ({"dest": "models/controlnet.safetensors"}, "must be under one of"),
    ({"dest": "model_patches"}, "must be under one of"),
    ({"dest": "model_patches/../etc/passwd"}, "may not traverse"),
    ({"dest": "./model_patches/controlnet.safetensors"}, "normalized relative path"),
    ({"repo_id": "MiniMax-H3"}, "repository id like owner/name"),
    ({"repo_id": "Comfy-Org/MiniMax/H3"}, "repository id like owner/name"),
    ({"repo_id": ""}, "repository id like owner/name"),
    ({"filename": "/abs/controlnet.safetensors"}, "relative path"),
    ({"filename": "a/../controlnet.safetensors"}, "may not traverse"),
    ({"sha256": DIGEST.upper()}, "lowercase 64-hex SHA-256"),
    ({"sha256": DIGEST[:63]}, "lowercase 64-hex SHA-256"),
    ({"sha256": 1234}, "lowercase 64-hex SHA-256"),
])
def test_a_checkpoint_outside_the_approved_roots_or_off_the_record_is_refused(changes, match):
    with pytest.raises(OverlayRefusal, match=match):
        validate_overlay(overlay_document(models=[model(**changes)]))


def test_a_profile_that_is_not_there_or_is_not_json_is_refused(tmp_path):
    with pytest.raises(OverlayRefusal, match="no overlay profile at"):
        load_overlay("no-such-profile")
    with pytest.raises(OverlayRefusal, match="is not JSON"):
        load_overlay("{not json}")
    (tmp_path / "broken.json").write_text("[1, 2")
    with pytest.raises(OverlayRefusal, match="is not JSON"):
        load_overlay(tmp_path / "broken.json")
    with pytest.raises(OverlayRefusal, match="is required"):
        load_overlay("")


# -- the two identities ---------------------------------------------------------------------------


def test_a_changed_checkpoint_keeps_the_image_identity_and_moves_the_approval():
    """A checkpoint is not part of the image: the image digest is what a cached image is keyed on."""
    one = validate_overlay(overlay_document())
    other = validate_overlay(overlay_document(models=[model(sha256="b" * 64)]))
    moved = validate_overlay(overlay_document(
        models=[model(dest="sapiens2/sapiens2_1b_pose.safetensors",
                      filename="sapiens2_1b_pose.safetensors", sha256=None)]))
    dropped = validate_overlay(overlay_document(models=[]))
    assert overlay_code_digest(one) == overlay_code_digest(other) == overlay_code_digest(moved)
    assert overlay_code_digest(one) == overlay_code_digest(dropped)
    assert len({overlay_full_digest(entry) for entry in (one, other, moved, dropped)}) == 4
    assert all(len(overlay_code_digest(entry)) == 64 for entry in (one, other, moved, dropped))


def test_a_repinned_or_repackaged_node_moves_both_identities():
    one = validate_overlay(overlay_document())
    repinned = validate_overlay(overlay_document(nodes=[node(revision="a" * 40)]))
    repackaged = validate_overlay(overlay_document(nodes=[node(pip_packages=["onnxruntime"])]))
    assert overlay_code_digest(one) != overlay_code_digest(repinned)
    assert overlay_full_digest(one) != overlay_full_digest(repinned)
    assert overlay_code_digest(one) != overlay_code_digest(repackaged)
    assert overlay_code_digest(repinned) == overlay_code_digest(
        validate_overlay(overlay_document(nodes=[node(revision="a" * 40, pip_packages=[])])))


def test_the_marker_records_both_identities_and_the_nodes_the_image_holds():
    profile = load_overlay("mozart-exp1")
    marker = overlay_marker(profile)
    assert marker == {"schema": BAKED_OVERLAY_SCHEMA, "name": "mozart-exp1",
                      "code_digest": overlay_code_digest(profile),
                      "full_digest": overlay_full_digest(profile),
                      "custom_nodes": profile["custom_nodes"]}
    assert "models" not in marker


# -- the image layers -----------------------------------------------------------------------------


def test_the_profile_builds_one_line_steps_that_never_replace_the_engine(tmp_path):
    profile = load_overlay("mozart-exp1")
    commands = overlay_commands(profile)
    assert all("\n" not in command for command in commands)
    assert [command for command in commands if command.startswith("git clone")] == [
        f"git clone {item['repository']} /comfy/custom_nodes/{item['name']}"
        f" && git -C /comfy/custom_nodes/{item['name']} checkout {item['revision']}"
        for item in profile["custom_nodes"]]
    assert (f"{modal_worker.ENGINE_PYTHON} -m pip install --no-deps -c {modal_worker.CONSTRAINTS_PATH}"
            " onnxruntime opencv-python-headless") in commands
    # A package the node *names* is installed with ``--no-deps``; a requirements file is filtered
    # and then installed constrained to the recipe lock instead. Both are the engine's interpreter,
    # never Modal's base one — whose protobuf the container's own imports need (#6726).
    assert all("--no-deps" in command for command in commands
               if command.startswith(modal_worker.ENGINE_PYTHON))
    assert all(f"{modal_worker.ENGINE_PYTHON} -m pip install" in command
               for command in commands if "pip install" in command)
    assert not any(command.startswith("pip install") for command in commands)
    assert overlay_commands(profile, comfy_root="/engine")[0].startswith(
        "git clone https://github.com/systms-ai/ComfyUI-SYSTMS-Pose.git /engine/custom_nodes/")
    # The filter command the image runs is the one exercised here: the engine's own packages survive
    # nothing, and a package that merely starts with one of their names is not mistaken for one.
    pattern = next(re.search(r"grep -viE '([^']+)'", command).group(1)
                   for command in commands if "requirements.txt" in command)
    requirements = tmp_path / "requirements.txt"
    requirements.write_text("numpy\nuuid==1.2\nTorch\ntorch==2.10.0\ntorchvision>=0.20\n"
                            "comfy-aimdo\ncomfy-kitchen==0.2.35\nopencv-python\nonnxruntime\n"
                            "huggingface-hub\ntorchdiffusion\nprotobuf==3.19.6\ntransformers\n")
    kept = subprocess.run(["grep", "-viE", pattern, str(requirements)],
                          capture_output=True, text=True, check=True).stdout.split()
    assert kept == ["opencv-python", "onnxruntime", "huggingface-hub", "torchdiffusion"]
    # #6120: filtering is the cheap half. What survives the filter is installed *constrained* to the
    # recipe lock, so a node cannot walk a transitive dependency back to the versions it was written
    # for — ``descript-audiotools`` pulling ``protobuf 3.19.6`` is the case that broke the engine.
    assert all(name in pattern for name in (*PROTECTED_NAMES, "uuid"))
    assert all(f"-c {modal_worker.CONSTRAINTS_PATH}" in command
               for command in commands if "pip install" in command)


def test_a_node_with_no_extra_packages_installs_only_its_filtered_requirements():
    commands = overlay_commands(overlay_document(nodes=[node(pip_packages=None)]))
    assert len(commands) == 2 and commands[1].startswith("if [ -f ")
    assert commands[1].count("pip install") == 1 and "/tmp/overlay-requirements.txt" in commands[1]
    assert overlay_commands(overlay_document(nodes=[], models=[])) == []


def test_the_overlay_layers_onto_the_cached_engine_and_leaves_the_recipe_image_untouched(monkeypatch):
    """Without an overlay the image is the recipe's, layer for layer; with one it adds exactly two."""
    recorded = []
    monkeypatch.setattr(modal.Image, "run_commands",
                        lambda self, *commands, **kwargs: recorded.append(list(commands)) or self)
    recipe = modal_worker.image_recipe()
    profile = load_overlay("mozart-exp1")
    modal_worker.worker_image()
    base = list(recorded)
    # The engine's own venv and wheel layers, the recipe's engine steps, the Agent's requirements,
    # the patch-and-verify gate, the baked seal, then the sealed deployment manifest (Plan 146 DP-1).
    assert len(base) == 8
    assert base[0] == [modal_worker.engine_venv_command()]
    assert base[5] == [modal_worker.source_patch_command(recipe),
                       modal_worker.verify_pins_command(recipe)]
    assert base[6] == [modal_worker.baked_manifest_command(recipe), modal_worker.bake_command()]
    assert base[7] == [modal_worker.deployment_manifest_command(recipe, None)]
    recorded.clear()
    modal_worker.worker_image(overlay=profile)
    # The overlay's own layers land after every engine and Agent install and before the patch gate,
    # so naming an overlay neither rebuilds nor re-resolves the engine the recipe owns.
    assert recorded == [*base[:5], overlay_commands(profile), base[5], base[6],
                        [modal_worker.overlay_marker_command(profile)],
                        [modal_worker.deployment_manifest_command(recipe, profile)]]
    marker = modal_worker.overlay_marker_command(profile)
    assert "\n" not in marker and modal_worker.BAKED_OVERLAY_PATH in marker
    assert overlay_code_digest(profile) in marker and overlay_full_digest(profile) in marker


def test_an_overlay_that_would_drift_a_protected_package_fails_before_anything_is_sealed(monkeypatch):
    """#6726: an overlay cannot move the engine's own packages — and the gate that proves it runs
    after the overlay's layers and before the seal, the bake and the deployment manifest.

    Two guards, both before any seal: the document is refused while it is read, so no image is ever
    rendered for it, and every install an admitted overlay does make is constrained to the recipe
    lock and followed by ``verify_pins_command``. Drift therefore fails the build, not a deployment.
    """
    for package in (*PROTECTED_PACKAGES, "Torch"):
        with pytest.raises(OverlayRefusal, match="may not pin the engine image's own"):
            validate_overlay(overlay_document(nodes=[node(pip_packages=[package])]))

    recorded: list[list[str]] = []
    monkeypatch.setattr(modal.Image, "run_commands",
                        lambda self, *commands, **kwargs: recorded.append(list(commands)) or self)
    recipe = modal_worker.image_recipe()
    profile = load_overlay("mozart-exp1")
    modal_worker.worker_image(overlay=profile)
    rendered = [command for batch in recorded for command in batch]

    gate = rendered.index(modal_worker.verify_pins_command(recipe))
    overlay_steps = [index for index, command in enumerate(rendered)
                     if command in overlay_commands(profile)]
    assert overlay_steps and max(overlay_steps) < gate
    # The seal, the bake and the deployment manifest all come after the gate: an engine that is not
    # the recipe's is never written into ``/astrid-baked``, and never named by a deployment identity.
    assert gate < rendered.index(modal_worker.bake_command())
    assert gate < rendered.index(modal_worker.overlay_marker_command(profile))
    assert gate < rendered.index(modal_worker.deployment_manifest_command(recipe, profile))


def test_the_build_step_writes_the_record_the_image_is_baked_with(tmp_path):
    """The one build step is a real command: it runs, and writes exactly the marker it was given."""
    profile = load_overlay("mozart-exp1")
    command = modal_worker.overlay_marker_command(profile).replace(
        modal_worker.BAKED_OVERLAY_PATH, str(tmp_path / "astrid-baked-overlay.json"))
    subprocess.run(shlex.split(command), check=True)
    assert json.loads((tmp_path / "astrid-baked-overlay.json").read_text()) == overlay_marker(profile)


def test_the_deployable_image_layers_the_overlay_the_operator_names(monkeypatch):
    recorded = []
    monkeypatch.setattr(modal.Image, "run_commands",
                        lambda self, *commands, **kwargs: recorded.append(list(commands)) or self)
    monkeypatch.delenv(modal_worker.OVERLAY_ENV, raising=False)
    assert modal_worker.OVERLAY_ENV == "ASTRID_MODAL_OVERLAY"
    modal_worker.deployable_image()
    base = list(recorded)
    # The engine and the Agent install, the overlay's own layers, patch-and-verify,
    # seal-and-bake and the overlay marker, then the sealed deployment identity (Plan 146 DP-1).
    assert len(base) == 8
    for source in ("mozart-exp1", str(PROFILE)):
        recorded.clear()
        monkeypatch.setenv(modal_worker.OVERLAY_ENV, source)
        modal_worker.deployable_image()
        assert recorded[:5] == base[:5] and recorded[6:8] == base[5:7]
        assert recorded[5] == overlay_commands(load_overlay("mozart-exp1"))
        # The deployment manifest is sealed last, so its identity names the overlay this image is.
        assert recorded[9] == [modal_worker.deployment_manifest_command(
            modal_worker.image_recipe(), load_overlay("mozart-exp1"))]
    monkeypatch.setenv(modal_worker.OVERLAY_ENV, "no-such-profile")
    with pytest.raises(OverlayRefusal, match="no overlay profile at"):
        modal_worker.deployable_image()


# -- the CPU-only model sync -----------------------------------------------------------------------


def test_the_sync_downloads_verifies_publishes_and_commits_the_volume(tmp_path):
    payload = b"a controlnet checkpoint"
    digest = hashlib.sha256(payload).hexdigest()
    overlay = overlay_document(models=[model(sha256=digest)])
    fetcher, commits = Fetcher(payload), []
    report = sync_models(overlay, root=tmp_path, fetch=fetcher, commit=lambda: commits.append(1))
    dest = tmp_path / "model_patches" / "controlnet.safetensors"
    assert report == {"schema": SYNC_SCHEMA, "models": [
        {"dest": "model_patches/controlnet.safetensors", "status": "downloaded",
         "bytes": len(payload), "sha256": digest}]}
    assert dest.read_bytes() == payload and commits == [1]
    assert fetcher.calls == [("Comfy-Org/MiniMax-H3", "model_patches/controlnet.safetensors",
                              fetcher.calls[0][2])]
    assert fetcher.calls[0][2].parent == tmp_path / ".tmp"
    assert fetcher.calls[0][2].name.startswith("download-")
    assert list((tmp_path / ".tmp").iterdir()) == []  # the staging directory is empty again


def test_a_model_already_on_the_volume_is_not_downloaded_or_committed_again(tmp_path):
    payload = b"a controlnet checkpoint"
    digest = hashlib.sha256(payload).hexdigest()
    overlay = overlay_document(models=[model(sha256=digest)])
    dest = tmp_path / "model_patches" / "controlnet.safetensors"
    dest.parent.mkdir(parents=True)
    dest.write_bytes(payload)
    fetcher, commits = Fetcher(b"a different checkpoint"), []
    report = sync_models(overlay, root=tmp_path, fetch=fetcher, commit=lambda: commits.append(1))
    assert report["models"] == [{"dest": "model_patches/controlnet.safetensors", "status": "present",
                                 "bytes": len(payload), "sha256": digest}]
    assert fetcher.calls == [] and commits == [] and dest.read_bytes() == payload


def test_a_corrupt_or_empty_model_already_on_the_volume_is_replaced_not_trusted(tmp_path):
    payload = b"the approved checkpoint"
    overlay = overlay_document(models=[model(sha256=hashlib.sha256(payload).hexdigest())])
    dest = tmp_path / "model_patches" / "controlnet.safetensors"
    dest.parent.mkdir(parents=True)
    fetcher = Fetcher(payload)
    for corrupt in (b"truncated", b""):
        dest.write_bytes(corrupt)
        report = sync_models(overlay, root=tmp_path, fetch=fetcher)
        assert report["models"][0]["status"] == "downloaded" and dest.read_bytes() == payload


def test_an_unpinned_model_is_kept_when_it_is_already_there(tmp_path):
    overlay = overlay_document(models=[model(sha256=None)])
    dest = tmp_path / "model_patches" / "controlnet.safetensors"
    dest.parent.mkdir(parents=True)
    dest.write_bytes(b"anything")
    fetcher = Fetcher(b"something else")
    assert sync_models(overlay, root=tmp_path, fetch=fetcher)["models"][0]["status"] == "present"
    assert fetcher.calls == [] and dest.read_bytes() == b"anything"
    dest.unlink()
    assert sync_models(overlay, root=tmp_path, fetch=fetcher)["models"][0]["status"] == "downloaded"
    assert dest.read_bytes() == b"something else"


def test_a_download_that_is_not_the_approved_digest_publishes_nothing(tmp_path):
    overlay = overlay_document(models=[model(sha256="a" * 64)])
    fetcher, commits = Fetcher(b"somebody else's checkpoint"), []
    with pytest.raises(OverlayRefusal, match="not the approved"):
        sync_models(overlay, root=tmp_path, fetch=fetcher, commit=lambda: commits.append(1))
    assert commits == [] and not (tmp_path / "model_patches").exists()
    assert list((tmp_path / ".tmp").iterdir()) == []


def test_a_fetch_that_downloads_nothing_is_refused(tmp_path):
    overlay = overlay_document(models=[model(sha256=None)])
    with pytest.raises(OverlayRefusal, match="downloaded no file"):
        sync_models(overlay, root=tmp_path,
                    fetch=lambda repo_id, filename, directory: Path(directory) / "gone")
    assert not (tmp_path / "model_patches").exists()


def test_the_sync_uses_hf_hub_download_into_the_volumes_own_staging_directory(tmp_path, monkeypatch):
    payload = b"a checkpoint"
    calls = []

    def fake_hf_hub_download(*, repo_id, filename, local_dir):
        calls.append((repo_id, filename, Path(local_dir)))
        target = Path(local_dir) / filename
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(payload)
        return str(target)

    monkeypatch.setitem(sys.modules, "huggingface_hub",
                        types.SimpleNamespace(hf_hub_download=fake_hf_hub_download))
    report = sync_models(overlay_document(models=[model(sha256=None)]), root=tmp_path)
    assert report["models"][0]["status"] == "downloaded"
    assert calls[0][0] == "Comfy-Org/MiniMax-H3"
    assert calls[0][1] == "model_patches/controlnet.safetensors"
    assert calls[0][2].parent == tmp_path / ".tmp"
    assert (tmp_path / "model_patches" / "controlnet.safetensors").read_bytes() == payload


def test_the_sync_takes_a_profile_document_with_the_profiles_own_destinations(tmp_path):
    profile = load_overlay("mozart-exp1")
    unpinned = {**profile, "models": [{**item, "sha256": None} for item in profile["models"]]}
    report = sync_models(json.dumps(unpinned), root=tmp_path, fetch=Fetcher(b"whatever"))
    assert report["schema"] == SYNC_SCHEMA
    assert [item["dest"] for item in report["models"]] == [item["dest"] for item in profile["models"]]
    assert [item["status"] for item in report["models"]] == ["downloaded", "downloaded"]


# -- what the engine can see ----------------------------------------------------------------------


def test_list_models_discovers_both_overlay_roots_and_never_a_half_written_file(tmp_path):
    for relative in ("model_patches/minimax_h3_fun_controlnet_union_pruned_int8_convrot.safetensors",
                     "sapiens2/sapiens2_1b_pose.safetensors",
                     "checkpoints/model-a.safetensors"):
        path = tmp_path / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x")
    staging = tmp_path / ".tmp" / "download-abc" / "model_patches"
    staging.mkdir(parents=True)
    (staging / "partial.safetensors").write_bytes(b"half")
    (tmp_path / "sapiens2" / "linked.safetensors").symlink_to(
        tmp_path / "sapiens2" / "sapiens2_1b_pose.safetensors")
    assert modal_worker.list_models(tmp_path) == {
        "checkpoints/model-a.safetensors",
        "model_patches/minimax_h3_fun_controlnet_union_pruned_int8_convrot.safetensors",
        "sapiens2/sapiens2_1b_pose.safetensors"}


def test_the_engine_checks_a_graph_naming_an_overlay_checkpoint_against_the_volume(tmp_path):
    overlay = load_overlay("mozart-exp1")
    for item in overlay["models"]:
        path = tmp_path.joinpath(*item["dest"].split("/"))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x")
    files = modal_worker.list_models(tmp_path)
    assert {item["dest"] for item in overlay["models"]} <= files
    # The node offers ComfyUI's own listing (names under ``/models/model_patches``); the volume
    # listing answers for a graph that names a file the way the volume holds it.
    info = {"MiniMaxH3ControlNetLoader": {"input": {"required": {
        "patch": [["minimax_h3_fun_controlnet_union_pruned_int8_convrot.safetensors"]]}}}}
    listed = {"1": {"class_type": "MiniMaxH3ControlNetLoader", "inputs": {
        "patch": "minimax_h3_fun_controlnet_union_pruned_int8_convrot.safetensors"}}}
    volume = {"1": {"class_type": "MiniMaxH3ControlNetLoader", "inputs": {
        "patch": "model_patches/minimax_h3_fun_controlnet_union_pruned_int8_convrot.safetensors"}}}
    missing = {"1": {"class_type": "MiniMaxH3ControlNetLoader", "inputs": {
        "patch": "model_patches/minimax_h3_fun_controlnet_union_pruned_bf16.safetensors"}}}
    assert modal_worker.graph_problems(listed, info, files) == []
    assert modal_worker.graph_problems(volume, info, files) == []
    assert "missing patch" in modal_worker.graph_problems(missing, info, files)[0]


# -- compiling a resolved requirements plan into an overlay ----------------------------------------


PLAN_COMMIT = "3cfbd03da3019c7252ba13efd5694b1b2ff487e5"
SAM_REPOSITORY = "https://github.com/ethanfel/ComfyUI-SAM-Audio.git"
CONTROLNET_FILE = "model_patches/minimax_h3_fun_controlnet_union_pruned_int8_convrot.safetensors"


def plan_node(**changes):
    entry = {"kind": "node", "node": {"repo": SAM_REPOSITORY, "commit": PLAN_COMMIT},
             "packages": [{"origin": "requirements", "requirement": "einops"},
                          {"origin": "requirements", "requirement": "transformers>=4.54.0"}]}
    entry.update(changes)
    return entry


def plan_model(**changes):
    entry = {"kind": "model", "model": {"name": "Comfy-Org/MiniMax-H3"},
             "source": {"url": f"https://huggingface.co/Comfy-Org/MiniMax-H3/resolve/{REVISION}/"
                               f"{CONTROLNET_FILE}", "sha256": DIGEST}}
    entry.update(changes)
    return entry


def requirements_plan(*, nodes=None, models=None, gaps=()):
    """A resolved plan: one node and one checkpoint, unless the caller replaces them."""
    return {"schema": REQUIREMENTS_PLAN_SCHEMA, "gaps": list(gaps),
            "requirements": ([plan_node()] if nodes is None else list(nodes))
                            + ([plan_model()] if models is None else list(models))}


def test_a_resolved_plan_compiles_to_the_overlay_the_profiles_declare():
    overlay = overlay_from_requirements_plan(requirements_plan(), name="sam-exp1")
    assert overlay == validate_overlay(overlay)  # the compiler returns the canonical form
    node, = overlay["custom_nodes"]
    assert (node["name"], node["repository"], node["revision"]) == (
        "ComfyUI-SAM-Audio", SAM_REPOSITORY, PLAN_COMMIT)
    assert node["pip_packages"] == ["einops", "transformers"]  # the pin, never the version specifier
    assert overlay["models"] == [{"dest": CONTROLNET_FILE, "repo_id": "Comfy-Org/MiniMax-H3",
                                  "filename": CONTROLNET_FILE, "sha256": DIGEST}]
    assert overlay_code_digest(overlay) == overlay_code_digest(validate_overlay(overlay))
    assert overlay_full_digest(overlay) == overlay_full_digest(validate_overlay(overlay))


def test_a_model_without_a_resolve_url_takes_its_repository_and_subdir_from_the_plan():
    overlay = overlay_from_requirements_plan(requirements_plan(nodes=[], models=[plan_model(
        source={"sha256": DIGEST},
        model={"reference": {"value": "facebook/sapiens2-pose-1b"}, "subdir": "sapiens2",
               "filename": "sapiens2_1b_pose.safetensors"})]), name="sapiens-exp1")
    assert overlay["models"] == [{"dest": "sapiens2/sapiens2_1b_pose.safetensors",
                                  "repo_id": "facebook/sapiens2-pose-1b",
                                  "filename": "sapiens2_1b_pose.safetensors", "sha256": DIGEST}]


def test_the_same_plan_in_another_row_order_compiles_to_the_same_overlay():
    plan = requirements_plan()
    plan["requirements"].reverse()
    assert overlay_from_requirements_plan(plan, name="sam-exp1") == overlay_from_requirements_plan(
        requirements_plan(), name="sam-exp1")


def test_a_bare_plan_without_a_schema_is_still_compiled():
    plan = requirements_plan()
    plan.pop("schema")
    assert overlay_from_requirements_plan(plan, name="sam-exp1")["name"] == "sam-exp1"


def test_a_plan_that_still_has_a_gap_is_refused_by_name():
    gap = {"code": "model_hash_unknown", "state": "unknown", "who": "agent",
           "requirement": "model:6a91e7b8f88cd1f67a97"}
    with pytest.raises(OverlayRefusal, match=r"not resolved; its gaps remain: model_hash_unknown"):
        overlay_from_requirements_plan(requirements_plan(gaps=[gap]), name="sam-exp1")


@pytest.mark.parametrize("commit", ["3cfbd03d", "3CFBD03DA3019C7252BA13EFD5694B1B2FF487E5", None])
def test_a_commit_that_is_not_a_full_revision_is_refused(commit):
    node = plan_node(node={"repo": SAM_REPOSITORY, "commit": commit})
    with pytest.raises(OverlayRefusal, match="40-character lowercase commit"):
        overlay_from_requirements_plan(requirements_plan(nodes=[node], models=[]), name="sam-exp1")


@pytest.mark.parametrize("sha256", [None, "", "9c645c0a", "9C645C0A" + "0" * 56])
def test_a_model_without_its_sha256_is_refused(sha256):
    model = plan_model()
    model["source"]["sha256"] = sha256
    with pytest.raises(OverlayRefusal, match="not pinned to a SHA-256"):
        overlay_from_requirements_plan(requirements_plan(nodes=[], models=[model]), name="sam-exp1")


def test_a_model_from_anywhere_but_hugging_face_is_refused():
    model = plan_model(source={"url": "https://civitai.com/api/download/models/12345", "sha256": DIGEST})
    with pytest.raises(OverlayRefusal, match=r"not a pinned https://huggingface\.co/ file"):
        overlay_from_requirements_plan(requirements_plan(nodes=[], models=[model]), name="sam-exp1")
    assert HF_HOST == "huggingface.co"


def test_a_model_without_a_hugging_face_repository_id_is_refused():
    model = plan_model(source={"sha256": DIGEST}, model={"name": "sam-audio-large"})
    with pytest.raises(OverlayRefusal, match="no Hugging Face repository id"):
        overlay_from_requirements_plan(requirements_plan(nodes=[], models=[model]), name="sam-exp1")


def test_a_model_outside_the_approved_roots_is_refused():
    model = plan_model(source={"sha256": DIGEST},
                       model={"name": "Comfy-Org/MiniMax-H3", "filename": "weights/controlnet.safetensors"})
    with pytest.raises(OverlayRefusal, match="is not under one of"):
        overlay_from_requirements_plan(requirements_plan(nodes=[], models=[model]), name="sam-exp1")


def test_a_plan_row_that_is_not_a_node_or_a_model_is_refused():
    with pytest.raises(OverlayRefusal, match="kind must be 'node' or 'model'"):
        overlay_from_requirements_plan(requirements_plan(nodes=[{"kind": "package"}], models=[]),
                                       name="sam-exp1")


def test_a_name_that_is_not_a_profile_name_is_refused():
    with pytest.raises(OverlayRefusal, match="overlay name must be a lowercase name"):
        overlay_from_requirements_plan(requirements_plan(), name="Sam Exp1")


def test_another_plans_schema_is_refused():
    plan = requirements_plan()
    plan["schema"] = "vibecomfy.requirements-plan.v2"
    with pytest.raises(OverlayRefusal, match="requirements plan schema must be"):
        overlay_from_requirements_plan(plan, name="sam-exp1")


def test_a_package_the_engine_image_owns_is_refused_like_any_overlay():
    node = plan_node(packages=[{"origin": "requirements", "requirement": "torch==2.9.0"}])
    with pytest.raises(OverlayRefusal, match="may not pin the engine image's own 'torch'"):
        overlay_from_requirements_plan(requirements_plan(nodes=[node], models=[]), name="sam-exp1")


# -- a refusal crosses the Modal boundary as the versioned JSON envelope ----------------------------


def test_a_refusal_leaves_the_container_as_the_versioned_envelope_the_host_reads():
    """A class only the deployed module could rebuild would become Modal's deserialization failure."""

    def entrypoint():
        raise modal_worker.GraphRefusal("the job's graph names NopeLoader")

    assert modal_worker.REFUSAL_SCHEMA == "astrid.cloud_tools.refusal/v1"
    assert json.loads(modal_worker._refusals(entrypoint)()) == {
        "schema": modal_worker.REFUSAL_SCHEMA, "code": "worker_refusal",
        "message": "the job's graph names NopeLoader"}
    envelope = json.loads(modal_worker.sync_models_entrypoint('{"schema": "not-an-overlay"}'))
    assert envelope["schema"] == modal_worker.REFUSAL_SCHEMA and envelope["code"] == "worker_refusal"
    assert "overlay schema must be" in envelope["message"]


def test_the_audio_encoder_root_is_addressable_while_an_unknown_root_still_rejects():
    """F15a: ``audio_encoders`` is an approved destination; a root outside the table is refused."""
    assert "audio_encoders" in MODEL_ROOTS

    accepted = validate_overlay(overlay_document(
        models=[model(dest="audio_encoders/ace_music_flash.safetensors")]))
    assert accepted["models"][0]["dest"] == "audio_encoders/ace_music_flash.safetensors"

    with pytest.raises(OverlayRefusal, match="must be under one of"):
        validate_overlay(overlay_document(models=[model(dest="foley/foley.safetensors")]))


# -- #6120 M-3: the Foley node's own folder root is approved without loosening the record ----------


def test_the_hunyuan_foley_root_is_addressable_while_an_unknown_root_still_rejects():
    """``ComfyUI-HunyuanVideo_Foley`` registers ``hunyuan_foley``; the Volume must accept it."""
    assert "hunyuan_foley" in MODEL_ROOTS

    accepted = validate_overlay(overlay_document(
        models=[model(dest="hunyuan_foley/hunyuanvideo_foley.safetensors",
                      repo_id="Comfy-Org/HunyuanVideo_Foley", filename="foley.safetensors")]))
    assert accepted["models"][0]["dest"] == "hunyuan_foley/hunyuanvideo_foley.safetensors"

    with pytest.raises(OverlayRefusal, match="must be under one of"):
        validate_overlay(overlay_document(models=[model(dest="foley/foley.safetensors")]))
    with pytest.raises(OverlayRefusal, match="may not traverse"):
        validate_overlay(overlay_document(models=[model(dest="hunyuan_foley/../etc/passwd")]))


# -- F43: the upscale-model root is approved without loosening the record --------------------------


def test_the_upscale_model_root_is_addressable_while_an_unknown_root_still_rejects():
    """F43: ``upscale_models`` is an approved destination; a root outside the table is refused."""
    assert "upscale_models" in MODEL_ROOTS

    accepted = validate_overlay(overlay_document(
        models=[model(dest="upscale_models/RealESRGAN_x2plus.pth",
                      repo_id="ai-forever/Real-ESRGAN",
                      filename="RealESRGAN_x2plus.pth")]))
    assert accepted["models"][0]["dest"] == "upscale_models/RealESRGAN_x2plus.pth"

    with pytest.raises(OverlayRefusal, match="must be under one of"):
        validate_overlay(overlay_document(models=[model(dest="foley/foley.safetensors")]))


def test_a_cpu_overlay_with_supplied_metadata_passes_under_the_upscale_root(tmp_path):
    """F43: a fully recorded ``upscale_models`` model syncs cleanly on the CPU-only path."""
    payload = b"a RealESRGAN upscaler"
    digest = hashlib.sha256(payload).hexdigest()
    overlay = overlay_document(models=[model(
        dest="upscale_models/RealESRGAN_x2plus.pth",
        repo_id="ai-forever/Real-ESRGAN",
        filename="RealESRGAN_x2plus.pth",
        sha256=digest)])

    report = sync_models(overlay, root=tmp_path, fetch=Fetcher(payload))
    assert report == {"schema": SYNC_SCHEMA, "models": [
        {"dest": "upscale_models/RealESRGAN_x2plus.pth", "status": "downloaded",
         "bytes": len(payload), "sha256": digest}]}
    assert (tmp_path / "upscale_models" / "RealESRGAN_x2plus.pth").read_bytes() == payload

    with pytest.raises(OverlayRefusal, match="repository id like owner/name"):
        validate_overlay(overlay_document(models=[model(
            dest="upscale_models/RealESRGAN_x2plus.pth", repo_id="",
            filename="RealESRGAN_x2plus.pth")]))

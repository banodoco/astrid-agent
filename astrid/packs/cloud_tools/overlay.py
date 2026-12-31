"""The declarative layered approved overlay of the ``modal`` generation machine (Plan 133).

The deployment's engine image is owned by ``recipe.linux-cu130.json``: the same ComfyUI commit,
custom nodes and wheels the pods build. An experiment sometimes needs more than the recipe — one
more custom node, one more checkpoint — and it may not get a second image definition, and it may
not invalidate the recipe's own cached layers to get there.

An *overlay* is that difference, declared as data::

    {
      "schema": "astrid.cloud_tools.overlay/v1",
      "name": "mozart-exp1",
      "custom_nodes": [
        {"name": "ComfyUI-SYSTMS-Pose",
         "repository": "https://github.com/systms-ai/ComfyUI-SYSTMS-Pose.git",
         "revision": "f64d711c6e66c99f6f00d77d4e771ea041e39577",
         "pip_packages": ["onnxruntime", "opencv-python-headless"]}
      ],
      "models": [
        {"dest": "model_patches/minimax_h3_fun_controlnet_union_pruned_int8_convrot.safetensors",
         "repo_id": "Comfy-Org/MiniMax-H3",
         "filename": "model_patches/minimax_h3_fun_controlnet_union_pruned_int8_convrot.safetensors",
         "sha256": "9c645c0a308c8af361efd43b409710f6f8fec0db297c29503e141a84991fed0c"}
      ]
    }

Two identities, deliberately separate:

* :func:`overlay_code_digest` covers the custom nodes and their packages only. That is the image's
  identity: changing a checkpoint does not rebuild the image, and it does not change the digest of
  the image a deployment is already running.
* :func:`overlay_full_digest` covers the nodes *and* the models. That is the identity of an
  approved execution: the same nodes with a different checkpoint is a different approval.

Documents are canonicalised on the way in — nodes by name, models by destination, packages sorted
and case-folded — so the same content always yields the same two digests.

Nothing here deploys, downloads or spends money by itself. A profile is data an operator names
(``ASTRID_MODAL_OVERLAY``, read by ``modal_worker``) or passes to :func:`sync_models`; the CPU-only
``sync_models`` Modal function is the only thing that fetches a model, and it verifies every file
against its approved digest before publishing it into the mounted models Volume.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Mapping

from astrid.core.foundation.hash import canonical_json_digest, sha256_file
from astrid.packs.cloud_tools.pinning import (
    CONSTRAINTS_PATH,
    PROTECTED_NAMES,
    REFUSED_NAMES,
    SKIPPED_NAMES,
    requirements_filter_command,
)

OVERLAY_SCHEMA = "astrid.cloud_tools.overlay/v1"
#: What an image records about the overlay it was baked with, at ``/astrid-baked/overlay.json``.
BAKED_OVERLAY_SCHEMA = "astrid.cloud_tools.overlay.baked/v1"
#: The report ``sync_models`` returns: one entry per declared model.
SYNC_SCHEMA = "astrid.cloud_tools.sync/v1"
#: The resolved Plan 90 producer document :func:`overlay_from_requirements_plan` admits.
REQUIREMENTS_PLAN_SCHEMA = "vibecomfy.requirements-plan.v1"
#: Named profiles live beside this module, one JSON document per name.
PROFILES_DIRNAME = "profiles"
DEFAULT_COMFY_ROOT = "/comfy"
#: The ComfyUI model roots an overlay may write into, relative to the mounted models Volume.
#: ``hunyuan_foley`` is where ``ComfyUI-HunyuanVideo_Foley`` registers its own folder, and the
#: recipe's ``models.lock.json`` destinations land there.
MODEL_ROOTS = ("checkpoints", "clip", "clip_vision", "controlnet", "diffusion_models",
               "hunyuan_foley", "loras", "model_patches", "sapiens2", "text_encoders",
               "upscale_models", "vae", "audio_encoders")
#: The engine image's own base packages an overlay may never *name* in its ``pip_packages``. The set
#: is ``pinning``'s, so a recipe node, an overlay node and the image's own version gate guard the
#: same packages; every install the image runs is additionally constrained to the recipe lock, which
#: is what keeps a named ``protobuf`` or ``transformers`` at the version the engine ships.
PROTECTED_PACKAGES = REFUSED_NAMES
#: ``uuid`` is in the standard library; custom nodes keep listing it as a dependency anyway.
SKIPPED_REQUIREMENTS = SKIPPED_NAMES
#: Downloads stage under the volume itself, so the publish is one rename on one filesystem.
STAGING_DIRNAME = ".tmp"
#: A model is fetched with ``hf_hub_download``; tests pass their own.
Fetch = Callable[[str, str, Path], Path]

#: A profile name is an address; a custom node's name is the directory its repository is cloned into.
_NAME = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
_DIRECTORY = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_REVISION = re.compile(r"^[0-9a-f]{40}$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_REPO_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*$")
_PACKAGE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
#: A repository URL is interpolated into a shell command, so it may hold no shell metacharacter.
_REPOSITORY = re.compile(r"^https://[A-Za-z0-9._~%-]+(?:/[A-Za-z0-9._~%-]+)*$")


class OverlayRefusal(ValueError):
    """The overlay is not one this deployment may layer, or is not the one it approved."""


# -- the document ---------------------------------------------------------------------------------


def _require_text(value: Any, what: str, pattern: re.Pattern[str], shape: str) -> str:
    if not isinstance(value, str) or not pattern.match(value):
        raise OverlayRefusal(f"{what} must be {shape}: {value!r}")
    return value


def _relative_path(value: Any, what: str) -> PurePosixPath:
    """One normalized relative POSIX path: no absolute root, no traversal, no rewriting."""
    if not isinstance(value, str) or not value or "\\" in value:
        raise OverlayRefusal(f"{what} must be a relative path inside the models mount: {value!r}")
    path = PurePosixPath(value)
    if path.is_absolute() or not path.parts or path.as_posix() != value:
        raise OverlayRefusal(f"{what} must be a normalized relative path: {value!r}")
    if any(part in ("", ".", "..") for part in path.parts):
        raise OverlayRefusal(f"{what} may not traverse the models mount: {value!r}")
    return path


def _model_dest(value: Any) -> str:
    dest = _relative_path(value, "model dest")
    if len(dest.parts) < 2 or dest.parts[0] not in MODEL_ROOTS:
        raise OverlayRefusal(f"model dest must be under one of {', '.join(MODEL_ROOTS)}: {value!r}")
    return dest.as_posix()


def _packages(value: Any, node: str) -> list[str]:
    """The node's extra pip packages: bare names, never one the engine image already owns."""
    if value is None:
        return []
    if not isinstance(value, list):
        raise OverlayRefusal(f"{node} pip_packages must be a list: {value!r}")
    packages = []
    for item in value:
        name = _require_text(item, f"{node} pip package", _PACKAGE, "a bare package name").lower()
        if name in PROTECTED_PACKAGES:
            raise OverlayRefusal(f"{node} may not pin the engine image's own {name!r}")
        packages.append(name)
    return sorted(set(packages))


def _fields(item: Any, what: str, allowed: set[str]) -> Mapping[str, Any]:
    if not isinstance(item, Mapping):
        raise OverlayRefusal(f"{what} must be an object: {item!r}")
    unknown = sorted(set(item) - allowed)
    if unknown:
        raise OverlayRefusal(f"{what} has unknown fields: {', '.join(unknown)}")
    return item


def _nodes(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        raise OverlayRefusal(f"custom_nodes must be a list: {value!r}")
    nodes = []
    for index, item in enumerate(value):
        entry = _fields(item, f"custom_nodes[{index}]",
                        {"name", "repository", "revision", "pip_packages"})
        name = _require_text(entry.get("name"), f"custom_nodes[{index}].name", _DIRECTORY,
                             "a safe directory name")
        nodes.append({
            "name": name,
            "repository": _require_text(entry.get("repository"), f"{name}.repository", _REPOSITORY,
                                        "an https repository URL"),
            "revision": _require_text(entry.get("revision"), f"{name}.revision", _REVISION,
                                      "a full 40-character lowercase commit"),
            "pip_packages": _packages(entry.get("pip_packages"), name),
        })
    return nodes


def _models(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        raise OverlayRefusal(f"models must be a list: {value!r}")
    models = []
    for index, item in enumerate(value):
        entry = _fields(item, f"models[{index}]", {"dest", "repo_id", "filename", "sha256"})
        dest = _model_dest(entry.get("dest"))
        sha256 = entry.get("sha256")
        if sha256 is not None:
            sha256 = _require_text(sha256, f"{dest}.sha256", _SHA256, "a lowercase 64-hex SHA-256")
        models.append({
            "dest": dest,
            "repo_id": _require_text(entry.get("repo_id"), f"{dest}.repo_id", _REPO_ID,
                                     "a repository id like owner/name"),
            "filename": _relative_path(entry.get("filename"), f"{dest}.filename").as_posix(),
            "sha256": sha256,
        })
    return models


def _unique(entries: list[dict[str, Any]], key: str, what: str) -> list[dict[str, Any]]:
    ordered = sorted(entries, key=lambda entry: entry[key])
    for previous, current in zip(ordered, ordered[1:]):
        if previous[key] == current[key]:
            raise OverlayRefusal(f"{what} declares {current[key]!r} twice")
    return ordered


def validate_overlay(document: Any) -> dict[str, Any]:
    """Validate one overlay document and return its canonical form.

    The canonical form is what every identity and every command is derived from, so a document that
    differs only in field order, node order or package order is the same overlay.
    """
    entry = _fields(document, "an overlay", {"schema", "name", "custom_nodes", "models"})
    if entry.get("schema") != OVERLAY_SCHEMA:
        raise OverlayRefusal(f"overlay schema must be {OVERLAY_SCHEMA}: {entry.get('schema')!r}")
    return {
        "schema": OVERLAY_SCHEMA,
        "name": _require_text(entry.get("name"), "overlay name", _NAME, "a lowercase name"),
        "custom_nodes": _unique(_nodes(entry.get("custom_nodes")), "name", "custom_nodes"),
        "models": _unique(_models(entry.get("models")), "dest", "models"),
    }


def profile_path(name: str) -> Path:
    """The file one named profile must live at."""
    return Path(__file__).parent / PROFILES_DIRNAME / (
        _require_text(name, "profile name", _NAME, "a lowercase name") + ".json")


def _decode(text: str, what: str) -> Any:
    """Parse one JSON document, naming it the way a reader will recognise it."""
    try:
        return json.loads(text)
    except ValueError as exc:
        raise OverlayRefusal(f"{what} is not JSON: {exc}") from exc


def load_overlay(source: str | Path) -> dict[str, Any]:
    """The canonical overlay ``source`` names: a profile name, a file path, or a JSON document."""
    if isinstance(source, Path):
        path = source
    else:
        text = str(source).strip()
        if text.startswith("{"):
            return validate_overlay(_decode(text, "overlay document"))
        if not text:
            raise OverlayRefusal("an overlay profile name or path is required")
        path = Path(text) if (text.endswith(".json") or "/" in text) else profile_path(text)
    try:
        body = path.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        raise OverlayRefusal(f"no overlay profile at {str(path)!r}") from exc
    return validate_overlay(_decode(body, f"overlay {str(path)!r}"))


# -- compiling a resolved requirements plan --------------------------------------------------------


#: The one host a resolved plan's model source may name: the sync fetches with ``hf_hub_download``.
HF_HOST = "huggingface.co"
#: One Hugging Face file source: ``/<owner>/<name>/resolve/<revision>/<path>``.
_HF_RESOLVE = re.compile(
    r"^https://huggingface\.co/"
    r"(?P<repo_id>[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*)"
    r"/resolve/(?P<revision>[^/]+)/(?P<filename>.+)$")
#: Anything a plan's version pin may carry besides the bare distribution name.
_REQUIREMENT_PIN = re.compile(r"[^A-Za-z0-9._-]")


def _plan_object(value: Any, what: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise OverlayRefusal(f"{what} must be an object: {value!r}")
    return value


def _plan_gap_names(gaps: Any) -> list[str]:
    """One readable name per remaining gap: its code, and the requirement it belongs to."""
    if gaps is None:
        return []
    if not isinstance(gaps, list):
        raise OverlayRefusal(f"requirements plan gaps must be a list: {gaps!r}")
    names = []
    for gap in gaps:
        if not isinstance(gap, Mapping):
            raise OverlayRefusal(f"a requirements gap must be an object: {gap!r}")
        subject = gap.get("requirement")
        names.append(f"{gap.get('code') or 'gap'}"
                     f"{' (' + subject + ')' if isinstance(subject, str) and subject else ''}")
    return names


def _plan_package(requirement: Any) -> str:
    """One declared requirement as the bare distribution name an overlay may pin."""
    text = requirement.strip() if isinstance(requirement, str) else ""
    name = _REQUIREMENT_PIN.split(text, 1)[0].strip().lower()
    if not name:
        raise OverlayRefusal(f"a custom node requirement is not a package name: {requirement!r}")
    return name


def _plan_node(item: Mapping[str, Any], index: int) -> dict[str, Any]:
    node = _plan_object(item.get("node"), f"requirements[{index}].node")
    repository = node.get("repo") or node.get("repository")
    if not isinstance(repository, str) or not _REPOSITORY.fullmatch(repository.rstrip("/")):
        raise OverlayRefusal(
            f"requirements[{index}] node repository must be an https repository URL: {repository!r}")
    directory = PurePosixPath(repository.rstrip("/")).name
    directory = directory[:-len(".git")] if directory.endswith(".git") else directory
    declared = item.get("packages")
    if declared is not None and not isinstance(declared, list):
        raise OverlayRefusal(f"requirements[{index}].packages must be a list: {declared!r}")
    packages = [_plan_package(entry.get("requirement")) for entry in declared or ()
                if isinstance(entry, Mapping) and entry.get("origin") == "requirements"]
    commit = node.get("commit") or node.get("revision")
    return {"name": directory, "repository": repository,
            "revision": _require_text(commit, f"{directory}.commit", _REVISION,
                                      "a full 40-character lowercase commit"),
            "pip_packages": packages}


def _plan_repo_id(model: Mapping[str, Any], index: int) -> str:
    """The Hugging Face repository id a plan names: an explicit one, else the loader's value."""
    reference = model.get("reference")
    for candidate in (model.get("repo_id"),
                      reference.get("value") if isinstance(reference, Mapping) else None,
                      model.get("name")):
        if isinstance(candidate, str) and _REPO_ID.fullmatch(candidate):
            return candidate
    raise OverlayRefusal(
        f"requirements[{index}] model names no Hugging Face repository id (owner/name)")


def _plan_dest(filename: str, model: Mapping[str, Any], index: int) -> str:
    """The models-mount destination: the file's own root when it names one, else the declared subdir."""
    path = PurePosixPath(filename)
    if path.parts[0] in MODEL_ROOTS:
        return _model_dest(filename)
    subdir = model.get("subdir")
    if not isinstance(subdir, str) or subdir not in MODEL_ROOTS:
        raise OverlayRefusal(f"requirements[{index}] model {filename!r} is not under one of "
                             f"{', '.join(MODEL_ROOTS)}")
    return _model_dest((PurePosixPath(subdir) / path.name).as_posix())


def _plan_model(item: Mapping[str, Any], index: int) -> dict[str, Any]:
    model = item.get("model") if isinstance(item.get("model"), Mapping) else {}
    source = item.get("source") if isinstance(item.get("source"), Mapping) else {}
    sha256 = source.get("sha256") or model.get("sha256")
    if not isinstance(sha256, str) or not _SHA256.fullmatch(sha256):
        raise OverlayRefusal(f"requirements[{index}] model is not pinned to a SHA-256: {sha256!r}")
    url = source.get("url") or model.get("url")
    if isinstance(url, str) and url:
        resolved = _HF_RESOLVE.match(url)
        if resolved is None:
            raise OverlayRefusal(f"requirements[{index}] model source is not a pinned "
                                 f"https://{HF_HOST}/ file: {url!r}")
        repo_id, filename = resolved.group("repo_id"), resolved.group("filename")
    else:
        repo_id = _plan_repo_id(model, index)
        declared = model.get("filename")
        if not isinstance(declared, str) or not declared:
            raise OverlayRefusal(f"requirements[{index}] model names no file inside its repository")
        filename = _relative_path(declared, f"requirements[{index}] model filename").as_posix()
    return {"dest": _plan_dest(filename, model, index), "repo_id": repo_id,
            "filename": filename, "sha256": sha256}


def overlay_from_requirements_plan(plan: Mapping[str, Any], *, name: str) -> dict[str, Any]:
    """Compile a resolved Plan 90 requirements plan into a validated overlay document.

    A *resolved* plan is one whose ``gaps`` list is empty and whose every row names an immutable,
    hash-pinned source:

    * a node row (``kind == "node"``) names ``node.repo`` and ``node.commit``; its
      ``packages`` entries declared with ``origin == "requirements"`` become the node's pip
      packages, as bare names;
    * a model row (``kind == "model"``) names either an ``https://huggingface.co/...``
      ``source.url`` (or ``model.url``) of the form ``/<owner>/<name>/resolve/<revision>/<path>``
      together with its ``source.sha256`` (or ``model.sha256``), or an ``owner/name``
      ``model.repo_id``/``reference.value``/``name`` with a ``model.filename``.

    The compiled document is returned in :func:`validate_overlay`'s canonical form: nodes sorted
    by name, models by destination, packages sorted and case-folded. The compiler refuses any
    remaining gap, any commit that is not a full 40-character lowercase revision, any model
    without a SHA-256, and any model whose source is not one Hugging Face file.
    """
    plan = _plan_object(plan, "a requirements plan")
    schema = plan.get("schema")
    if schema is not None and schema != REQUIREMENTS_PLAN_SCHEMA:
        raise OverlayRefusal(f"requirements plan schema must be {REQUIREMENTS_PLAN_SCHEMA}: {schema!r}")
    gaps = _plan_gap_names(plan.get("gaps"))
    if gaps:
        raise OverlayRefusal("the requirements plan is not resolved; its gaps remain: " + ", ".join(gaps))
    rows = plan.get("requirements")
    if not isinstance(rows, list):
        raise OverlayRefusal(f"requirements plan requirements must be a list: {rows!r}")
    nodes: list[dict[str, Any]] = []
    models: list[dict[str, Any]] = []
    for index, item in enumerate(rows):
        entry = _plan_object(item, f"requirements[{index}]")
        kind = entry.get("kind")
        if kind == "node":
            nodes.append(_plan_node(entry, index))
        elif kind == "model":
            models.append(_plan_model(entry, index))
        else:
            raise OverlayRefusal(f"requirements[{index}] kind must be 'node' or 'model': {kind!r}")
    return validate_overlay({"schema": OVERLAY_SCHEMA, "name": name,
                             "custom_nodes": nodes, "models": models})


# -- the two identities ---------------------------------------------------------------------------


def overlay_code_digest(overlay: Mapping[str, Any]) -> str:
    """The image identity of ``overlay``: its custom nodes and packages, and nothing else.

    A checkpoint is not part of the image, so changing one leaves this digest — and the image it
    names — exactly where it was.
    """
    return canonical_json_digest({"custom_nodes": validate_overlay(overlay)["custom_nodes"]})


def overlay_full_digest(overlay: Mapping[str, Any]) -> str:
    """The execution identity of ``overlay``: its custom nodes, its packages and its models."""
    document = validate_overlay(overlay)
    return canonical_json_digest({"custom_nodes": document["custom_nodes"],
                                  "models": document["models"]})


def overlay_marker(overlay: Mapping[str, Any]) -> dict[str, Any]:
    """What an image records about the overlay it was baked with."""
    document = validate_overlay(overlay)
    return {
        "schema": BAKED_OVERLAY_SCHEMA,
        "name": document["name"],
        "code_digest": overlay_code_digest(document),
        "full_digest": overlay_full_digest(document),
        "custom_nodes": document["custom_nodes"],
    }


# -- the image layers -----------------------------------------------------------------------------


def _requirements_command(target: str) -> str:
    """Install what a custom node's ``requirements.txt`` asks for, minus the engine image's own.

    ``torch``, ``numpy``, ``protobuf``, ``transformers`` and the engine's ComfyUI packages are
    already in the engine's venv, at the recipe lock's versions; a node that lists one of them (as
    most do) must not replace, downgrade or re-resolve it, and neither may one of its transitive
    dependencies: the step is the one ``pinning`` owns and constrains to the recipe's own lock, run
    by the engine's own interpreter (:func:`modal_worker.engine_install`).
    """
    from astrid.packs.cloud_tools.modal_worker import engine_install

    return engine_install(
        requirements_filter_command(target, destination="/tmp/overlay-requirements.txt"))


def overlay_commands(overlay: Mapping[str, Any], *,
                     comfy_root: str = DEFAULT_COMFY_ROOT) -> list[str]:
    """The build steps that layer one overlay onto the recipe's own engine image.

    Every install runs the *engine's* own interpreter, so an overlay's nodes and packages land in
    the engine's venv beside the engine — and never in Modal's base interpreter, whose ``protobuf``
    the container imports ``modal_proto`` with. The interpreter is read from ``modal_worker`` (the
    module that builds the image) rather than restated here; it is imported inside the call so this
    module stays importable on a machine without the SDK, which the CLI needs.

    Every step is a single line: ``modal.Image.run_commands`` renders these as Dockerfile ``RUN``
    instructions, and a newline inside one would end the instruction early.
    """
    from astrid.packs.cloud_tools.modal_worker import ENGINE_PYTHON

    commands = []
    for node in validate_overlay(overlay)["custom_nodes"]:
        target = f"{comfy_root}/custom_nodes/{node['name']}"
        commands.append(f"git clone {node['repository']} {target}"
                        f" && git -C {target} checkout {node['revision']}")
        commands.append(_requirements_command(target))
        if node["pip_packages"]:
            # ``--no-deps``: a package a node names is never given a reason to re-resolve the engine
            # image's own torch, numpy or ComfyUI packages underneath it. ``-c``: a package it names
            # that the engine already holds — ``transformers``, ``protobuf`` — is installed at the
            # recipe lock's version rather than at whatever the index serves today.
            commands.append(f"{ENGINE_PYTHON} -m pip install --no-deps -c {CONSTRAINTS_PATH}"
                            f" {' '.join(node['pip_packages'])}")
    return commands


# -- the CPU-only model sync ----------------------------------------------------------------------


def _staging(root: Path) -> Path:
    directory = root / STAGING_DIRNAME
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def _hf_hub_download(repo_id: str, filename: str, directory: Path) -> Path:
    """The one network call: ``hf_hub_download`` into this run's staging directory."""
    from huggingface_hub import hf_hub_download

    return Path(hf_hub_download(repo_id=repo_id, filename=filename, local_dir=str(directory)))


def _existing_digest(target: Path, expected: str | None) -> str | None:
    """The digest already at ``target`` when it is one this overlay may keep, otherwise ``None``."""
    if not target.is_file() or target.stat().st_size <= 0:
        return None
    digest = sha256_file(target)
    return digest if expected is None or digest == expected else None


def _report(model: Mapping[str, Any], status: str, *, size: int, digest: str) -> dict[str, Any]:
    return {"dest": model["dest"], "status": status, "bytes": size, "sha256": digest}


def _publish(model: Mapping[str, Any], *, root: Path, fetch: Fetch,
             commit: Callable[[], Any] | None) -> dict[str, Any]:
    """Fetch one model into the volume, or confirm the one already there."""
    target = root.joinpath(*PurePosixPath(model["dest"]).parts)
    expected = model["sha256"]
    current = _existing_digest(target, expected)
    if current is not None:
        return _report(model, "present", size=target.stat().st_size, digest=current)
    staging = Path(tempfile.mkdtemp(prefix="download-", dir=_staging(root)))
    try:
        downloaded = Path(fetch(model["repo_id"], model["filename"], staging))
        if not downloaded.is_file():
            raise OverlayRefusal(f"{model['repo_id']}/{model['filename']} downloaded no file")
        digest = sha256_file(downloaded)
        if expected is not None and digest != expected:
            raise OverlayRefusal(
                f"{model['dest']} downloaded with sha256 {digest}, not the approved {expected}")
        size = downloaded.stat().st_size
        target.parent.mkdir(parents=True, exist_ok=True)
        # One rename on one filesystem: the volume never holds a half-written model.
        os.replace(Path(os.path.realpath(downloaded)), target)
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    if commit is not None:
        commit()
    return _report(model, "downloaded", size=size, digest=digest)


def sync_models(overlay: Mapping[str, Any] | str | Path, *, root: Path,
                fetch: Fetch | None = None,
                commit: Callable[[], Any] | None = None) -> dict[str, Any]:
    """Put every model ``overlay`` declares into ``root``, and report what happened.

    Idempotent: a file already at its destination with the approved digest — or, when the overlay
    pins none, any non-empty file — is reported ``present`` and left alone. Anything else is
    downloaded through ``fetch`` into the volume's own staging directory, verified against the
    approved digest and published with one atomic rename, after which ``commit`` (the volume's own
    commit) makes it visible to every other container.
    """
    document = validate_overlay(overlay) if isinstance(overlay, Mapping) else load_overlay(overlay)
    download = fetch if fetch is not None else _hf_hub_download
    return {"schema": SYNC_SCHEMA,
            "models": [_publish(model, root=Path(root), fetch=download, commit=commit)
                       for model in document["models"]]}

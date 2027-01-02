"""The deployable Modal worker app of the ``modal`` generation machine.

``modal deploy astrid/packs/cloud_tools/modal_worker.py`` deploys three functions of the app
``astrid-cloud-tools``, tagged ``astrid``, from the engine image ``recipe.linux-cu130.json`` owns:

* ``run_job``: one L40S call per approved generation job. It takes an ``astrid.cloud_tools.job/v1``
  payload, verifies every shipped file against the admitted digests, rebuilds the approved worker
  bundle and runs the job on the engine the image sealed at build time. It returns the
  ``astrid.cloud_tools.result/v1`` document the host imports. Nothing here places a paid call.
* ``check_job``: the CPU-only preflight the host runs before any GPU call. It starts ComfyUI without
  a GPU, reads its ``/object_info`` and the models Volume listing, and reports a graph that names a
  node or a model file the deployment does not have. Every report also carries the sealed
  projection digest the deployment's own image manifest sealed, so the host binds an H3 build
  commitment to the deployment it is about to pay for and refuses one that reports none. Its own
  decoration bounds it: the container is given ``CHECK_DEADLINE_SECONDS`` to answer, and the host
  stops the call and its container then.
* ``sync_models``: the CPU-only sync of one declared overlay (``overlay.py``). It fetches every
  model the overlay names into the models Volume, verifies each file against its approved digest and
  publishes it with one atomic rename; a model already there is left alone. No GPU, no paid call.

The engine image is the recipe's own layers. An operator may name an overlay at ``modal deploy``
time (``ASTRID_MODAL_OVERLAY=<profile name or path>``): its custom nodes and packages are layered
after the cached engine layers, and the image re-seals the baked engine facts and records the
overlay it was baked with. With the variable unset the image is exactly the recipe's.

The host side of the pack (``extensions/generation.machine/machine.py``) builds the payload with
``ship_job`` and imports the result document. ``PaidCallIssuer`` is host-side too: it writes the
approvals ``PaidCallApproval.read`` accepts and never uses the SDK.
"""

from __future__ import annotations

import base64
import dataclasses
import functools
import hashlib
import json
import os
import shlex
import shutil
import stat
import subprocess
import sys
import tarfile
import time
import urllib.error
import urllib.request
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Iterable, Mapping

import modal

from astrid.core.execution.machine_run import WORKFLOW_FILE_ENTRY, MachineJob
from astrid.core.foundation.hash import canonical_json_digest, validate_digest
from astrid.core.foundation.paths import PACKAGE_ROOT
from astrid.core.generation.engine_preparation import BAKED, BAKED_MANIFEST_ENV, PREPARATION_ENV
from astrid.core.generation.engine_recipe import load_recipe
from astrid.core.generation.progress import PROGRESS_PATH_ENV
from astrid.packs.cloud_tools.pinning import (
    CONSTRAINTS_PATH,
    lock_pins,
    protected_pins,
    requirements_filter_command,
)
from astrid.packs.cloud_tools.transfer import DEFAULT_LIMITS, LimitError, safe_join
from astrid.packs.cloud_tools.worker import build_worker_bundle, load_worker_manifest
from astrid.packs.runpod.machine import SELECTION_NAME, build_selection, selection_env
from astrid.core.generation.baked_object_info import (
    BAKED_DIR,
    MANIFEST_NAME as BAKED_MANIFEST_NAME,
    OBJECT_INFO_NAME,
    PLACEHOLDER,
    canonical_bytes,
    cpu_import_failed,
    is_seal,
    normalize_object_info,
    object_info_sha256,
    parity_holds,
    read_baked_manifest,
    read_sealed_object_info,
    write_baked_manifest,
)

APP_NAME = "astrid-cloud-tools"
APP_TAG = {"astrid": "cloud-tools"}
JOB_FUNCTION = "run_job"
CHECK_FUNCTION = "check_job"
SYNC_FUNCTION = "sync_models"
#: The deployment the pin names: one pinned GPU, one models Volume, a bounded call.
GPU = "L40S"
VOLUME = "astrid-r18-h3av-weights"
MODELS_MOUNT = "/models"
JOB_ROOT = "/astrid-job"
TIMEOUT_S = 600
STARTUP_TIMEOUT_S = 180
RETRIES = 0
MIN_CONTAINERS = 0
MAX_CONTAINERS = 1
SCALEDOWN_WINDOW_S = 2
CPU = 8.0
MEMORY_MIB = 65536
CHECK_TIMEOUT_S = 180
#: The host's own deadline for the CPU preflight. The deployed function stops at ``CHECK_TIMEOUT_S``,
#: but a crash-looping function never answers, so the client must not wait forever (MS3, 13 Dec 2026).
CHECK_DEADLINE_S = 600
CHECK_PORT = 8189
#: The CPU-only model sync: two CPUs, no GPU, and one call long enough for a multi-gigabyte file.
SYNC_CPU = 2.0
SYNC_MEMORY_MIB = 4096
SYNC_TIMEOUT_S = 1800
#: The job subprocess stops before the provider-side timeout ends the call.
JOB_GRACE_S = 30
#: The input names that may hold a ComfyUI graph for the CPU preflight.
GRAPH_INPUTS = ("source", "companion")

PAYLOAD_SCHEMA = "astrid.cloud_tools.job/v1"
RESULT_SCHEMA = "astrid.cloud_tools.result/v1"
CHECK_SCHEMA = "astrid.cloud_tools.check/v1"
MANIFEST_NAME = "manifest.json"
JOB_NAME = "job.json"
COMFY_ROOT = "/comfy"
VIBECOMFY_ROOT = "/vibecomfy"
RUNTIME_ROOT = "/astrid-runtime"
#: The engine's own interpreter. ``modal.Image.pip_install`` renders ``python -m pip install``:
#: Modal's *base* interpreter, the one the SDK's ``modal_proto`` modules are generated for. The
#: recipe's engine — torch, ComfyUI and the lock's ``protobuf==3.19.6`` — is installed into this
#: venv and nowhere else, so no engine install can move a package Modal imports at container start.
#:
#: The venv is created *without* ``--system-site-packages``, and ``PATH``/``VIRTUAL_ENV`` are never
#: rewritten: a command that wants the engine names :data:`ENGINE_PYTHON`, and every other process
#: in the container keeps the base interpreter and its own packages.
ENGINE_VENV = "/opt/astrid-engine-venv"
ENGINE_PYTHON = f"{ENGINE_VENV}/bin/python"
#: Where the image puts the mounted package and the checkout-root files the container imports with it.
SITE_ROOT = "/root"
PROJECT_METADATA = "pyproject.toml"
#: Checkout-root files the deployed module reads while it is imported: ``astrid/version.py`` reads
#: the project metadata from ``parents[1]`` when the container has no installed ``astrid``
#: distribution, and ``astrid_commands`` reads the Runtime pin.
REPO_INPUTS = (PROJECT_METADATA, "runtime.lock.json")



def bake_command() -> str:
    """The image-build step that writes ``/astrid-baked`` inside the built image.

    The interpreter is named literally, never as ``sys.executable``: this string is a Dockerfile
    ``RUN`` inside a Linux build layer, while ``sys.executable`` is the *host's* interpreter (on
    macOS, a virtualenv path that does not exist in the image). Every other use of
    ``sys.executable`` in this module is evaluated inside the container, where it is the right
    answer; this one is evaluated on the host that renders the build.

    It is :data:`ENGINE_PYTHON`, so ``bake``'s own ``sys.executable`` — the interpreter it boots
    ComfyUI with — is the engine's too.
    """
    return f"{ENGINE_PYTHON} -m astrid.packs.cloud_tools.bake"


def engine_venv_command() -> str:
    """The one build step that creates the engine's own interpreter.

    The official ``python`` base carries ``ensurepip``, so the venv starts with its own ``pip`` and
    — deliberately — with no ``--system-site-packages``: the engine's ``protobuf==3.19.6`` is in
    the venv and never in the base interpreter Modal imports ``modal_proto.api_pb2`` with.
    """
    return f"python -m venv {ENGINE_VENV}"


def engine_pip_command(*requirements: str, index_url: str | None = None,
                       constraints: str | None = None) -> str:
    """One install layer, rendered for the engine's own interpreter.

    ``modal.Image.pip_install`` renders ``python -m pip install`` — Modal's base interpreter. The
    recipe's wheels belong in :data:`ENGINE_VENV`, so its layers are rendered here with the same
    requirements, the same index and the same constraints ``pip_install`` would have emitted, in
    the same (sorted) order, against :data:`ENGINE_PYTHON` instead.

    One line: ``modal.Image.run_commands`` renders each step as a Dockerfile ``RUN``, and a newline
    inside one would end the instruction early.
    """
    options = [f"--index-url {shlex.quote(index_url)}"] if index_url is not None else []
    if constraints is not None:
        options.append(f"-c {constraints}")
    return " ".join([ENGINE_PYTHON, "-m", "pip", "install", shlex.join(sorted(requirements)),
                     *options])


def engine_install(command: str) -> str:
    """One rendered install step, with its ``pip`` run by the engine's own interpreter.

    ``pinning.requirements_filter_command`` renders the filter-and-install step for the pod path,
    where the ``pip`` on ``PATH`` *is* the engine's. In this image the engine is the venv, so the
    rendered step is re-pointed at :data:`ENGINE_PYTHON` rather than re-rendered: the filter that
    keeps a node's requirements from moving the engine's own packages stays in one place.
    """
    return command.replace("pip install", f"{ENGINE_PYTHON} -m pip install")

#: The one platform this pack builds and runs: ``recipe.linux-cu130.json`` owns the engine image.
PLATFORM = "linux-x86_64-cu130"
#: The engine that recipe selects.
ENGINE = "comfyui"
#: The pack directory the admitted worker files are read from.
PACK_ROOT = Path(build_worker_bundle.__code__.co_filename).resolve().parent
#: Where the image seals the engine facts every later attempt reads back.
BAKED_MANIFEST_PATH = "/astrid-baked/baked-engine.json"
#: Where the image records the overlay it was baked with.
BAKED_OVERLAY_PATH = "/astrid-baked/overlay.json"
#: Where the image records the build identity a pinned call is bound to (Plan 146 DP-1).
DEPLOYMENT_MANIFEST_NAME = "deployment.json"
DEPLOYMENT_MANIFEST_PATH = f"{BAKED_DIR}/{DEPLOYMENT_MANIFEST_NAME}"
DEPLOYMENT_SCHEMA = "astrid.cloud_tools.deployment/v1"
#: The payload key the host's pinned deployment facts travel under.
DEPLOYMENT_PIN_KEY = "deployment_pin"
#: The variable an operator names an overlay by, at ``modal deploy`` time.
OVERLAY_ENV = "ASTRID_MODAL_OVERLAY"
#: The versioned refusal envelope a deployed entrypoint returns instead of a pickled exception. A
#: class only the deployed module could rebuild would surface as Modal's own deserialization
#: failure, so a refusal crosses the boundary as JSON both sides can parse.
REFUSAL_SCHEMA = "astrid.cloud_tools.refusal/v1"
#: The engine's loopback port, as the recipe starts it and the seal records it.
ENGINE_PORT = 8188
#: The attempt's progress document, inside its own job directory.
PROGRESS_NAME = "progress.json"
#: The staged worker bundle: its admitted source copy, then the bundle the job runs.
BUNDLE_SRC_NAME = "bundle-src"
BUNDLE_NAME = "bundle"
#: The image's own mount of the Agent: its build-time Python steps import it from here.
AGENT_MOUNT = "/root"
#: The host tools the engine build needs and Debian slim does not carry.
APT_PACKAGES = ("git", "ffmpeg")
#: The ComfyUI packages the engine's nodes import, pinned by the recipe's own packaged lock.
COMFY_PACKAGES = ("comfy-kitchen", "comfy-aimdo")
#: The recipe's loopback and model flags: the sealed command records the engine's own flags only.
START_TRANSPORT_FLAGS = ("--listen", "--host", "--port", "--models-directory")
#: The CPU check's own budget: its startup plus its call, then the host's stop deadline.
CHECK_STARTUP_TIMEOUT_S = STARTUP_TIMEOUT_S
CHECK_BOUND_SECONDS = CHECK_STARTUP_TIMEOUT_S + CHECK_TIMEOUT_S
CHECK_DEADLINE_SECONDS = CHECK_BOUND_SECONDS + 60


class WorkerRefusal(ValueError):
    """The payload, the image or the job's result is not what the host admitted."""


class GraphRefusal(WorkerRefusal):
    """The shipped graph names a node or a model file the deployment does not have."""


def refusal_document(message: str, *, code: str) -> bytes:
    """The one versioned refusal envelope: the worker's own words, readable by both sides."""
    return json.dumps({"schema": REFUSAL_SCHEMA, "code": code, "message": message}).encode("utf-8")


def refusal_message(document: Any) -> str | None:
    """The message of a versioned refusal envelope, or ``None`` when this is not one."""
    if not isinstance(document, Mapping) or document.get("schema") != REFUSAL_SCHEMA:
        return None
    message = document.get("message")
    return message if isinstance(message, str) and message else "the worker refused the job"


def _refusals(function: Callable[..., Any]) -> Callable[..., Any]:
    """Wrap one entrypoint so a refusal crosses the boundary as the versioned JSON envelope.

    ``WorkerRefusal`` and ``OverlayRefusal`` are classes of this pack. A deployment reached as
    ``modal deploy .../modal_worker.py`` publishes them under a module name the caller does not
    have, so a refusal raised inside the container cannot be rebuilt locally: Modal reports its own
    deserialization failure and the refusal is lost. Returning ``REFUSAL_SCHEMA`` bytes instead
    carries the worker's own text across unaltered, and any other failure returns the same envelope
    as a ``worker_error`` rather than a pickled traceback.
    """
    from astrid.packs.cloud_tools.overlay import OverlayRefusal

    @functools.wraps(function)
    def entrypoint(*args: Any, **kwargs: Any) -> Any:
        try:
            return function(*args, **kwargs)
        except (WorkerRefusal, OverlayRefusal) as exc:
            return refusal_document(str(exc), code="worker_refusal")
        except Exception as exc:  # noqa: BLE001 - every other failure still crosses as this envelope
            return refusal_document(str(exc) or type(exc).__name__, code="worker_error")

    return entrypoint


# -- image and app -----------------------------------------------------------------------------


def _torch_recipe(environment: Any) -> dict[str, Any]:
    """The engine environment's torch pins, exactly as the recipe's own final wheels name them."""
    wheels = {wheel.name: wheel for wheel in environment.final_wheels}
    missing = [name for name in ("torch", "torchvision", "torchaudio") if name not in wheels]
    if missing:
        raise WorkerRefusal(f"the {PLATFORM} recipe does not pin " + ", ".join(missing))
    cuda = PLATFORM.rsplit("-", 1)[-1]
    index_url = wheels["torch"].url.rpartition("/")[0]
    if not index_url.endswith(f"/{cuda}"):
        raise WorkerRefusal(f"the {PLATFORM} recipe's torch wheel is not served from its own {cuda} index")
    return {"version": wheels["torch"].version, "index_url": index_url,
            "packages": [f"{name}=={wheels[name].version}" for name in ("torchvision", "torchaudio")]}


def _comfy_packages(lock: str) -> list[str]:
    """The ComfyUI packages the engine's nodes import, at the versions its packaged lock pins."""
    pins = lock_pins(lock)
    missing = [name for name in COMFY_PACKAGES if name not in pins]
    if missing:
        raise WorkerRefusal("the recipe's packaged lock does not pin " + ", ".join(missing))
    return [f"{name}=={pins[name]}" for name in COMFY_PACKAGES]


def _source_patch(patch: Any, roots: Mapping[str, str]) -> dict[str, str]:
    """One recipe ``source_patches`` entry, as the image applies it, and nothing invented.

    The five fields are the recipe's own; ``replacement`` stays the package-relative path the
    recipe declares, because the image reads it from the mounted package exactly as the pod-side
    applier does. A patch naming a source this image does not install is refused here, on the host
    that renders the build, rather than inside a paid deploy.
    """
    if patch.source not in roots:
        raise WorkerRefusal(
            f"the {PLATFORM} recipe patches {patch.source!r}, which the image does not install")
    return {"source": patch.source, "path": patch.path, "sha256_before": patch.sha256_before,
            "sha256_after": patch.sha256_after, "replacement": patch.replacement}


def _start_flags(start: Any) -> list[str]:
    """The engine's own flags, without the loopback transport and model mount the seal records."""
    argv, kept, index = list(start.argv), [], 0
    if argv and argv[0].startswith("{"):
        argv = argv[1:]
    while index < len(argv):
        if argv[index] in START_TRANSPORT_FLAGS:
            index += 2
            continue
        kept.append(argv[index])
        index += 1
    if not kept or kept[0] != "main.py":
        raise WorkerRefusal(f"the {PLATFORM} recipe does not start ComfyUI's main.py")
    return kept[1:]


def image_recipe() -> dict[str, Any]:
    """The pinned engine recipe, projected to what the deployable image installs.

    ``recipe.linux-cu130.json`` owns the engine image: the same ComfyUI commit, custom
    nodes, wheels and start command the pods build. Everything the run path needs beyond
    the recipe's own projection — the ``comfy-kitchen`` and ``comfy-aimdo`` pins the
    engine's nodes import — is read from the recipe's packaged lock, so the image cannot
    drift from the engine the recipe names.
    """
    recipe = load_recipe(ENGINE, PLATFORM)
    environment = next((item for item in recipe.environments
                        if item.name == recipe.primary_environment), None)
    if environment is None or environment.requirements.packaged_lock is None:
        raise WorkerRefusal(f"the {PLATFORM} recipe declares no packaged engine environment")
    engine = next((source for source in recipe.sources if source.name == ENGINE), None)
    if engine is None:
        raise WorkerRefusal(f"the {PLATFORM} recipe pins no {ENGINE} source")
    nodes = [source for source in recipe.sources
             if PurePosixPath(source.relative_path).parent.name == "custom_nodes"]
    lock = (PACKAGE_ROOT / environment.requirements.packaged_lock.path).read_text(encoding="utf-8")
    wheels = {wheel.name: wheel.version for wheel in environment.final_wheels}
    # Where each patched source lives in this image: ComfyUI at its own root, every custom node in
    # the directory its pin names, exactly where ``engine_commands`` clones them.
    roots = {engine.name: COMFY_ROOT}
    roots.update({source.name: f"{COMFY_ROOT}/custom_nodes/{PurePosixPath(source.relative_path).name}"
                  for source in nodes})
    return {
        "base_python": ".".join(environment.python_version.split(".")[:2]),
        "apt": list(APT_PACKAGES),
        "torch": _torch_recipe(environment),
        "comfy_packages": _comfy_packages(lock),
        # The recipe's own lock, as the packages no install in this image may replace or move.
        "protected_packages": protected_pins(lock, wheels),
        "comfyui": {"repository": engine.pin.repository, "revision": engine.pin.revision},
        "custom_nodes": [{"name": PurePosixPath(source.relative_path).name,
                          "repository": source.pin.repository, "revision": source.pin.revision}
                         for source in nodes],
        "start_flags": _start_flags(recipe.start),
        "source_roots": roots,
        "source_patches": [_source_patch(patch, roots) for patch in recipe.source_patches],
    }


def engine_commands(recipe: Mapping[str, Any]) -> list[str]:
    """The shell steps that build the pinned engine: ComfyUI and its custom nodes.

    Every step runs the *engine's* interpreter (``ENGINE_PYTHON``), never Modal's base one: the
    engine and its nodes are installed into the engine's venv, and the base interpreter keeps the
    ``protobuf`` the SDK's own ``modal_proto`` is generated for.

    Every ``pip install`` is constrained to the recipe's own lock (``constraints_command`` writes
    it first). A node's ``requirements.txt`` is a request, not a decision: the engine image holds
    the lock's ``numpy``, ``protobuf``, ``transformers``, ComfyUI and torch versions, and a node
    that lists one of them — or whose transitive dependency wants another — must not move it.
    """
    comfy = recipe["comfyui"]
    commands = [
        f"git clone {comfy['repository']} {COMFY_ROOT} && git -C {COMFY_ROOT} checkout {comfy['revision']}",
        f"{ENGINE_PYTHON} -m pip install -c {CONSTRAINTS_PATH} -r {COMFY_ROOT}/requirements.txt",
    ]
    for node in recipe["custom_nodes"]:
        target = f"{COMFY_ROOT}/custom_nodes/{node['name']}"
        commands.append(f"git clone {node['repository']} {target} && git -C {target} checkout {node['revision']}")
        commands.append(engine_install(
            requirements_filter_command(target, destination="/tmp/node-reqs.txt")))
    return commands


def constraints_command(recipe: Mapping[str, Any]) -> str:
    """The one build step that writes the recipe lock's pins as the image's pip constraints.

    It runs before the first install, so the engine, its nodes, the Agent and any overlay are all
    resolved against the versions ``recipe.linux-cu130.json`` actually ships.

    It is also the image's *first* step, which runs before ``add_local_python_source`` copies the
    Agent in: the script is therefore standard-library-only and imports nothing of ``astrid``. The
    pins are written as literal data in the recipe's own order, exactly as ``pinning``'s
    ``write_constraints`` would write them, and the version gate later reads them back from the
    ``astrid`` source the image then holds.
    """
    text = "".join(f"{pin.strip()}\n" for pin in recipe["protected_packages"] if str(pin).strip())
    script = ("from pathlib import Path; "
              f"Path({CONSTRAINTS_PATH!r}).write_text({text!r}, encoding='utf-8')")
    return f"python -c {shlex.quote(script)}"


def source_patch_command(recipe: Mapping[str, Any]) -> str:
    """The one build step that applies the recipe's declared source patches, in the recipe's order.

    It runs after the engine's sources and packages are installed and before anything is sealed or
    baked, so the baked engine is the patched one. A target that does not hold its pinned pre-patch
    digest fails the build: a patch written for another revision must never leave an engine that
    merely looks patched.
    """
    patches = json.dumps(list(recipe["source_patches"]), sort_keys=True)
    roots = json.dumps(dict(recipe["source_roots"]), sort_keys=True)
    script = ("from astrid.packs.cloud_tools.pinning import apply_source_patches; "
              f"apply_source_patches({patches}, {roots})")
    return f"python -c {shlex.quote(script)}"


def verify_pins_command(recipe: Mapping[str, Any]) -> str:
    """The one build step that refuses an image whose engine is not its recipe lock's versions.

    It runs after every install the image makes — the engine's, its nodes', the Agent's and any
    overlay's — and before the image is sealed, so a layer that moved a pinned package is a failed
    build rather than a deployment nobody can reason about.

    It reads the versions the *engine's* interpreter holds (``ENGINE_PYTHON``), because that is the
    interpreter the engine's packages were installed into and the one a run starts ComfyUI with.
    """
    script = ("from astrid.packs.cloud_tools.pinning import verify_versions; "
              f"verify_versions({list(recipe['protected_packages'])!r})")
    return f"{ENGINE_PYTHON} -c {shlex.quote(script)}"


def astrid_commands() -> list[str]:
    """The shell steps that install the Agent's pinned Runtime and VibeComfy sources.

    The Runtime sources are installed for *both* interpreters, always ``--no-deps``. Modal imports
    this very module with the base interpreter before any container starts, and ``astrid.core``
    imports ``runtime_protocol`` from these sources at module scope, so the base interpreter is not
    free to go without them; the engine runs the Agent itself and needs them too. ``--no-deps`` is
    what makes either install safe: it adds these two source trees and can never move a package the
    base image already ships — which is exactly how the recipe lock's ``protobuf`` broke the boot.
    """
    from astrid.core.foundation.paths import REPO_ROOT

    runtime = json.loads((REPO_ROOT / "runtime.lock.json").read_text(encoding="utf-8"))["source_commit"]
    vibecomfy = json.loads(
        (REPO_ROOT / "astrid/packs/vibecomfy/pins.json").read_text(encoding="utf-8")
    )["sources"]["vibecomfy"]["revision"]
    sources = f"{RUNTIME_ROOT} {RUNTIME_ROOT}/packages/python"
    return [
        f"git clone https://github.com/banodoco/astrid-runtime {RUNTIME_ROOT} && git -C {RUNTIME_ROOT} checkout {runtime}"
        # The base interpreter first: it is the one that imports this module, so a build that
        # installed the Agent for the engine alone would not even start a container to fail in.
        f" && python -m pip install --no-deps {sources}"
        f" && {ENGINE_PYTHON} -m pip install --no-deps {sources}",
        f"git clone https://github.com/banodoco/VibeComfy {VIBECOMFY_ROOT}"
        f" && git -C {VIBECOMFY_ROOT} checkout {vibecomfy}",
    ]


def baked_manifest_command(recipe: Mapping[str, Any]) -> str:
    """The one build step that seals the image's engine facts for every later attempt.

    It runs after the engine, its packages and the Agent are installed, so the seal records
    what the image really holds: the interpreter that starts ComfyUI, the engine's own flags
    and the mount its models come from. A run reads that seal back and never re-derives it.

    It is :data:`ENGINE_PYTHON`, so the ``sys.executable`` it records is the engine's own: a
    bare ``python`` in a ``RUN`` is Modal's base interpreter, which holds none of the engine's
    packages, and preparation starts ComfyUI with whatever this step recorded. A container
    booted from such a seal dies on the first import (``sqlalchemy``, ``alembic``) before it
    ever answers on its loopback port, for every job, however valid the call.
    """
    script = (
        "import sys; from pathlib import Path; "
        "from astrid.core.generation.baked_preparation import write_baked_manifest; "
        f"write_baked_manifest(Path({BAKED_MANIFEST_PATH!r}), comfy_root=Path({COMFY_ROOT!r}), "
        f"models_root=Path({MODELS_MOUNT!r}), platform={PLATFORM!r}, port={ENGINE_PORT}, "
        f"argv=[sys.executable, 'main.py', *{list(recipe['start_flags'])!r}])"
    )
    return (f"mkdir -p {MODELS_MOUNT} {PurePosixPath(BAKED_MANIFEST_PATH).parent} && "
            f"{ENGINE_PYTHON} -c {shlex.quote(script)}")


def overlay_marker_command(overlay: Mapping[str, Any]) -> str:
    """The one build step that records the overlay this image was baked with.

    It runs after the engine is sealed, on the overlay's own image, and writes the same two digests
    the host computes from the profile: the record cannot drift from the layers beneath it.
    """
    from astrid.packs.cloud_tools.overlay import overlay_marker

    marker = json.dumps(overlay_marker(overlay), sort_keys=True, indent=2) + "\n"
    script = (f"from pathlib import Path; p = Path({BAKED_OVERLAY_PATH!r}); "
              f"p.parent.mkdir(parents=True, exist_ok=True); "
              f"p.write_text({marker!r}, encoding='utf-8')")
    return f"python -c {shlex.quote(script)}"


def image_build_identity(recipe: Mapping[str, Any],
                         overlay: Mapping[str, Any] | None = None) -> dict[str, str]:
    """The build identity this image records about itself (Plan 146 DP-1).

    It is the four image fields a call is bound to: the base engine revision the recipe pins,
    the recipe platform, the overlay's image (code) digest and the GPU the function requests.
    A ``build_identity`` is the key a deployment pin is filed under, so a build that changes any
    one of these — a different overlay, a different engine revision, a different GPU — is a
    different, separately-approved build.

    ``overlay_code_digest`` carries the ``sha256:`` prefix every sealed digest in the registry
    and the build commitment uses; ``overlay_code_digest`` itself returns the bare hex.
    """
    from astrid.packs.cloud_tools.overlay import OVERLAY_SCHEMA, overlay_code_digest

    nodes = overlay["custom_nodes"] if overlay is not None else recipe["custom_nodes"]
    document = {"schema": OVERLAY_SCHEMA, "name": (overlay or {}).get("name") or "base",
                "custom_nodes": list(nodes), "models": []}
    return {
        "base_engine_revision": recipe["comfyui"]["revision"],
        "recipe": PLATFORM,
        "overlay_code_digest": "sha256:" + overlay_code_digest(document),
        "gpu": GPU,
    }


def deployment_manifest_command(recipe: Mapping[str, Any],
                                overlay: Mapping[str, Any] | None = None) -> str:
    """The one build step that records the build identity inside ``/astrid-baked``.

    It runs after the engine is sealed and the overlay is layered, so the identity it records is
    exactly the image the worker runs; the worker attests it before any GPU work or model load.
    """
    marker = json.dumps({"schema": DEPLOYMENT_SCHEMA, "build_identity": image_build_identity(recipe, overlay)},
                        sort_keys=True, indent=2) + "\n"
    script = (f"from pathlib import Path; p = Path({DEPLOYMENT_MANIFEST_PATH!r}); "
              f"p.parent.mkdir(parents=True, exist_ok=True); "
              f"p.write_text({marker!r}, encoding='utf-8')")
    return f"python -c {shlex.quote(script)}"


def worker_image(recipe: Mapping[str, Any] | None = None,
                 overlay: Mapping[str, Any] | None = None) -> "modal.Image":
    """The image both functions run from: the pinned engine, plus the Agent that runs the job.

    The Agent's sources, its ``pyproject.toml`` and its ``runtime.lock.json`` are added with
    ``copy=True`` so the build can keep going after them: the engine is sealed last, once the
    image holds everything a run imports. An ``overlay`` layers its own custom nodes *after* the
    recipe's engine and pip layers and before the Agent's sources are copied in, so naming an
    overlay never rebuilds — or re-resolves — the engine ``recipe.linux-cu130.json`` owns.

    The engine lives in its own venv (``ENGINE_VENV``): every layer ``pip_install`` used to render
    against Modal's base interpreter is rendered against ``ENGINE_PYTHON`` instead, and the base
    interpreter is given the Agent's runtime requirements unconstrained. That separation is what
    keeps Modal's own ``protobuf`` — the one ``modal_proto.api_pb2`` is imported with when the
    container starts — out of reach of the recipe lock's ``protobuf==3.19.6``.

    Three steps run after every install and before the seal: the recipe's declared source patches
    are applied in its own order, the recipe lock's versions are verified against the engine's
    interpreter, and the bake captures the patched engine. A build whose engine is not the recipe's
    fails there, closed, rather than deploying an environment nobody can reason about.
    """
    from importlib.metadata import requires

    from packaging.requirements import Requirement

    from astrid.core.foundation.paths import REPO_ROOT

    recipe = image_recipe() if recipe is None else recipe
    torch = recipe["torch"]
    checkout = Path(REPO_ROOT)
    # ``fastapi[all]`` and ``runpod`` are the host's own dependencies: the container reaches the
    # engine's HTTP surface from outside and never runs the host, so installing them here would only
    # re-resolve the engine's own pins. Every other runtime requirement of the project's metadata is
    # installed, ``extra ==`` markers excluded because an extra is not part of a runtime image.
    dependencies = [
        requirement for requirement in requires("astrid") or []
        if "extra ==" not in requirement
        and Requirement(requirement).name.lower() not in {"fastapi", "runpod"}
    ]
    image = (
        modal.Image.debian_slim(python_version=recipe["base_python"])
        .env({"VIBECOMFY_HEADLESS": "1", "PYTHONPATH": f"{AGENT_MOUNT}:{VIBECOMFY_ROOT}",
              "ASTRID_VIBECOMFY_CHECKOUT": VIBECOMFY_ROOT})
        .apt_install(*recipe["apt"])
        # The engine's own interpreter, then the recipe's wheel layers: the same order and the same
        # three layers ``pip_install`` used to render, but run by ``ENGINE_PYTHON``. Nothing here
        # touches the base interpreter, whose ``protobuf`` the container's first import needs.
        .run_commands(engine_venv_command())
        .run_commands(engine_pip_command(f"torch=={torch['version']}", *torch["packages"],
                                         index_url=torch["index_url"]))
        .run_commands(engine_pip_command(*recipe["comfy_packages"]))
        # The recipe's own lock is written as constraints before the first constrained install, so
        # nothing the engine, its nodes or an overlay installs can move a package the recipe pins.
        .run_commands(constraints_command(recipe), *engine_commands(recipe), *astrid_commands())
        # The Agent's runtime requirements, into the engine's interpreter too — the run subprocess
        # is ``ENGINE_PYTHON -m astrid``, so it imports them — and still ``-c``: they resolve
        # against the versions the engine is pinned to and can never move one.
        .run_commands(engine_pip_command(*dependencies, constraints=CONSTRAINTS_PATH))
        # The base interpreter — the one Modal imports this module, ``modal_proto`` and the SDK
        # with — gets the same requirements *unconstrained*: ``-c`` here would install the engine
        # lock's ``protobuf==3.19.6`` over Modal's own and crash the container at import.
        .pip_install(*dependencies)
    )
    if overlay is not None:
        from astrid.packs.cloud_tools.overlay import overlay_commands

        image = image.run_commands(*overlay_commands(overlay))
    image = (
        # Ignoring bytecode and caches keeps the mount to the package's own files: the default
        # matcher would drop every non-``.py`` resource the pack reads at run time.
        image.add_local_python_source(
            "astrid",
            ignore=["**/__pycache__/**", "**/*.pyc", "**/*.pyo", "**/.pytest_cache/**"],
            copy=True,
        )
        .add_local_file(str(checkout / "pyproject.toml"), f"{AGENT_MOUNT}/pyproject.toml", copy=True)
        .add_local_file(str(checkout / "runtime.lock.json"), f"{AGENT_MOUNT}/runtime.lock.json", copy=True)
        # The recipe's patches are applied, and the lock's versions verified, once every install
        # above has run and before anything is sealed or baked: the engine the image bakes is the
        # patched one, and a layer that moved a pinned package fails the build here.
        .run_commands(source_patch_command(recipe), verify_pins_command(recipe))
        .run_commands(baked_manifest_command(recipe), bake_command())
    )
    if overlay is not None:
        image = image.run_commands(overlay_marker_command(overlay))
    # The deployment manifest is sealed last: after the engine and any overlay, it records exactly
    # the build this image is, which is what a pinned call is bound to and the worker attests.
    return image.run_commands(deployment_manifest_command(recipe, overlay))


def deployable_image() -> "modal.Image":
    """The image ``modal deploy`` builds: the recipe's own layers, plus the overlay an operator names.

    ``ASTRID_MODAL_OVERLAY`` is a profile name (``profiles/<name>.json``) or a path to an overlay
    document. Unset — the shipped state — this is exactly the recipe's image.
    """
    from astrid.packs.cloud_tools.overlay import load_overlay

    source = os.environ.get(OVERLAY_ENV, "").strip()
    return worker_image(overlay=load_overlay(source) if source else None)


app = modal.App(APP_NAME, tags=APP_TAG)
#: One shared image: both functions run the same sealed engine, and ``modal deploy`` builds it once.
image = deployable_image() if modal.is_local() else None
weights = modal.Volume.from_name(VOLUME)


# -- payload: host side -------------------------------------------------------------------------


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for block in iter(lambda: source.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def deployment_pin(deployment: Mapping[str, Any]) -> dict[str, Any]:
    """The pinned deployment facts one job is bound to, as the worker attests them (Plan 146 DP-1).

    Only the sealed facts travel: the approved image, the manifest digest, the sealed projection
    digest and the build identity. The worker compares them to the image it really runs and refuses
    a mismatch before any GPU work, so a build swapped under a live approval cannot run silently.
    """
    identity = deployment.get("build_identity")
    return {
        "image_id": deployment.get("image_id"),
        "baked_manifest_sha256": deployment.get("baked_manifest_sha256"),
        "object_info_sha256": deployment.get("object_info_sha256"),
        "build_identity": dict(identity) if isinstance(identity, Mapping) else None,
    }


def ship_job(job: Any, staging: Path | None = None, *,
             deployment: Mapping[str, Any] | None = None) -> bytes:
    """Build the payload of one admitted job: its worker document with every file shipped by digest.

    The same shipping the RunPod machine does: file inputs are remapped to worker paths and recorded
    in ``admission.file_sha256``, the entry archive becomes the job's public inputs, and the pack
    selection ships for the container-side run to resolve the entry from. A pinned ``deployment``
    travels with the job (Plan 146 DP-1) so the worker attests the image it runs before any GPU work.
    """
    from astrid.core.generation.job_inputs import read_archive
    from astrid.core.generation.settings import model_trust_unchanged

    body = job.worker_document()
    if deployment is not None:
        body[DEPLOYMENT_PIN_KEY] = deployment_pin(deployment)
    admission = body.get("admission")
    files = {name: Path(str(value)) for name, value in job.inputs.items() if name in job.files}
    own_staging = staging is None
    staging = Path(staging or Path(job.scratch) / "machine")
    staging.mkdir(parents=True, exist_ok=True)
    shipped: dict[str, Path] = {}

    def admit(local: Path, remote: str, name: str | None = None) -> str:
        if local.is_symlink() or not local.is_file():
            raise WorkerRefusal(f"job file is not a regular file: {name or local.name}")
        digest = _sha256(local)
        if admission is not None:
            if name is not None and digest != admission["input_identity"][name]:
                raise WorkerRefusal(f"job input {name!r} differs from its admitted digest")
            admission["file_sha256"][remote] = digest
        shipped[remote] = local
        return remote

    for name, local in sorted(files.items()):
        if name == "entry_inputs":  # this host-side envelope becomes the job's public inputs below
            continue
        body["execution"][name] = admit(local, f"{JOB_ROOT}/in/{name}{''.join(local.suffixes)[-16:]}", name)
    if job.entry and "entry_inputs" in files:
        archive = files["entry_inputs"]
        body["inputs"] = read_archive(archive, staging / "entry-inputs",
                                      map_file=lambda member: admit(member, f"{JOB_ROOT}/in/entry-{member.name}"))
        if admission is not None and _sha256(archive) != admission["input_identity"]["entry_inputs"]:
            raise WorkerRefusal("job entry inputs changed during staging")
    body["generation_settings"] = {"models": {"trust_unchanged": model_trust_unchanged()}}
    selection, _ = build_selection(job.entry, staging)
    admit(selection, f"{JOB_ROOT}/{SELECTION_NAME}")
    try:
        return pack_payload(body, shipped)
    finally:
        # The payload is in memory; the host's own staging directory leaves nothing behind in the job scratch.
        if own_staging:
            shutil.rmtree(staging, ignore_errors=True)


def pack_payload(job: Mapping[str, Any], files: Mapping[str, Path] | None = None, *,
                  root: str = JOB_ROOT) -> bytes:
    """Encode the envelope: the final worker document, its digest, and the shipped files by path."""
    digests = (job.get("admission") or {}).get("file_sha256") or {}
    encoded: dict[str, str] = {}
    total = 0
    for remote, local in sorted((files or {}).items()):
        if not remote.startswith(root + "/") or remote not in digests:
            raise WorkerRefusal(f"shipped file has no admitted worker path: {remote}")
        size = local.stat().st_size
        if size > DEFAULT_LIMITS.max_file_bytes or total + size > DEFAULT_LIMITS.max_total_bytes:
            raise LimitError("job files exceed the transfer limits")
        total += size
        encoded[remote] = base64.b64encode(local.read_bytes()).decode("ascii")
    if len(encoded) > DEFAULT_LIMITS.max_files:
        raise LimitError("job files exceed the transfer limits")
    return json.dumps({"schema": PAYLOAD_SCHEMA, "root": root, "worker_sha256": MachineJob.worker_digest(job),
                       "job": job, "files": encoded}, sort_keys=True).encode("utf-8")


# -- payload: container side ----------------------------------------------------------------------


def stage_job(payload: bytes, root: Path | None = None) -> dict[str, Any]:
    """Decode the envelope under ``root``, refusing a file or a digest that is not the admitted one.

    Returns the worker document, its digest and the paths of ``job.json`` and ``out``.
    """
    try:
        envelope = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise WorkerRefusal("payload is not a JSON envelope") from exc
    if not isinstance(envelope, dict) or envelope.get("schema") != PAYLOAD_SCHEMA:
        raise WorkerRefusal(f"payload is not an {PAYLOAD_SCHEMA} envelope")
    job, files, base = envelope.get("job"), envelope.get("files"), envelope.get("root")
    if not isinstance(job, dict) or not isinstance(files, dict) or not isinstance(base, str):
        raise WorkerRefusal("payload is missing its job, files or root")
    digest = envelope.get("worker_sha256")
    if not isinstance(digest, str) or MachineJob.worker_digest(job) != digest:
        raise WorkerRefusal("payload job does not match its worker digest")
    admission = job.get("admission")
    digests = admission.get("file_sha256") if isinstance(admission, dict) else None
    if not isinstance(digests, dict):
        raise WorkerRefusal("payload job has no admitted file digests")
    home = Path(root or base)
    for remote, encoded in files.items():
        if not isinstance(remote, str) or not isinstance(encoded, str) or remote not in digests:
            raise WorkerRefusal("payload carries a file the job did not admit")
        relative = PurePosixPath(remote).relative_to(PurePosixPath(base)).as_posix()
        try:
            data = base64.b64decode(encoded, validate=True)
        except ValueError as exc:
            raise WorkerRefusal(f"payload file is not base64: {remote}") from exc
        if hashlib.sha256(data).hexdigest() != digests[remote]:
            raise WorkerRefusal(f"payload file does not match its admitted digest: {remote}")
        target = safe_join(home, relative)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    if set(files) != set(digests):
        raise WorkerRefusal("payload is missing an admitted file")
    job_file = home / JOB_NAME
    job_file.write_bytes(json.dumps(job, sort_keys=True, indent=2).encode("utf-8") + b"\n")
    return {"job": job, "worker_sha256": digest, "job_file": job_file, "out": home / "out"}


def stage_worker_bundle(source: Path, destination: Path, manifest: Any = None) -> Any:
    """Copy the admitted worker files into ``source`` and rebuild the bundle at ``destination``.

    The image ships the pack directory, not a bundle: the worker stages exactly the files
    ``worker-manifest.json`` declares and re-admits them by digest, so a run never executes
    a file the manifest does not cover.
    """
    manifest = manifest if manifest is not None else load_worker_manifest()
    source = Path(source)
    for entry in manifest.files.entries:
        target = safe_join(source, entry.path)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(PACK_ROOT / entry.path, target)
    return build_worker_bundle(source, destination, manifest)


def unpack_selection(staged: Mapping[str, Any], root: Path) -> dict[str, str]:
    """Unpack the shipped pack selection and return the environment that points the run at it.

    The run resolves its entry from the selection alone: the mount it unpacks into carries the
    empty ``packs``, ``entries`` and ``no-user-packs`` roots the pod-side layout describes, so
    nothing installed in this image or in a user's home is ever reached.
    """
    archive = root / SELECTION_NAME
    if not archive.is_file():
        return {}
    selection = root / "selection"
    for name in ("packs", "entries", "no-user-packs"):
        (selection / name).mkdir(parents=True, exist_ok=True)
    with tarfile.open(archive) as handle:
        handle.extractall(selection, filter="data")
    environment = {}
    for item in shlex.split(selection_env(str(root))):
        name, _, value = item.partition("=")
        environment[name] = value
    return environment


def generation_env(staged: Mapping[str, Any], *, root: Path) -> dict[str, str]:
    """The environment one run subprocess is given: engine-first, and never Modal's own paths.

    ``PATH`` names the engine venv's ``bin`` first, so ``python``, ``pip`` and every tool a custom
    node shells out to are the engine's. ``PYTHONPATH`` is written out rather than inherited: the
    interpreter Modal starts this module with carries its own package paths (``/pkg/...``, the
    SDK's dependencies), and a node must never import its dependencies from the base interpreter's
    site-packages — the engine's ``protobuf==3.19.6`` is the one the run is pinned to.
    """
    return {**os.environ, **unpack_selection(staged, root),
            "PATH": f"{ENGINE_VENV}/bin:{os.environ.get('PATH', '')}",
            "PYTHONPATH": f"{AGENT_MOUNT}:{VIBECOMFY_ROOT}",
            PREPARATION_ENV: BAKED, BAKED_MANIFEST_ENV: BAKED_MANIFEST_PATH,
            PROGRESS_PATH_ENV: str(root / PROGRESS_NAME),
            MachineJob.WORKER_DIGEST_ENV: staged["worker_sha256"]}


def generation_argv(job: Mapping[str, Any], *, root: Path) -> list[str]:
    """The one container-side invocation: the same local run the controller would do.

    The interpreter is the engine's (``ENGINE_PYTHON``), never ``sys.executable``: the module
    running here is the base interpreter Modal started, and the run must be the engine's — its
    torch, its ComfyUI and the recipe lock's ``protobuf``.
    """
    argv = [ENGINE_PYTHON, "-m", "astrid", "generate", job.get("entry") or WORKFLOW_FILE_ENTRY,
            "--placement", "local", "--job", str(root / JOB_NAME), "--out", str(root / "out"), "--json"]
    if job.get("mode"):
        argv += ["--mode", job["mode"]]
    return argv


def result_document(out: Path, *, process_id: int, returncode: int) -> dict[str, Any]:
    """Bundle the run's manifest and exactly its declared outputs for the host import."""
    manifest = json.loads((out / MANIFEST_NAME).read_bytes())
    if not isinstance(manifest, dict) or not isinstance(manifest.get("outputs"), list):
        raise WorkerRefusal("job wrote no manifest with outputs")
    outputs = []
    for entry in manifest["outputs"]:
        path = entry["path"]
        source = safe_join(out, path)
        if source.is_symlink() or not source.is_file():
            raise WorkerRefusal(f"manifest output is not a regular file: {path}")
        outputs.append({"path": path, "content_b64": base64.b64encode(source.read_bytes()).decode("ascii")})
    return {"schema": RESULT_SCHEMA, "manifest": manifest, "outputs": outputs,
            "process_id": process_id, "returncode": returncode}


@_refusals
def run_job(payload: bytes) -> bytes:
    """One approved generation job as a single call.

    The refusal boundary is this function itself, not an alias published beside it: Modal resolves
    a deployed function by module and name, so the container imports ``run_job`` from this module
    and nothing else. A wrapper registered under an alias would be resolved away inside the
    container, and the refusal it is meant to carry would never cross.
    """
    home = Path(JOB_ROOT)
    shutil.rmtree(home, ignore_errors=True)
    home.mkdir(parents=True)
    staged = stage_job(payload, home)
    # Fail closed before any GPU work or model load: the image this container runs must be the
    # build the host pinned (Plan 146 DP-1). Nothing below runs on a mismatch.
    attest_deployment(staged["job"])
    stage_worker_bundle(home / BUNDLE_SRC_NAME, home / BUNDLE_NAME)
    process = subprocess.Popen(
        generation_argv(staged["job"], root=home), cwd=home, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, env=generation_env(staged, root=home),
    )
    try:
        stdout, stderr = process.communicate(timeout=TIMEOUT_S - JOB_GRACE_S)
    except subprocess.TimeoutExpired:
        process.kill()
        raise WorkerRefusal(f"generation outlived its {TIMEOUT_S - JOB_GRACE_S}s") from None
    if process.returncode != 0:
        raise WorkerRefusal(f"generation exited {process.returncode}:\n"
                            f"stdout: {stdout[-2000:]}\nstderr: {stderr[-2000:]}")
    document = result_document(staged["out"], process_id=process.pid, returncode=0)
    return json.dumps(document).encode("utf-8")


# -- the deployment pin the worker attests (Plan 146 DP-1) ----------------------------------------


#: The GPU marketing names the runtime reports, longest first so ``L40S`` never reads as ``L40``.
_GPU_NAMES = ("L40S", "A100", "H100", "A10G", "A6000", "L40", "RTX 4090", "T4", "L4")
#: The default for ``gpu_device``: detect the real device. ``None`` is a real value (no device).
_DETECT_GPU = object()
#: The driver's own name query: the device the container was really given, as CUDA sees it.
GPU_NAME_PROBE = ("nvidia-smi", "--query-gpu=name", "--format=csv,noheader")
#: The engine interpreter's query, the fallback when the driver carries no usable ``nvidia-smi``.
GPU_TORCH_PROBE = "import torch; print(torch.cuda.get_device_name(0))"
#: Each probe is bounded, so a hung one can never outlive the call it was meant to gate.
GPU_NAME_PROBE_TIMEOUT_S = 15
GPU_TORCH_PROBE_TIMEOUT_S = 30


def _normalize_gpu(value: Any) -> str | None:
    """One GPU device name, as the pin names it: ``NVIDIA L40S`` -> ``L40S``."""
    text = str(value or "").strip().upper()
    if not text:
        return None
    for name in _GPU_NAMES:
        if name in text:
            return name
    return text


def one_probe_line(output: Any) -> str | None:
    """The single nonempty line of a probe's output, or ``None`` when it is empty or ambiguous."""
    text = output.decode("utf-8", "replace") if isinstance(output, bytes) else str(output or "")
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return lines[0] if len(lines) == 1 else None


def probe_gpu_name(argv: Iterable[str], timeout: float) -> str | None:
    """One bounded probe's own answer, or ``None`` for every way a probe can fail to give one."""
    try:
        completed = subprocess.run(list(argv), capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError):  # no binary, a hang, a kill: none of these is a name
        return None
    if completed.returncode != 0:
        return None
    return one_probe_line(completed.stdout)


def runtime_gpu_device() -> str | None:
    """The GPU device this container was really given, as the runtime reports it, or ``None``.

    The attestation compares this to the pin's ``build_identity.gpu``: a call placed on any other
    device is priced by a card the pin does not carry and must not run. The driver is asked first
    (``nvidia-smi``), then the engine interpreter's torch, and each is bounded: a probe that
    cannot answer promptly is a probe that failed, and ``None`` is a real value the pin must
    attest, never a skipped check.

    What the scheduler *exposed* is deliberately never read back. ``NVIDIA_VISIBLE_DEVICES`` and
    ``CUDA_VISIBLE_DEVICES`` name a device by UUID or by index, and this value is compared to a
    marketing name: an environment variable read as a name would let a container on the wrong card
    attest the pin it was not placed on, which is the one failure this check exists to prevent.
    """
    name = probe_gpu_name(GPU_NAME_PROBE, GPU_NAME_PROBE_TIMEOUT_S)
    if name is not None:
        return name
    return probe_gpu_name([ENGINE_PYTHON, "-c", GPU_TORCH_PROBE], GPU_TORCH_PROBE_TIMEOUT_S)


def read_deployment_manifest(baked_dir: str | Path = BAKED_DIR) -> dict[str, Any]:
    """Read the build identity the image sealed at ``/astrid-baked/deployment.json``."""
    path = Path(baked_dir) / DEPLOYMENT_MANIFEST_NAME
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise WorkerRefusal(f"the image sealed no deployment manifest at {path}") from exc
    except (OSError, ValueError) as exc:
        raise WorkerRefusal(f"the image's deployment manifest at {path} is unreadable: {exc}") from exc
    if not isinstance(document, Mapping) or document.get("schema") != DEPLOYMENT_SCHEMA:
        raise WorkerRefusal(f"the image's deployment manifest at {path} is not an {DEPLOYMENT_SCHEMA}")
    return dict(document)


def attest_deployment(job: Mapping[str, Any], *, baked_dir: str | Path = BAKED_DIR,
                      gpu_device: Any = _DETECT_GPU) -> dict[str, Any]:
    """Attest the running image against the pinned deployment, or refuse (Plan 146 DP-1).

    Called before any GPU workflow work or model load, so a mismatch guarantees zero silent
    execution: the container has already started (and is billable), and that is the only cost a
    refused call incurs. Every check is fail-closed — a missing manifest, an unreadable seal or an
    unknown GPU is a refusal, never a silently skipped check.
    """
    pin = job.get(DEPLOYMENT_PIN_KEY) if isinstance(job, Mapping) else None
    if not isinstance(pin, Mapping):
        raise WorkerRefusal("the job carries no pinned deployment; refusing before any GPU work")
    identity = pin.get("build_identity")
    if not isinstance(identity, Mapping) or not identity:
        raise WorkerRefusal("the job's pinned deployment names no build identity; refusing")
    # (1) The engine manifest this image holds is the one the pin approved.
    manifest_path = Path(baked_dir) / PurePosixPath(BAKED_MANIFEST_PATH).name
    observed = baked_manifest_seal(baked_dir=baked_dir)
    if observed is None:
        raise WorkerRefusal(f"the image holds no baked engine manifest at {manifest_path}")
    if observed != pin.get("baked_manifest_sha256"):
        raise WorkerRefusal(
            f"the running image's baked engine manifest is {observed}, not the approved "
            f"{pin.get('baked_manifest_sha256')}; refusing before any GPU work")
    # (2) The sealed projection and the manifest's build identity are the commitment's.
    seal = sealed_projection(baked_dir=baked_dir)
    if seal != pin.get("object_info_sha256"):
        raise WorkerRefusal(
            f"the running image sealed {seal}, not the approved {pin.get('object_info_sha256')}; "
            "refusing before any GPU work")
    manifest = read_deployment_manifest(baked_dir)
    if dict(manifest["build_identity"]) != dict(identity):
        raise WorkerRefusal(
            "the running image's build identity is not the approved one; refusing before any GPU work")
    # (3) The device this container was really given is the pinned GPU.
    device = _normalize_gpu(runtime_gpu_device() if gpu_device is _DETECT_GPU else gpu_device)
    if device != identity.get("gpu"):
        raise WorkerRefusal(
            f"the running image was given {device or 'no GPU'}, not the pinned {identity.get('gpu')}; "
            "refusing before any GPU work")
    return {"build_identity": dict(identity), "object_info_sha256": seal,
            "baked_manifest_sha256": observed, "gpu": device}


# -- build-time projection ------------------------------------------------------------------------


def bake_object_info(*, destination: str | Path = BAKED_DIR, models_root: str | Path = MODELS_MOUNT,
                     port: int = CHECK_PORT, wait_s: float = 120.0) -> dict[str, Any]:
    """Capture ``/object_info`` once, project it and seal ``/astrid-baked`` (133/M9, image build).

    The model Volume is not mounted during image build, so every model-filename dropdown is
    collapsed to :data:`~astrid.core.generation.baked_object_info.PLACEHOLDER`; live Volume
    filenames are validated separately at preflight against the ``sync_models`` inventory.
    """
    live = comfy_object_info(port, models_root=Path(models_root), wait_s=wait_s)
    normalized, provenance = normalize_object_info(live)
    root = Path(destination)
    root.mkdir(parents=True, exist_ok=True)
    (root / OBJECT_INFO_NAME).write_bytes(canonical_bytes(normalized) + b"\n")
    required = [name for name, spec in normalized.items()
                if isinstance(spec, Mapping) and isinstance(spec.get("input"), Mapping)]
    return write_baked_manifest(root / BAKED_MANIFEST_NAME,
                                object_info_sha256=object_info_sha256(normalized),
                                provenance=provenance, required_nodes=required)


# -- CPU preflight -------------------------------------------------------------------------------


class GraphDecodeError(ValueError):
    """A declared graph input's bytes cannot be read back and decoded.

    :func:`envelope_graphs` returns ``{}`` for a payload that ships no graph input; a declared
    ``source``/``companion`` input whose bytes are missing or undecodable raises this instead, so
    the CPU preflight refuses the job rather than silently shipping no graph (Plan 133 R1.5).
    """


def envelope_graphs(payload: bytes) -> dict[str, Any]:
    """The ComfyUI graphs a payload ships, by input name: JSON ``source`` or ``companion`` inputs.

    A file input ships as its worker path in ``execution``; an entry archive's public input ships as
    ``inputs``, either as that path or as an object carrying it. A payload that ships no graph input
    yields ``{}``; a declared graph input whose bytes cannot be read back raises
    :class:`GraphDecodeError`, so the preflight refuses it rather than skipping the graph silently.
    """
    try:
        envelope = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return {}
    if not isinstance(envelope, dict) or not isinstance(envelope.get("job"), dict):
        return {}
    job, files = envelope["job"], envelope.get("files")
    graphs = {}
    for name in GRAPH_INPUTS:
        value = None
        for section in ("execution", "inputs"):
            mapping = job.get(section)
            if isinstance(mapping, Mapping) and name in mapping:
                value = mapping[name]
        path = value.get("path") if isinstance(value, Mapping) else value
        if not isinstance(path, str) or not path.endswith(".json"):
            continue
        if not isinstance(files, dict) or path not in files:
            raise GraphDecodeError(f"the {name} graph input {path!r} is not among the shipped files")
        try:
            graphs[name] = json.loads(base64.b64decode(files[path], validate=True).decode("utf-8"))
        except ValueError as exc:
            raise GraphDecodeError(
                f"the {name} graph input {path!r} could not be decoded: {exc}") from exc
    return graphs


def graph_nodes(graph: Any) -> list[dict[str, Any]]:
    """The nodes of a ComfyUI graph: API format, editor format or the vibe v2 custody format."""
    if not isinstance(graph, dict):
        return []
    nodes = graph.get("nodes")
    if all(isinstance(node, dict) and "class_type" in node for node in graph.values()):  # API format
        return list(graph.values())
    if isinstance(nodes, dict):
        return [node for node in nodes.values() if isinstance(node, dict)]
    if isinstance(nodes, list):
        return [node for node in nodes if isinstance(node, dict)]
    custody = graph.get("custody")
    scopes = custody.get("scopes") if isinstance(custody, dict) else None
    if isinstance(scopes, list):
        return [node for scope in scopes if isinstance(scope, dict)
                for node in (scope.get("nodes") or []) if isinstance(node, dict)]
    return []


_UPLOAD_META_KEYS = ("image_upload", "audio_upload", "video_upload")
_USER_MEDIA_NODES = frozenset({
    "LoadImage", "LoadImageMask", "LoadAudio", "LoadVideo",
    "VHS_LoadVideo", "VHS_LoadVideoPath", "VHS_LoadAudio", "VHS_LoadAudioUpload",
})


def _is_model_input(kind: str, spec: Any) -> bool:
    if kind in _USER_MEDIA_NODES:
        return False
    if not (isinstance(spec, list) and spec):
        return False
    meta = spec[1] if len(spec) > 1 and isinstance(spec[1], Mapping) else None
    if meta and any(meta.get(key) for key in _UPLOAD_META_KEYS):
        return False
    options = spec[0]
    return isinstance(options, list) and bool(options) and any(
        option == PLACEHOLDER or "." in str(option) for option in options)


def graph_problems(graph: Any, object_info: Mapping[str, Any], files: set[str]) -> list[str]:
    """Refuse a graph whose nodes or model files the deployment does not have."""
    problems = []
    basenames = {PurePosixPath(path).name for path in files}
    for index, node in enumerate(graph_nodes(graph)):
        kind = node.get("class_type")
        if kind not in object_info:
            problems.append(f"node {index} names unknown class_type {kind!r}")
            continue
        required = (object_info[kind].get("input") or {}).get("required") or {}
        inputs = node.get("inputs") or {}
        for name, spec in required.items():
            if _is_model_input(kind, spec):
                value = inputs.get(name)
                if isinstance(value, str) and value not in spec[0] and value not in files and value not in basenames:
                    problems.append(f"node {index} ({kind}) names missing {name} {value!r}")
    return problems


def list_models(root: Path) -> set[str]:
    """Every regular file under the models Volume, relative to its mount.

    A hidden path is never a model the engine can load: the sync function stages its downloads
    under the volume's own ``.tmp`` directory, so skipping hidden components keeps a
    half-downloaded checkpoint out of the listing a graph is checked against.
    """
    found = set()
    for path in Path(root).rglob("*"):
        if path.is_symlink() or not path.is_file():
            continue
        relative = path.relative_to(root)
        if any(part.startswith(".") for part in relative.parts):
            continue
        found.add(relative.as_posix())
    return found

def comfy_object_info(port: int = CHECK_PORT, *, models_root: Path | None = None, wait_s: float = 120.0) -> dict[str, Any]:
    """Start ComfyUI on the CPU, read its ``/object_info`` and stop it.

    The read uses the Agent's audited ComfyUI HTTP opener rather than a raw ``urlopen``: it refuses
    redirects and bypasses environment proxies on this literal loopback leg, so the walk of a
    starting engine keeps the same transport policy the host uses for every other ComfyUI request.
    """
    from astrid.core.generation.backends.comfy_target import open_comfy_http

    command = [sys.executable, "main.py", "--cpu", "--listen", "127.0.0.1", "--port", str(port),
               "--disable-comfy-compiler", "--models-directory", str(models_root or MODELS_MOUNT)]
    with subprocess.Popen(command, cwd=COMFY_ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as server:
        try:
            deadline = time.monotonic() + wait_s
            request = urllib.request.Request(f"http://127.0.0.1:{port}/object_info",
                                             headers={"Accept": "application/json"}, method="GET")
            while True:
                try:
                    with open_comfy_http(request, timeout=5) as response:
                        return json.load(response)
                except (urllib.error.URLError, OSError, ValueError):
                    if time.monotonic() > deadline:
                        raise
                    time.sleep(1.0)
        finally:
            server.terminate()
            try:
                server.wait(timeout=30)
            except subprocess.TimeoutExpired:
                server.kill()


def import_refusals(graph: Any, sealed: Mapping[str, Any]) -> list[dict[str, Any]]:
    """A node absent from the sealed projection failed CPU import at build: refuse, never spend."""
    seen, refusals = set(), []
    for node in graph_nodes(graph):
        kind = node.get("class_type")
        if isinstance(kind, str) and kind and kind not in sealed and kind not in seen:
            seen.add(kind)
            # A class absent from the sealed image is not an installable
            # Astrid pack. Inspect the active deployment before an operator
            # selects a corrected pin. Never derive an install from node text.
            refusals.append(cpu_import_failed(node=kind, pack=APP_NAME, error_class="ImportError",
                                              then_argv=["astrid", "cloud_tools", "status", "--json"]))
    return refusals


def baked_manifest_seal(*, baked_dir: str | Path = BAKED_DIR) -> str | None:
    """The digest of the image's own baked engine manifest, or ``None`` when it holds none.

    This is the seal a worker attests before any GPU work and the one a deployment pin records: the
    image's own bytes, read back from ``/astrid-baked``. It is never derived from a host file and
    never substituted with an app or function id.
    """
    path = Path(baked_dir) / PurePosixPath(BAKED_MANIFEST_PATH).name
    try:
        payload = path.read_bytes()
    except OSError:
        return None
    return "sha256:" + hashlib.sha256(payload).hexdigest()


def report_seals(report: Any) -> dict[str, str | None]:
    """The two authentic seals a check report carries, ``None`` for each it does not state.

    A caller reads a deployment's build receipts from here rather than deriving them: the report is
    the deployed image's own answer about itself, and only a well-formed seal is read back.
    """
    manifest = report.get("baked_manifest_sha256") if isinstance(report, Mapping) else None
    return {"baked_manifest_sha256": manifest if is_seal(manifest) else None,
            "object_info_sha256": report_seal(report)}


def sealed_projection(*, baked_dir: str | Path | None = None,
                      object_info: Mapping[str, Any] | None = None) -> str:
    """The deployment's own sealed projection digest: what its image manifest sealed at build.

    Inside the image this reads ``/astrid-baked``; the offline proof injects the
    projection a stand-in deployment serves, whose digest then stands in for its seal.
    """
    if object_info is not None:
        return object_info_sha256(object_info)
    return read_baked_manifest(Path(BAKED_DIR if baked_dir is None else baked_dir) / BAKED_MANIFEST_NAME)[
        "object_info_sha256"]


def report_seal(report: Any) -> str | None:
    """The sealed projection digest a check report carries, or ``None`` when the deployment reported none."""
    seal = report.get("object_info_sha256") if isinstance(report, Mapping) else None
    return seal if is_seal(seal) else None


def ships_build_commitment(payload: bytes) -> bool:
    """Whether the job a payload ships carries an admitted H3 build commitment (its execution context)."""
    try:
        envelope = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return False
    job = envelope.get("job") if isinstance(envelope, dict) else None
    execution = job.get("execution") if isinstance(job, dict) else None
    return isinstance(execution, Mapping) and isinstance(execution.get("build_execution_context"), Mapping)


def check_report(payload: bytes, *, baked_dir: str | Path = BAKED_DIR,
                 inventory: Iterable[str] | None = None, models_root: Path | None = None,
                 object_info: Mapping[str, Any] | None = None,
                 live: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """The CPU preflight, from the sealed build-time projection: never boots ComfyUI.

    ``object_info`` and ``live`` are injection seams for the offline proof; the deployed
    ``check_job`` leaves them unset and reads ``/astrid-baked`` written at image build. Model
    filenames are validated against ``inventory`` (the CPU ``sync_models`` Volume), and a live
    projection, when supplied, must equal ``sealed + inventory``.

    Every report carries ``object_info_sha256``, the seal of the deployment that ran it, read from
    its own image manifest: it is what the host binds an H3 build commitment to.
    """
    seal = sealed_projection(baked_dir=baked_dir, object_info=object_info)
    # Both seals travel with every report: the projection the H3 build commitment binds to, and the
    # digest of the image's own manifest, which is what an operator records in a deployment pin.
    manifest_seal = baked_manifest_seal(baked_dir=baked_dir)
    try:
        graphs = envelope_graphs(payload)
    except GraphDecodeError as exc:
        return {"schema": CHECK_SCHEMA, "checked": True, "problems": [str(exc)], "refusals": [],
                "object_info_sha256": seal, "baked_manifest_sha256": manifest_seal}
    if not graphs:
        return {"schema": CHECK_SCHEMA, "checked": False, "problems": [], "refusals": [],
                "object_info_sha256": seal, "baked_manifest_sha256": manifest_seal}
    sealed = object_info if object_info is not None else read_sealed_object_info(baked_dir)[1]
    files = set(inventory) if inventory is not None else list_models(Path(models_root or MODELS_MOUNT))
    problems, refusals = [], []
    if live is not None and not parity_holds(live=live, sealed=sealed, inventory=files):
        problems.append("the live object_info is not the sealed projection plus the volume inventory")
    for name, graph in sorted(graphs.items()):
        problems.extend(f"{name}: {problem}" for problem in graph_problems(graph, sealed, files))
        refusals.extend(import_refusals(graph, sealed))
    return {"schema": CHECK_SCHEMA, "checked": True, "problems": problems, "refusals": refusals,
            "object_info_sha256": seal, "baked_manifest_sha256": manifest_seal}


@_refusals
def check_job(payload: bytes) -> bytes:
    """The CPU-only preflight: read the sealed projection and report its seal; never boot ComfyUI or reach a GPU."""
    return json.dumps(check_report(payload)).encode("utf-8")


# -- CPU-only model sync -------------------------------------------------------------------------


@_refusals
def sync_models(overlay_json: str) -> bytes:
    """The CPU-only sync of one overlay's models into the mounted models Volume.

    The caller passes the overlay document itself, so a container syncs exactly what the host
    approved rather than whatever profile happens to sit beside this module in the image.
    """
    from astrid.packs.cloud_tools.overlay import sync_models as sync

    report = sync(overlay_json, root=Path(MODELS_MOUNT), commit=weights.commit)
    return json.dumps(report, sort_keys=True).encode("utf-8")


#: The deployed entrypoints. See ``_refusals``: a refusal leaves the container as the versioned
#: ``REFUSAL_SCHEMA`` JSON envelope, never as a class only this module could rebuild. Each is
#: decorated where it is defined, so the name Modal resolves in this module is the boundary itself.
run_job_entrypoint = run_job
check_job_entrypoint = check_job
sync_models_entrypoint = sync_models

#: The check carries its own startup budget, so its whole call is bounded by ``CHECK_BOUND_SECONDS``.
app.function(image=image, volumes={MODELS_MOUNT: weights}, cpu=2.0, memory=8192, timeout=CHECK_TIMEOUT_S,
             startup_timeout=CHECK_STARTUP_TIMEOUT_S, retries=RETRIES, min_containers=MIN_CONTAINERS,
             max_containers=MAX_CONTAINERS, scaledown_window=SCALEDOWN_WINDOW_S)(check_job)

app.function(image=image, volumes={MODELS_MOUNT: weights}, gpu=GPU, cpu=CPU, memory=MEMORY_MIB,
             timeout=TIMEOUT_S, startup_timeout=STARTUP_TIMEOUT_S, retries=RETRIES,
             min_containers=MIN_CONTAINERS, max_containers=MAX_CONTAINERS,
             scaledown_window=SCALEDOWN_WINDOW_S)(run_job)

#: The model sync never needs a GPU: one container, two CPUs, and a call long enough for one file.
app.function(image=image, volumes={MODELS_MOUNT: weights}, cpu=SYNC_CPU, memory=SYNC_MEMORY_MIB,
             timeout=SYNC_TIMEOUT_S, retries=RETRIES, min_containers=MIN_CONTAINERS,
             max_containers=MAX_CONTAINERS, scaledown_window=SCALEDOWN_WINDOW_S)(sync_models)


# -- host-side approval issuer --------------------------------------------------------------------


class PaidCallIssuer:
    """Writes host approvals that ``PaidCallApproval.read`` accepts, in the host's private directory."""

    def __init__(self, data_root: Path):
        from astrid.core.execution.generic_host import GenericPackHost

        self.directory = Path(data_root) / "machine-attempts"
        with GenericPackHost._open_attempt_directory(self.directory, private_root=self.directory, create=True):
            pass

    def issue(self, approval: Mapping[str, Any]) -> str:
        """Write ``approval``; return the digest the request carries as its ``approval_ref``."""
        from astrid.core.execution.generic_host import GenericPackHost
        from astrid.core.generation.placement import PaidCallApproval

        if not isinstance(approval, Mapping) or set(approval) != {field.name for field in dataclasses.fields(PaidCallApproval)}:
            raise ValueError("approval must carry exactly the approval's fields")
        record = PaidCallApproval(**dict(approval))
        validate_digest(record.provider_binding)
        validate_digest(record.request_sha256)
        record.check_bounds()
        document = dict(approval)
        reference = canonical_json_digest(document)
        with GenericPackHost._open_attempt_directory(self.directory, private_root=self.directory) as (fd, _):
            if fd is None:
                raise ValueError("the approval directory must be opened with a descriptor")
            self._write(f"{record.provider_binding}.account.json", {"account_id": record.account_id}, fd)
            self._write(f"{reference}.approval.json", document, fd)
        return reference

    @staticmethod
    def _write(name: str, body: Mapping[str, Any], fd: int) -> None:
        data = json.dumps(body, sort_keys=True, indent=2).encode("utf-8") + b"\n"
        target = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600, dir_fd=fd)
        try:
            info = os.fstat(target)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or stat.S_IMODE(info.st_mode) != 0o600:
                raise ValueError("approval record must be a private regular file")
            os.write(target, data)
        finally:
            os.close(target)

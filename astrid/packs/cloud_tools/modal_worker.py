"""The deployable Modal worker app of the ``modal`` generation machine.

``modal deploy astrid/packs/cloud_tools/modal_worker.py`` deploys two functions of the app
``astrid-cloud-tools``, tagged ``astrid``, from the image recipe pinned in ``worker-manifest.json``:

* ``run_job``: one L40S call per approved generation job. It takes an ``astrid.cloud_tools.job/v1``
  payload, verifies every shipped file against the admitted digests, rebuilds the approved worker
  bundle and runs the job the way the pod does. It returns the ``astrid.cloud_tools.result/v1``
  document the host imports. Nothing here places a paid call.
* ``check_job``: the CPU-only preflight the host runs before any GPU call. It starts ComfyUI without
  a GPU, reads its ``/object_info`` and the models Volume listing, and reports a graph that names a
  node or a model file the deployment does not have.

The host side of the pack (``extensions/generation.machine/machine.py``) builds the payload with
``ship_job`` and imports the result document. ``PaidCallIssuer`` is host-side too: it writes the
approvals ``PaidCallApproval.read`` accepts and never uses the SDK.
"""

from __future__ import annotations

import base64
import dataclasses
import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path, PurePosixPath
from typing import Any, Iterable, Mapping

import modal

from astrid.core.execution.machine_run import WORKFLOW_FILE_ENTRY, MachineJob
from astrid.core.foundation.hash import canonical_json_digest, validate_digest
from astrid.packs.cloud_tools.transfer import DEFAULT_LIMITS, LimitError, safe_join
from astrid.packs.cloud_tools.worker import (
    WorkerManifestError,
    build_worker_bundle,
    load_worker_manifest,
)
from astrid.packs.runpod.machine import SELECTION_NAME, build_selection, selection_env
from astrid.core.generation.baked_preparation import (
    BAKED_DIR,
    MANIFEST_NAME as BAKED_MANIFEST_NAME,
    OBJECT_INFO_NAME,
    PLACEHOLDER,
    canonical_bytes,
    cpu_import_failed,
    normalize_object_info,
    object_info_sha256,
    parity_holds,
    read_sealed_object_info,
    write_baked_manifest,
)

APP_NAME = "astrid-cloud-tools"
APP_TAG = {"astrid": "cloud-tools"}
JOB_FUNCTION = "run_job"
CHECK_FUNCTION = "check_job"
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
#: Where the image puts the mounted package and the checkout-root files the container imports with it.
SITE_ROOT = "/root"
PROJECT_METADATA = "pyproject.toml"
#: Checkout-root files the deployed module reads while it is imported: ``astrid/version.py`` reads
#: the project metadata from ``parents[1]`` when the container has no installed ``astrid``
#: distribution, and ``astrid_commands`` reads the Runtime pin.
REPO_INPUTS = (PROJECT_METADATA, "runtime.lock.json")



def bake_command() -> str:
    """The image-build step that writes ``/astrid-baked`` inside the built image."""
    return f"{sys.executable} -m astrid.packs.cloud_tools.bake"


class WorkerRefusal(ValueError):
    """The payload, the image or the job's result is not what the host admitted."""


class GraphRefusal(WorkerRefusal):
    """The shipped graph names a node or a model file the deployment does not have."""


# -- image and app -----------------------------------------------------------------------------


def image_recipe(manifest=None) -> dict[str, Any]:
    """Return the pinned image recipe, refusing one that cannot build."""

    def required(mapping: Mapping[str, Any], key: str, kind: type) -> Any:
        value = mapping.get(key)
        if isinstance(value, bool) or not isinstance(value, kind) or not value:
            raise WorkerManifestError(f"worker manifest image.{key} must be a non-empty {kind.__name__}")
        return value

    def strings(items: Any) -> list[str]:
        if not isinstance(items, list):
            raise WorkerManifestError("worker manifest image lists must be arrays")
        return [required({"item": item}, "item", str) for item in items]

    recipe = getattr(manifest or load_worker_manifest(), "image", None)
    if not isinstance(recipe, Mapping):
        raise WorkerManifestError("worker manifest image recipe is missing")
    torch = required(recipe, "torch", dict)
    comfy = required(recipe, "comfyui", dict)
    return {
        "base_python": required(recipe, "base_python", str),
        "apt": strings(recipe.get("apt", [])),
        "torch": {"version": required(torch, "version", str), "index_url": required(torch, "index_url", str),
                  "packages": strings(torch.get("packages", []))},
        "comfyui": {"repository": required(comfy, "repository", str), "revision": required(comfy, "revision", str)},
        "custom_nodes": [{"name": required(node, "name", str), "repository": required(node, "repository", str),
                          "revision": required(node, "revision", str)}
                         for node in [required({"node": node}, "node", dict) for node in required(recipe, "custom_nodes", list)]],
    }


def engine_commands(recipe: Mapping[str, Any]) -> list[str]:
    """The shell steps that build the pinned engine: ComfyUI and its custom nodes."""
    comfy = recipe["comfyui"]
    commands = [
        f"git clone {comfy['repository']} {COMFY_ROOT} && git -C {COMFY_ROOT} checkout {comfy['revision']}",
        f"pip install -r {COMFY_ROOT}/requirements.txt",
    ]
    for node in recipe["custom_nodes"]:
        target = f"{COMFY_ROOT}/custom_nodes/{node['name']}"
        commands.append(f"git clone {node['repository']} {target} && git -C {target} checkout {node['revision']}")
        commands.append(f"if [ -f {target}/requirements.txt ]; then pip install -r {target}/requirements.txt; fi")
    return commands


def astrid_commands() -> list[str]:
    """The shell steps that install the Agent's pinned Runtime and VibeComfy sources."""
    from astrid.core.foundation.paths import REPO_ROOT
    from astrid.core.generation.vibecomfy_dependency import VIBECOMFY_ENGINE_REVISION

    runtime = json.loads((REPO_ROOT / "runtime.lock.json").read_text(encoding="utf-8"))["source_commit"]
    return [
        f"git clone https://github.com/banodoco/astrid-runtime {RUNTIME_ROOT} && git -C {RUNTIME_ROOT} checkout {runtime}"
        f" && pip install --no-deps {RUNTIME_ROOT} {RUNTIME_ROOT}/packages/python",
        f"git clone https://github.com/banodoco/VibeComfy {VIBECOMFY_ROOT}"
        f" && git -C {VIBECOMFY_ROOT} checkout {VIBECOMFY_ENGINE_REVISION}",
    ]


def worker_image(manifest=None) -> "modal.Image":
    """The image both functions run from: the pinned engine, plus the Agent that runs the job.

    The Agent ships as local source, so the image carries the whole package, not just its ``.py``
    files: ``pyproject.toml`` (``astrid/version.py`` reads the checkout's metadata when the
    container has no installed ``astrid`` distribution) and the pack's declared resources
    (``pack.yaml``, ``worker-manifest.json``, ``docs/SKILL.md``). ``add_local_python_source``'s
    default ``ignore`` drops every file that is not ``.py``.
    """
    from importlib.metadata import requires

    from astrid.core.foundation.paths import REPO_ROOT

    recipe = image_recipe(manifest)
    torch = recipe["torch"]
    image = (
        modal.Image.debian_slim(python_version=recipe["base_python"])
        .env({"VIBECOMFY_HEADLESS": "1", "PYTHONPATH": VIBECOMFY_ROOT,
              "ASTRID_VIBECOMFY_CHECKOUT": VIBECOMFY_ROOT})
        .apt_install(*recipe["apt"])
        .pip_install(f"torch=={torch['version']}", *torch["packages"], index_url=torch["index_url"])
        .run_commands(*engine_commands(recipe), *astrid_commands())
    )
    dependencies = [requirement for requirement in requires("astrid") or [] if "extra ==" not in requirement]
    mounted = image.pip_install(*dependencies)
    for name in REPO_INPUTS:
        mounted = mounted.add_local_file(REPO_ROOT / name, f"{SITE_ROOT}/{name}")
    return mounted.add_local_python_source("astrid", ignore=[]).run_commands(bake_command())


app = modal.App(APP_NAME, tags=APP_TAG)
image = worker_image()
weights = modal.Volume.from_name(VOLUME)


# -- payload: host side -------------------------------------------------------------------------


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for block in iter(lambda: source.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def ship_job(job: Any, staging: Path | None = None) -> bytes:
    """Build the payload of one admitted job: its worker document with every file shipped by digest.

    The same shipping the RunPod machine does: file inputs are remapped to worker paths and recorded
    in ``admission.file_sha256``, the entry archive becomes the job's public inputs, and the pack
    selection ships for the container-side run to resolve the entry from.
    """
    from astrid.core.generation.job_inputs import read_archive
    from astrid.core.generation.settings import model_trust_unchanged

    body = job.worker_document()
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


def unpack_selection(staged: Mapping[str, Any], root: Path) -> dict[str, str]:
    """Unpack the shipped pack selection and return the environment that points the run at it."""
    archive = root / SELECTION_NAME
    if not archive.is_file():
        return {}
    selection = root / "selection"
    selection.mkdir(parents=True, exist_ok=True)
    with tarfile.open(archive) as handle:
        handle.extractall(selection, filter="data")
    environment = {}
    for item in selection_env(str(root)).split(" "):
        name, _, value = item.partition("=")
        environment[name] = value[1:-1] if value.startswith("'") and value.endswith("'") else value
    return environment


def generation_argv(job: Mapping[str, Any], *, root: Path) -> list[str]:
    """The one container-side invocation: the same local run the controller would do."""
    argv = [sys.executable, "-m", "astrid", "generate", job.get("entry") or WORKFLOW_FILE_ENTRY,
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


def run_job(payload: bytes) -> bytes:
    """One approved generation job as a single call."""
    home = Path(tempfile.mkdtemp(prefix="astrid-job-"))
    staged = stage_job(payload, home)
    build_worker_bundle(Path(__file__).resolve().parent, home / "bundle")
    process = subprocess.Popen(
        generation_argv(staged["job"], root=home), cwd=home, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True,
        env={**os.environ, **unpack_selection(home), MachineJob.WORKER_DIGEST_ENV: staged["worker_sha256"]},
    )
    try:
        _, stderr = process.communicate(timeout=TIMEOUT_S - JOB_GRACE_S)
    except subprocess.TimeoutExpired:
        process.kill()
        raise WorkerRefusal(f"generation outlived its {TIMEOUT_S - JOB_GRACE_S}s") from None
    if process.returncode != 0:
        raise WorkerRefusal(f"generation exited {process.returncode}: {stderr[-2000:]}")
    document = result_document(staged["out"], process_id=process.pid, returncode=0)
    return json.dumps(document).encode("utf-8")


# -- build-time projection ------------------------------------------------------------------------


def bake_object_info(*, destination: str | Path = BAKED_DIR, models_root: str | Path = MODELS_MOUNT,
                     port: int = CHECK_PORT, wait_s: float = 120.0) -> dict[str, Any]:
    """Capture ``/object_info`` once, project it and seal ``/astrid-baked`` (133/M9, image build).

    The model Volume is not mounted during image build, so every model-filename dropdown is
    collapsed to :data:`~astrid.core.generation.baked_preparation.PLACEHOLDER`; live Volume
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


def envelope_graphs(payload: bytes) -> dict[str, Any]:
    """The ComfyUI graphs a payload ships, by input name: JSON ``source`` or ``companion`` inputs.

    A file input ships as its worker path in ``execution``; an entry archive's public input ships as
    ``inputs``, either as that path or as an object carrying it.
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
        if not isinstance(path, str) or not path.endswith(".json") or not isinstance(files, dict):
            continue
        try:
            graphs[name] = json.loads(base64.b64decode(files[path], validate=True).decode("utf-8"))
        except (KeyError, ValueError):
            continue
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


def _is_model_input(options: Any) -> bool:
    """A dropdown of model filenames: real names, or the build-time ``PLACEHOLDER``."""
    return isinstance(options, list) and bool(options) and any(
        option == PLACEHOLDER or "." in str(option) for option in options)


def graph_problems(graph: Any, object_info: Mapping[str, Any], files: set[str]) -> list[str]:
    """Refuse a graph whose nodes or model files the deployment does not have."""
    problems = []
    for index, node in enumerate(graph_nodes(graph)):
        kind = node.get("class_type")
        if kind not in object_info:
            problems.append(f"node {index} names unknown class_type {kind!r}")
            continue
        required = (object_info[kind].get("input") or {}).get("required") or {}
        inputs = node.get("inputs") or {}
        for name, spec in required.items():
            if _is_model_input(spec[0] if isinstance(spec, list) and spec else None):
                value = inputs.get(name)
                if isinstance(value, str) and value not in spec[0] and value not in files:
                    problems.append(f"node {index} ({kind}) names missing {name} {value!r}")
    return problems


def list_models(root: Path) -> set[str]:
    """Every regular file under the models Volume, relative to its mount."""
    return {path.relative_to(root).as_posix() for path in root.rglob("*") if path.is_file() and not path.is_symlink()}

def comfy_object_info(port: int = CHECK_PORT, *, models_root: Path | None = None, wait_s: float = 120.0) -> dict[str, Any]:
    """Start ComfyUI on the CPU, read its ``/object_info`` and stop it."""
    command = [sys.executable, "main.py", "--cpu", "--listen", "127.0.0.1", "--port", str(port),
               "--disable-comfy-compiler", "--models-directory", str(models_root or MODELS_MOUNT)]
    with subprocess.Popen(command, cwd=COMFY_ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as server:
        try:
            deadline = time.monotonic() + wait_s
            while True:
                try:
                    with urllib.request.urlopen(f"http://127.0.0.1:{port}/object_info", timeout=5) as response:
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
            refusals.append(cpu_import_failed(node=kind, pack=APP_NAME, error_class="ImportError",
                                              then_argv=["astrid", "packs", "install", kind]))
    return refusals


def check_report(payload: bytes, *, baked_dir: str | Path = BAKED_DIR,
                 inventory: Iterable[str] | None = None, models_root: Path | None = None,
                 object_info: Mapping[str, Any] | None = None,
                 live: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """The CPU preflight, from the sealed build-time projection: never boots ComfyUI.

    ``object_info`` and ``live`` are injection seams for the offline proof; the deployed
    ``check_job`` leaves them unset and reads ``/astrid-baked`` written at image build. Model
    filenames are validated against ``inventory`` (the CPU ``sync_models`` Volume), and a live
    projection, when supplied, must equal ``sealed + inventory``.
    """
    graphs = envelope_graphs(payload)
    if not graphs:
        return {"schema": CHECK_SCHEMA, "checked": False, "problems": [], "refusals": []}
    sealed = object_info if object_info is not None else read_sealed_object_info(baked_dir)[1]
    files = set(inventory) if inventory is not None else list_models(Path(models_root or MODELS_MOUNT))
    problems, refusals = [], []
    if live is not None and not parity_holds(live=live, sealed=sealed, inventory=files):
        problems.append("the live object_info is not the sealed projection plus the volume inventory")
    for name, graph in sorted(graphs.items()):
        problems.extend(f"{name}: {problem}" for problem in graph_problems(graph, sealed, files))
        refusals.extend(import_refusals(graph, sealed))
    return {"schema": CHECK_SCHEMA, "checked": True, "problems": problems, "refusals": refusals}


def check_job(payload: bytes) -> bytes:
    """The CPU-only preflight: read the sealed projection; never boot ComfyUI or reach a GPU."""
    return json.dumps(check_report(payload)).encode("utf-8")


app.function(image=image, volumes={MODELS_MOUNT: weights}, cpu=2.0, memory=8192, timeout=CHECK_TIMEOUT_S,
             retries=RETRIES, min_containers=MIN_CONTAINERS, max_containers=MAX_CONTAINERS,
             scaledown_window=SCALEDOWN_WINDOW_S)(check_job)

app.function(image=image, volumes={MODELS_MOUNT: weights}, gpu=GPU, cpu=CPU, memory=MEMORY_MIB,
             timeout=TIMEOUT_S, startup_timeout=STARTUP_TIMEOUT_S, retries=RETRIES,
             min_containers=MIN_CONTAINERS, max_containers=MAX_CONTAINERS,
             scaledown_window=SCALEDOWN_WINDOW_S)(run_job)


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

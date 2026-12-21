"""Trusted preparation of an attempt against a sealed, pre-baked engine image.

A baked image carries the engine, its pinned source revisions and its model files.  Its build
writes one manifest (``write_baked_manifest``) that seals those facts; this module reads that
manifest back, refuses anything that no longer matches the packaged recipe, pins and seal, starts
ComfyUI on loopback only, and projects the same ``astrid.managed-engine-preparation.v1`` report the
installed-engine path produces, so every run path stays kind-agnostic.

No caller ever supplies this endpoint: the host, port and roots come from the sealed manifest, and
the only thing preparation adds to the recorded command is the loopback bind and the manifest's own
model directory.
"""
from __future__ import annotations

import hashlib
import json
import os
import platform as _platform
import re
import stat
import subprocess
import time
from concurrent.futures import CancelledError
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.request import Request

from ..foundation.paths import PACKAGE_ROOT, venv_python
from .engine_contracts import DeadlineExceeded, IntegrityError, RecipeError
from .engine_local_endpoint import DEFAULT_ENGINE, DEFAULT_PLATFORM, _valid_root
from .engine_recipe import load_recipe, recipe_digest
from .managed_preparation import SCHEMA as MANAGED_SCHEMA
from .managed_preparation import digest

BAKED_SCHEMA = "astrid.baked-engine-preparation.v1"

_LOOPBACK_HOST = "127.0.0.1"
_OBJECT_INFO = "/object_info"
# The flags preparation owns: a recorded command must not carry them itself.
_TRANSPORT_FLAGS = ("--listen", "--host", "--port", "--models-directory")
_TRANSPORT_PREFIXES = tuple(f"{flag}=" for flag in _TRANSPORT_FLAGS)
# Recorded by the image build, never re-derived by a run.
_ENVIRONMENT_KEYS = frozenset({"python", "torch", "comfy-aimdo", "comfy-kitchen"})
_MANIFEST_KEYS = frozenset({"schema", "engine", "platform", "comfy_root", "models_root",
                            "recipe_sha256", "pins_sha256", "start", "health", "environment",
                            "bundle_sha256"})
_HEALTH_KEYS = frozenset({"path", "required_nodes", "object_info_sha256"})
_START_KEYS = frozenset({"host", "port", "argv"})
_DIGEST = re.compile(r"[0-9a-f]{64}")
# Comfy class names are free-form labels (spaces included), so only shape is policed.
_CLASS_NAME = re.compile(r"\S(?:[^\x00-\x1f]{0,254}\S)?")
_PLACEHOLDER = re.compile(r"\{([a-z_]+)\}")
_MANIFEST_LIMIT = 256 * 1024
_OBJECT_INFO_LIMIT = 64 * 1024 * 1024
_POLL_INTERVAL_SECONDS = 0.25
_HEALTH_REQUEST_TIMEOUT_SECONDS = 10.0
_STOP_TIMEOUT_SECONDS = 15.0


def _packaged(path: str) -> bytes:
    """Read one packaged resource, refusing symlinks and anything outside the package."""
    root = PACKAGE_ROOT.resolve()
    target = PACKAGE_ROOT / path
    try:
        resolved = target.resolve(strict=True)
        if target.is_symlink() or not resolved.is_relative_to(root) or not resolved.is_file():
            raise IntegrityError(f"packaged resource is not a plain file: {path}")
        return resolved.read_bytes()
    except OSError as exc:
        raise IntegrityError(f"packaged resource is unavailable: {path}") from exc


def _required_nodes(nodes: Any) -> list[str]:
    """The node classes an image promises to expose, as literal class names."""
    if not isinstance(nodes, (list, tuple)) or not nodes:
        raise IntegrityError("a baked engine declares the node classes its image exposes")
    classes = list(nodes)
    for node in classes:
        if (not isinstance(node, str) or node.strip() != node
                or _CLASS_NAME.fullmatch(node) is None):
            raise IntegrityError("a baked engine node class must be a plain non-empty name")
    if len(set(classes)) != len(classes):
        raise IntegrityError("a baked engine declares each node class once")
    return classes


def _optional_digest(value: Any, where: str) -> str | None:
    """A pinned lowercase SHA-256 digest, or ``None`` when the build observed none."""
    if value is None:
        return None
    if not isinstance(value, str) or _DIGEST.fullmatch(value) is None:
        raise IntegrityError(f"{where} must be a lowercase SHA-256 digest")
    return value


def _observed_environment() -> dict[str, str | None]:
    """The build's own interpreter and package identities, as the image itself measured them."""
    from importlib.metadata import version

    def observed(distribution: str) -> str | None:
        try:
            found = version(distribution)
        except (ImportError, OSError, UnicodeDecodeError, ValueError):
            # A missing or broken distribution is an unknown fact, not a build failure.
            return None
        return found if found and found.strip() == found else None

    return {"python": _platform.python_version(),
            "torch": observed("torch"),
            "comfy-aimdo": observed("comfy-aimdo"),
            "comfy-kitchen": observed("comfy-kitchen")}


def _install_root(recipe: Any, comfy_root: Path) -> str | None:
    """The install root the packaged recipe implies for *comfy_root*, or ``None`` if it differs."""
    for source in recipe.sources:
        if source.name != "comfyui":
            continue
        parts = PurePosixPath(source.relative_path).parts
        if len(comfy_root.parts) > len(parts) and comfy_root.parts[-len(parts):] == parts:
            return str(comfy_root.parents[len(parts) - 1])
        return None
    return None


def _carries_transport_flag(tokens: list[str]) -> bool:
    return any(token in _TRANSPORT_FLAGS or token.startswith(_TRANSPORT_PREFIXES)
               for token in tokens)


def _without_transport_flags(tokens: list[str]) -> list[str]:
    """Drop the recipe's own loopback/model flags: preparation always adds them from the manifest."""
    kept, index = [], 0
    while index < len(tokens):
        if tokens[index] in _TRANSPORT_FLAGS:
            index += 2
            continue
        kept.append(tokens[index])
        index += 1
    return kept


def _resolve(token: str, values: dict[str, str]) -> str:
    def substitute(match: re.Match[str]) -> str:
        key = match[1]
        if key not in values:
            raise IntegrityError(f"baked engine start command has no value for {{{key}}}")
        return values[key]

    return _PLACEHOLDER.sub(substitute, token)


def _base_argv(*, recipe: Any, argv: list[str] | None, comfy_root: Path, models_root: Path, host: str,
               port: int) -> list[str]:
    """The recorded command, without the loopback/model flags preparation appends to it."""
    recorded = [str(token) for token in (recipe.start.argv if argv is None else argv)]
    if not recorded:
        raise IntegrityError("a baked engine needs a start command")
    if argv is None:
        recorded = _without_transport_flags(recorded)
    elif _carries_transport_flag(recorded):
        raise IntegrityError("a baked engine start command must not carry its loopback or model flags")
    values = {"comfy_root": str(comfy_root), "models_root": str(models_root), "host": host,
              "port": str(port)}
    install_root = _install_root(recipe, comfy_root)
    environment = next((item for item in recipe.environments
                        if item.name == recipe.primary_environment), None)
    if install_root is not None and environment is not None:
        values["install_root"] = install_root
        values["python"] = str(venv_python(Path(install_root) / environment.relative_path))
    resolved = [_resolve(token, values) for token in recorded]
    if not Path(resolved[0]).is_absolute():
        raise IntegrityError("a baked engine start command must name its interpreter by absolute path")
    return resolved


def write_baked_manifest(destination: Path, *, comfy_root: Path, models_root: Path,
                         platform: str = DEFAULT_PLATFORM, host: str = _LOOPBACK_HOST, port: int = 8188,
                         argv: list[str] | None = None, object_info_sha256: str | None = None,
                         required_nodes: list[str] | None = None) -> Path:
    """Seal one image's engine facts into the manifest its attempts read back.

    Runs in the image build, never in a run: this is the only writer of the schema.  ``argv`` is
    the command without its loopback/model flags (preparation appends those from the manifest); the
    packaged recipe's command is used, with its placeholders resolved, when it is omitted.
    """
    recipe = load_recipe(DEFAULT_ENGINE, platform)
    comfy_root, models_root = Path(comfy_root), Path(models_root)
    for name, root in (("comfy_root", comfy_root), ("models_root", models_root)):
        if not _valid_root(str(root)) or not root.is_dir():
            raise IntegrityError(f"baked engine {name} must be an existing absolute normalized directory")
    if host != _LOOPBACK_HOST:
        raise IntegrityError("a baked engine is published on loopback only")
    if type(port) is not int or not 1024 <= port <= 65535:
        raise IntegrityError("a baked engine port must be an integer in 1024..65535")
    destination = Path(destination)
    if not destination.is_absolute() or not destination.name:
        raise IntegrityError("baked engine manifest destination must be an absolute file path")
    body: dict[str, Any] = {
        "schema": BAKED_SCHEMA, "engine": DEFAULT_ENGINE, "platform": platform,
        "comfy_root": str(comfy_root), "models_root": str(models_root),
        "recipe_sha256": recipe_digest(recipe),
        "pins_sha256": hashlib.sha256(_packaged(recipe.pins.path)).hexdigest(),
        "start": {"host": host, "port": port,
                  "argv": _base_argv(recipe=recipe, argv=argv, comfy_root=comfy_root,
                                     models_root=models_root, host=host, port=port)},
        "health": {"path": _OBJECT_INFO,
                   "required_nodes": (list(recipe.health.required_nodes) if required_nodes is None
                                      else _required_nodes(required_nodes)),
                   "object_info_sha256": _optional_digest(object_info_sha256, "object_info_sha256")},
        "environment": _observed_environment()}
    body["bundle_sha256"] = digest(body)
    destination.parent.mkdir(parents=True, exist_ok=True)
    partial = destination.with_name(destination.name + ".partial")
    partial.write_text(json.dumps(body, sort_keys=True, separators=(",", ":")) + "\n", encoding="utf-8")
    os.replace(partial, destination)
    return destination


def read_manifest(path: Path) -> dict[str, Any]:
    """Verify the sealed manifest at *path* against the packaged recipe, pins and seal, and return it."""
    path = Path(path)
    if not path.is_absolute() or not path.name:
        raise IntegrityError("baked engine manifest path must be absolute")
    try:
        fact = path.lstat()
    except OSError as exc:
        raise IntegrityError("baked engine manifest is unreadable") from exc
    if not stat.S_ISREG(fact.st_mode) or path.is_symlink():
        raise IntegrityError("baked engine manifest must be a regular file, not a symlink")
    if fact.st_size > _MANIFEST_LIMIT:
        raise IntegrityError("baked engine manifest is unreasonably large")
    try:
        body = json.loads(path.read_bytes().decode("utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise IntegrityError("baked engine manifest is not valid JSON") from exc
    if (not isinstance(body, dict) or frozenset(body) != _MANIFEST_KEYS
            or body["schema"] != BAKED_SCHEMA):
        raise IntegrityError("baked engine manifest has an unknown shape or schema")
    if body["bundle_sha256"] != digest({key: value for key, value in body.items()
                                        if key != "bundle_sha256"}):
        raise IntegrityError("baked engine manifest seal does not match its contents")
    if body["engine"] != DEFAULT_ENGINE:
        raise IntegrityError("baked engine manifest names an engine this astrid does not prepare")
    try:
        recipe = load_recipe(body["engine"], body["platform"])
    except RecipeError as exc:
        raise IntegrityError("baked engine manifest names an unregistered recipe") from exc
    if body["recipe_sha256"] != recipe_digest(recipe):
        raise IntegrityError("baked engine manifest was built from another recipe")
    if body["pins_sha256"] != hashlib.sha256(_packaged(recipe.pins.path)).hexdigest():
        raise IntegrityError("baked engine manifest pins differ from the packaged pins")
    for key in ("comfy_root", "models_root"):
        if not _valid_root(body[key]):
            raise IntegrityError(f"baked engine manifest {key} is not a plain absolute root")
    start, health = body["start"], body["health"]
    if not isinstance(start, dict) or frozenset(start) != _START_KEYS:
        raise IntegrityError("baked engine manifest has an unknown start shape")
    if start["host"] != _LOOPBACK_HOST:
        raise IntegrityError("a baked engine is published on loopback only")
    if type(start["port"]) is not int or not 1024 <= start["port"] <= 65535:
        raise IntegrityError("baked engine manifest port must be an integer in 1024..65535")
    if (not isinstance(start["argv"], list) or not start["argv"]
            or not all(isinstance(token, str) and token.strip() == token and token for token in start["argv"])
            or _carries_transport_flag(start["argv"])
            or not Path(start["argv"][0]).is_absolute()):
        raise IntegrityError("baked engine manifest start command is not a plain absolute command")
    if not isinstance(health, dict) or frozenset(health) != _HEALTH_KEYS or health["path"] != _OBJECT_INFO:
        raise IntegrityError("baked engine manifest has an unknown health shape")
    _required_nodes(health["required_nodes"])
    _optional_digest(health["object_info_sha256"], "object_info_sha256")
    environment = body["environment"]
    if not isinstance(environment, dict) or frozenset(environment) != _ENVIRONMENT_KEYS:
        raise IntegrityError("baked engine manifest has an unknown environment shape")
    for key, value in environment.items():
        if value is not None and (not isinstance(value, str) or not value or value.strip() != value):
            raise IntegrityError(f"baked engine manifest environment.{key} is not a plain identity")
    return body


class BakedEnginePreparation:
    """One sealed image started on loopback for exactly one attempt.

    Every fact this object hands back is read from the image's own manifest after re-checking it
    against the packaged recipe, pins and seal, or observed on the child process this object
    started itself.  A caller never supplies an endpoint, and no other host shares this engine, so
    closing it only has to stop the child it owns.
    """

    def __init__(self, *, task: str, attempt: str, mode: str, deadline: float, cancelled: Any,
                 scratch: Path, manifest_path: str | Path | None = None, on_phase: Any = None):
        if mode not in {"align", "check", "trust"}:
            raise ValueError(f"baked engine preparation requires an align mode, not {mode!r}")
        if not isinstance(manifest_path, (str, Path)) or not str(manifest_path):
            raise ValueError("baked engine preparation requires the image manifest path")
        self.task, self.attempt, self.mode = task, attempt, mode
        self.deadline, self.cancelled, self.on_phase = deadline, cancelled, on_phase
        self.scratch = Path(scratch)
        self.manifest = read_manifest(Path(manifest_path))
        self.recipe = load_recipe(self.manifest["engine"], self.manifest["platform"])
        self.root = self.manifest["comfy_root"]
        self.process: subprocess.Popen | None = None
        self.report: dict[str, Any] | None = None
        # The attempt's evidence callbacks.  A sealed image installs nothing, so its installer never
        # calls them and the attempt's own execution timing remains the only evidence it reports.
        self.evidence_start: Any = None
        self.evidence_waiting: Any = None
        self.checked_classes: list[str] = []
        self.engine_start_seconds: float | None = None
        self.engine_start_attempted = False
        # A baked image has no supervisor to reuse: preparation always starts its own child.
        self.engine_reused = False

    def check(self) -> None:
        if self.cancelled():
            raise CancelledError("baked preparation cancelled")
        if time.monotonic() >= self.deadline:
            raise DeadlineExceeded("baked preparation deadline exceeded")

    def prepare(self, workflow: Path, *, execution_identity: str, inputs: Any,
                canonical_workflow: Any, input_digests: Any) -> dict[str, Any]:
        """Start the sealed engine and hand the attempt its report.

        ``inputs`` and ``canonical_workflow`` bind the managed path's alignment, which judges and
        fetches a workflow's declared models.  A sealed image aligns nothing at run time, so they
        are accepted for the shared contract and never read; ``input_digests`` is the attempt's
        own staged-member binding and is republished exactly.
        """
        try:
            report = self._prepare(workflow, execution_identity=execution_identity,
                                   input_digests=input_digests)
            self.check()
        except BaseException as error:
            # The child is this preparation's own; a failed preparation stops it here rather than
            # leaving an engine listening for an attempt that was never admitted.
            try:
                self._stop_child()
            except BaseException as stop_error:  # noqa: BLE001 - noted on the original failure
                error.add_note(f"baked engine child could not be stopped: {type(stop_error).__name__}")
            raise
        self.report = report
        return report

    def _prepare(self, workflow: Path, *, execution_identity: str, input_digests: Any) -> dict[str, Any]:
        if not isinstance(execution_identity, str) or not execution_identity.strip():
            raise ValueError("baked engine preparation requires the admitted execution identity")
        staged = Path(workflow)
        if staged.is_symlink() or not staged.is_file():
            raise IntegrityError("baked engine preparation requires its staged workflow as a regular file")
        digests = self._input_digests(input_digests)
        self.check()
        start = self.manifest["start"]
        payload, classes = self._wait_ready()
        missing = [node for node in self.manifest["health"]["required_nodes"] if node not in classes]
        if missing:
            # Only the image's own class names are reported; they are labels, not paths.
            raise IntegrityError("baked engine does not expose its declared node classes: "
                                 + ", ".join(missing))
        self.checked_classes = list(self.manifest["health"]["required_nodes"])
        observed = hashlib.sha256(payload).hexdigest()
        pinned = self.manifest["health"]["object_info_sha256"]
        if pinned is not None and pinned != observed:
            raise IntegrityError("baked engine object index differs from the sealed image")
        if not Path(self.manifest["models_root"]).is_dir():
            raise IntegrityError("baked engine model directory is missing")
        self.check()
        # A sealed image declares no fetchable requirements: nothing is aligned, downloaded or
        # mounted at run time, and the workflow's own requirements never reach this host.
        manifest = {"engine": DEFAULT_ENGINE, "base": None, "models": [], "extra": {"nodes": []},
                    "models_root": self.manifest["models_root"]}
        return {"schema": MANAGED_SCHEMA, "task_id": self.task, "attempt_id": self.attempt,
                "execution_identity": execution_identity, "inputs": digests,
                "manifest": manifest, "manifest_sha256": digest(manifest),
                "installation": {"root": self.manifest["comfy_root"],
                                 "receipt_sha256": self.manifest["bundle_sha256"],
                                 "recipe_sha256": self.manifest["recipe_sha256"],
                                 "helper_sha256": self._helper_sha256()},
                "endpoint": f"http://{_LOOPBACK_HOST}:{start['port']}",
                "output_dir": str(Path(self.manifest["comfy_root"]) / "output"),
                "placement": "managed", "mode": self.mode,
                "alignment": {"mode": self.mode, "missing": [], "fetched": [],
                              "verified": self.mode != "trust",
                              "status": "unverified" if self.mode == "trust" else "ready"},
                "health": {"healthy": True, "object_info_sha256": observed,
                           "required_nodes_present": True}}

    def _input_digests(self, input_digests: Any) -> dict[str, str]:
        """Freeze the exact staged members the attempt will execute against."""
        if not isinstance(input_digests, dict) or set(input_digests) not in (
                {"workflow"}, {"python", "companion", "source"}):
            raise ValueError("baked engine preparation requires the staged workflow members")
        if any(not isinstance(value, str) or _DIGEST.fullmatch(value) is None
               for value in input_digests.values()):
            raise ValueError("baked engine preparation requires a digest per staged member")
        return dict(input_digests)

    def _helper_sha256(self) -> str:
        """The identity of the code that produced these facts: this module."""
        try:
            return hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
        except OSError as exc:
            raise IntegrityError("baked engine preparation cannot measure its own source") from exc

    def _wait_ready(self) -> tuple[bytes, set[str]]:
        """Start (once) and poll the loopback object index until it answers, or the attempt ends."""
        from .backends.comfy_target import open_comfy_http

        url = f"http://{_LOOPBACK_HOST}:{self.manifest['start']['port']}{_OBJECT_INFO}"
        while True:
            self.check()
            self._start_once()
            if self.process is not None and self.process.poll() is not None:
                raise IntegrityError("baked engine exited during preparation with status "
                                     f"{self.process.returncode}")
            # Loopback, proxy-free and redirect-refusing: the same client every local engine
            # probe uses, so an ambient proxy can never answer for this engine.
            request = Request(url, headers={"Accept": "application/json"})
            timeout = min(_HEALTH_REQUEST_TIMEOUT_SECONDS, max(0.001, self.deadline - time.monotonic()))
            payload = b""
            try:
                with open_comfy_http(request, timeout=timeout) as response:
                    if getattr(response, "status", 200) == 200:
                        payload = response.read(_OBJECT_INFO_LIMIT)
            except (OSError, ValueError):
                payload = b""
            if payload:
                try:
                    parsed = json.loads(payload.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    parsed = None
                if isinstance(parsed, dict) and parsed:
                    return payload, set(parsed)
            time.sleep(_POLL_INTERVAL_SECONDS)

    def _start_once(self) -> None:
        if self.process is not None:
            return
        callback = getattr(self, "on_phase", None)
        if callback is not None:
            callback("start_engine")
        self.scratch.mkdir(parents=True, exist_ok=True)
        argv = [*self.manifest["start"]["argv"], "--listen", _LOOPBACK_HOST,
                "--port", str(self.manifest["start"]["port"]),
                "--models-directory", self.manifest["models_root"]]
        self.engine_start_attempted = True
        started = time.monotonic()
        with open(self.scratch / "baked-engine.log", "ab") as log:
            self.process = subprocess.Popen(argv, cwd=self.manifest["comfy_root"],
                                            env={**os.environ, **dict(self.recipe.start.env)},
                                            stdin=subprocess.DEVNULL, stdout=log,
                                            stderr=subprocess.STDOUT, start_new_session=True)
        self.engine_start_seconds = time.monotonic() - started

    def _stop_child(self) -> None:
        process, self.process = self.process, None
        if process is None or process.poll() is not None:
            return
        process.terminate()
        try:
            process.wait(timeout=_STOP_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=_STOP_TIMEOUT_SECONDS)

    def close(self, *, execution_root: Path | None = None, worker_drained: bool = True) -> None:
        """Stop the engine this preparation started; another host never shares it."""
        self._stop_child()

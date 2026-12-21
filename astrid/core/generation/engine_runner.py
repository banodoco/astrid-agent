"""Canonical full-install planner and context-only executor (CONTRACTS v1).

No provider, transport, subprocess or target filesystem implementation lives here.
``engine_runner_target`` supplies finite file/environment operations; A2 supplies
``engine_execution --engine-service`` with custody-backed service operations.
The latter must never acknowledge a detached/unowned process as an owned server.
"""
from __future__ import annotations

import copy
import hashlib
import json
import math
import ntpath
import os
import posixpath
import re
import shlex
import time
import uuid
from dataclasses import fields, is_dataclass, replace
from datetime import datetime, timezone
from typing import Mapping

from . import engine_recipe as recipes
from ._engine_python_bootstrap import engine_process_env
from .engine_contracts import (
    AdmittedInstallPlan,
    CommandFailed,
    CommandRequest,
    CustodyUnresolved,
    Deadline,
    DataRef,
    DeadlineExceeded,
    DownloadResult,
    EndpointHealthError,
    EndpointOwnershipError,
    EngineError,
    EngineId,
    EngineRecipe,
    ExecutionContext,
    HealthEvidence,
    InstallPlan,
    InstallReceipt,
    InstallStep,
    IntegrityError,
    Placement,
    PlatformAdapter,
    PlatformKey,
    RecipeValidationError,
    StepReceipt,
    TargetPath,
    TransportError,
    UnsafePathError,
    UnsupportedPlacement,
    UnsupportedPlatform,
    effective_models_root,
    engine_reason,
)

_HELPER_SCHEMA = "astrid.engine-runner-helper.v1"
_SERVICE_SCHEMA = "astrid.engine-service.v1"
_RECEIPT = ".astrid-engine/install.json"
__all__ = ["plan_install", "plan_from_receipt", "install_engine", "engine_status"]
_DIGEST = re.compile(r"[0-9a-f]{64}\Z")
_STATUS_ERROR_CODES = frozenset({
    "engine_error", "unknown_engine", "unsupported_platform", "invalid_recipe",
    "invalid_model_lock", "integrity_failed", "unsafe_path", "download_failed",
    "command_failed", "transport_failed", "endpoint_ownership", "endpoint_unhealthy",
    "unsupported_placement", "attestation_invalid",
})


def _status_step_ids(plan):
    # Only packaged plan identifiers and these two local verification boundaries.
    return {"helper-identity", "receipt-evidence", *(step.id for step in plan.steps)}


# Explicit package closure, never a directory walk over ambient modules.
_CODE_PATHS = (
    "__init__.py", "version.py", "core/__init__.py", "core/generation/__init__.py",
    "core/generation/engine_contracts.py", "core/generation/engine_recipe.py",
    "core/generation/engine_runner.py", "core/generation/engine_runner_target.py",
    "core/generation/model_downloader.py", "core/generation/_engine_python_bootstrap.py",
)
# A2 must extend this list with its transitive custody/helper imports when landing.
_A2_PATHS = ("core/generation/engine_execution.py", "core/generation/engine_platforms.py",
             "core/generation/_engine_target_files.py", "core/generation/engine_custody.py",
             "core/execution/__init__.py", "core/execution/process_group.py",
             "core/execution/custody_broker.py", "core/execution/platform_helpers.py")


def _plain(value):
    if is_dataclass(value):
        return {f.name: _plain(getattr(value, f.name)) for f in fields(value)
                if f.name != 'admission' and (f.name != 'managed_offer_sha256' or getattr(value, f.name) is not None)}
    if isinstance(value, Mapping):
        return {k: _plain(v) for k, v in value.items()}
    if isinstance(value, (tuple, list)):
        return [_plain(v) for v in value]
    return value


def _json(value):
    return json.dumps(_plain(value), sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False, allow_nan=False)


def _sha(value):
    return hashlib.sha256(_json(value).encode("utf-8")).hexdigest()


def _object_info_sha256(object_info):
    """Hash the engine's node schema, never the choices it currently lists.

    ComfyUI fills each choice input, legacy ``[choices, constraints]`` or
    ``["COMBO", {"options": [...]}]``, from what is on disk when /object_info is
    read: the models in every loader folder and the files in the input
    directory. A job that downloads a model changes those lists, so they are not
    installation identity. Node classes, input names, types, constraints and
    outputs all stay in the digest; source commits pin the engine's code. One
    definition for installation, verification and native preparation. Never
    alter the original object-info response.
    """
    from copy import deepcopy

    projected = deepcopy(object_info)
    if isinstance(projected, dict):
        for node in projected.values():
            inputs = node.get("input") if isinstance(node, dict) else None
            if not isinstance(inputs, dict):
                continue
            for group in inputs.values():
                if not isinstance(group, dict):
                    continue
                for spec in group.values():
                    if not isinstance(spec, list) or not spec:
                        continue
                    if isinstance(spec[0], list) and all(isinstance(choice, str) for choice in spec[0]):
                        spec[0] = []
                    elif (spec[0] == "COMBO" and len(spec) > 1 and isinstance(spec[1], dict)
                          and isinstance(spec[1].get("options"), list)):
                        spec[1]["options"] = []
    return _sha(projected)


def _now():
    return datetime.now(timezone.utc).isoformat()


def _deadline(deadline, step_id=None):
    if (isinstance(deadline, bool) or not isinstance(deadline, (int, float))
            or not math.isfinite(deadline)):
        raise RecipeValidationError("deadline must be a finite monotonic time", step_id=step_id)
    if time.monotonic() >= deadline:
        raise DeadlineExceeded("engine deadline exceeded", step_id=step_id, retryable=True)


def _root(root, platform):
    """Lexical target rules only; never resolve/stat a controller target path."""
    if not isinstance(root, str) or not root or any(ord(c) < 32 for c in root):
        raise UnsafePathError("install root must be a target-native absolute path")
    if platform.startswith("windows-"):
        drive, tail = ntpath.splitdrive(root)
        if not drive or not tail.startswith(("\\", "/")) or root.startswith(("\\\\", "//")):
            raise UnsafePathError("Windows root must be an absolute drive path")
        parts = re.split(r"[\\/]", tail)
        normalized = ntpath.normpath(root)
        if any(p in {".", ".."} for p in parts) or normalized == drive + "\\":
            raise UnsafePathError("unsafe Windows install root")
        return normalized
    if (not root.startswith("/") or root.startswith("//") or "\\" in root
            or ":" in root or any(p in {".", ".."} for p in root.split("/"))):
        raise UnsafePathError("Linux root must be an absolute normalized path")
    normalized = posixpath.normpath(root)
    if normalized == "/" or normalized != root:
        raise UnsafePathError("install root must be normalized and below filesystem root")
    return normalized


def _disk_anchor(root):
    """Open the deepest existing directory without following any symlink."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    fd = os.open('/', flags)
    anchor = ''
    try:
        for name in root[1:].split('/'):
            try:
                child = os.open(name, flags, dir_fd=fd)
            except FileNotFoundError:
                break
            os.close(fd)
            fd = child
            anchor += '/' + name
        identity = os.fstat(fd)
        usage = os.fstatvfs(fd)
        return anchor or '/', identity.st_dev, identity.st_ino, usage.f_bavail * usage.f_frsize
    finally:
        os.close(fd)


def _models_root(root: str, models_root: str | None) -> str | None:
    """An explicit model directory is a normalized absolute path outside the engine's own tree."""
    if models_root is None:
        return None
    if not isinstance(models_root, str) or not models_root.startswith("/") or any(ord(c) < 32 for c in models_root):
        raise UnsafePathError("models root must be a target-native absolute path")
    if any(p in {"", ".", ".."} for p in models_root[1:].split("/")) or models_root == "/":
        raise UnsafePathError("models root must be normalized")
    if models_root == root or models_root.startswith(root + "/") or root.startswith(models_root + "/"):
        raise UnsafePathError("models root must not be inside or contain the engine root")
    return models_root


def _qualified(owner: str, engine: str) -> str:
    """The ``<owner>.<engine>`` a selection re-resolves by.

    A consumer that re-derives the verified recipe from the carried selection uses
    this identity, never a bare stem, so it can never silently fall back to another
    pack's same-named declaration.
    """
    return f"{owner}.{engine}" if owner else engine


def plan_install(recipe: EngineRecipe, *, root: TargetPath, placement: Placement,
                 models_root: str | None = None) -> InstallPlan:
    if not isinstance(recipe, EngineRecipe):
        raise RecipeValidationError("plan_install requires an EngineRecipe")
    if placement != "local":
        from astrid.core.generation.placement import is_runpod_placement, registered_machine_kinds

        if placement not in registered_machine_kinds():
            raise UnsupportedPlacement("unknown engine placement")
        if is_runpod_placement(placement) and not recipe.platform.startswith("linux-"):
            raise UnsupportedPlatform("RunPod requires a Linux target")
    verified = recipes._reload(_qualified(recipe.owner, recipe.engine), recipe.platform, recipe.admission)
    if recipes.recipe_digest(recipe) != recipes.recipe_digest(verified):
        raise IntegrityError("recipe differs from the verified packaged recipe")
    root = _root(root, verified.platform)
    if models_root is not None and placement != "local":
        # A mounted model cache is bound by a local install; a RunPod pod installs with --placement local.
        raise UnsupportedPlacement("mounted model cache requires local execution")
    models_root = _models_root(root, models_root)
    steps = []
    for source in verified.sources:
        parents = tuple("source:" + parent.name for parent in verified.sources
                        if source.relative_path.startswith(parent.relative_path + "/"))
        # The loader preserves source order; reject a forward parent dependency.
        if not set(parents).issubset({s.id for s in steps}):
            raise RecipeValidationError("source parents must precede nested checkouts")
        steps.append(InstallStep("source:" + source.name, "source", parents,
                                 "Verify pinned source " + source.name))
    source_ids = tuple(s.id for s in steps)
    for env in verified.environments:
        steps.append(InstallStep("environment:" + env.name, "environment", source_ids,
                                 "Verify hash-locked environment " + env.name))
    # Plan 32 T5h: an install is model-free. Models arrive through align, one manifest row at a time.
    prerequisites = tuple(s.id for s in steps if s.kind == "environment")
    steps.extend((InstallStep("start", "start", prerequisites, "Start or reuse the owned loopback engine"),
                  InstallStep("health", "health", ("start",), "Validate owned health and required nodes")))
    args = ("astrid.engine-plan.v1", verified.engine, verified.platform, placement,
            root, recipes.recipe_digest(verified), verified.models_lock.sha256, tuple(steps),
            models_root, verified.owner)
    if verified.admission is not None:
        return AdmittedInstallPlan(*args, admission=verified.admission)
    return InstallPlan(*args)


def plan_from_receipt(recipe: EngineRecipe, receipt: InstallReceipt, *, root: TargetPath,
                      placement: Placement) -> InstallPlan:
    """Rebuild an installed plan from its receipt; locator arguments must agree."""
    if receipt.root != root:
        raise IntegrityError("install receipt root differs from requested root")
    if receipt.placement != placement:
        raise IntegrityError("install receipt placement differs from requested placement")
    plan = plan_install(recipe, root=receipt.root, placement=receipt.placement,
                        models_root=receipt.models_root)
    for field in ("engine", "platform"):
        if getattr(receipt, field) != getattr(plan, field):
            raise IntegrityError(f"install receipt {field} differs from verified recipe", reason='install receipt identity differs from verified recipe')
    return plan


def _plan_receipt(raw, recipe, *, root, placement):
    """Validate a located receipt, then return its authoritative install plan."""
    locator = plan_install(recipe, root=root, placement=placement)
    receipt = _parse_receipt(raw, locator)
    return receipt, plan_from_receipt(recipe, receipt, root=root, placement=placement)


def require_current_receipt(receipt: InstallReceipt, plan: InstallPlan, recipe: EngineRecipe) -> None:
    """Require current recipe evidence at installation admission boundaries."""
    if (receipt.recipe_sha256 != plan.recipe_sha256
            or receipt.models_lock_sha256 != plan.models_lock_sha256
            or tuple((s.id, s.kind) for s in receipt.steps) != tuple((s.id, s.kind) for s in plan.steps)
            or set(receipt.requirements_locks) != {e.name for e in recipe.environments}
            or receipt.source_commits != {s.name: s.pin.revision for s in recipe.sources}):
        raise IntegrityError(f"engine {plan.engine} is installed but stale; run `astrid engines install {plan.engine}`",
                         reason='engine is installed but stale; run astrid engines install again')


def helper_manifest(recipe: EngineRecipe) -> Mapping[str, str]:
    """Read-only local code/data identity, also recomputed by the target helper.

    Keys are package-relative paths; values hash exact bytes. A3's downloader must
    be installed before execution. Planning deliberately does not need it.
    """
    root = recipes._ROOT
    result = {}
    for relative in _CODE_PATHS:
        try:
            result[relative] = hashlib.sha256((root / relative).read_bytes()).hexdigest()
        except OSError as exc:
            raise IntegrityError("reviewed engine helper closure is incomplete") from exc
    for relative in _A2_PATHS:
        path = root / relative
        if path.is_file():
            result[relative] = hashlib.sha256(path.read_bytes()).hexdigest()
    admission = recipe.admission
    if admission is not None:
        admission.verify()
        result.update({f"packs/{owner}/pack.yaml": digest for owner, digest in admission.manifests.items()})
    _, entry, pins = recipes._select_recipe(_qualified(recipe.owner, recipe.engine), recipe.platform, admission)
    result[f"packs/{entry['owner']}/{recipes._ENGINE_POINT}/{entry['engine']}.yaml"] = entry["declaration_sha256"]
    result[entry["recipe"]["path"]] = entry["recipe"]["sha256"]
    result.update({ref.path: ref.sha256 for ref in pins})
    refs = [recipe.models_lock, *(e.requirements.packaged_lock for e in recipe.environments
                                 if e.requirements.packaged_lock is not None)]
    refs.extend(DataRef(p.replacement, p.sha256_after) for p in recipe.source_patches)
    for ref in refs:
        recipes._read_ref(ref, allowed=admission)
        result[ref.path] = ref.sha256
    return dict(sorted(result.items()))




_INHERIT_VISIBILITY = object()


class _Runner:
    def __init__(self, plan, context, adapter, deadline, *, device=None, visibility=_INHERIT_VISIBILITY):
        _deadline(deadline)
        if not isinstance(plan, InstallPlan):
            raise RecipeValidationError("install_engine requires an InstallPlan")
        admission = plan.admission if isinstance(plan, AdmittedInstallPlan) else None
        self.recipe = recipes._reload(_qualified(plan.owner, plan.engine), plan.platform, admission)
        expected = plan_install(self.recipe, root=plan.root, placement=plan.placement,
                                models_root=plan.models_root)
        if plan != expected:
            raise IntegrityError("install plan differs from the recomputed verified plan")
        if (context.platform != plan.platform or adapter.key != plan.platform
                or context.placement != plan.placement):
            raise UnsupportedPlatform("context, adapter and plan target must match")
        if plan.platform.startswith("windows-"):
            raise UnsupportedPlatform("Windows runner execution requires the A7 adapter")
        if adapter.validate_root(plan.root) != plan.root:
            raise UnsafePathError("adapter changed the bound install root")
        if device is not None and (type(device) is not int or device < 0):
            raise RecipeValidationError("invalid local GPU device")
        self.device = device
        self.visibility = (str(device) if device is not None else
                           os.environ.get("CUDA_VISIBLE_DEVICES") if visibility is _INHERIT_VISIBILITY else visibility)
        if self.visibility is not None and (not isinstance(self.visibility, str) or "\0" in self.visibility
                                            or len(self.visibility.encode("utf-8")) > 4096):
            raise RecipeValidationError("invalid local GPU visibility")
        self.plan, self.context, self.adapter, self.deadline = plan, context, adapter, deadline
        self.helper_sha256 = _sha(helper_manifest(self.recipe))
        self.env = engine_process_env(adapter.environment(self.recipe, plan.root), plan.root)
        self.step_id = None
        self.locks, self.commits, self.models, self.steps = {}, {}, [], []
        self.health = None
        self.receipt_id = uuid.uuid4().hex
        self.started_at = _now()
        self.service_owner = None
        self.managed_offer_sha256 = None

    def custody_error(self, error, reason):
        """Enrich a local Linux custody refusal from the pinned owner marker when possible."""
        if self.plan.placement != "local" or not self.plan.platform.startswith("linux-"):
            return error
        try:
            from .engine_custody import LinuxEngineServiceClient, _directory
            client = LinuxEngineServiceClient(root=self.plan.root, engine=self.plan.engine,
                                              platform=self.plan.platform,
                                              recipe_sha256=self.plan.recipe_sha256,
                                              helper_sha256=self.helper_sha256)
            try:
                with _directory(client.control, create=False) as fd:
                    diagnostic = client._owner_refusal(fd, type(error), reason)
            except (EngineError, OSError):
                diagnostic = client._refusal(type(error), None, reason=reason)
            error.message = diagnostic.message
            error.args = (diagnostic.message,)
            error.custody_details = diagnostic.custody_details
        except (EngineError, OSError):
            # A diagnostic must never replace the original refusal.
            return error
        return error

    def _custody_refusal(self, error_type, message, *, reason, step_id=None,
                         retryable=False, recovery_handle=None):
        error = error_type(message, step_id=step_id, retryable=retryable,
                           recovery_handle=recovery_handle)
        return self.custody_error(error, reason)

    def path(self, *relative):
        return self.adapter.join(self.plan.root, *relative)

    def fact(self, path, *, hashed=False):
        _deadline(self.deadline, self.step_id)
        return self.context.file_fact(path, hash_bytes=hashed, deadline=self.deadline)

    def optional_json(self, path):
        fact = self.fact(path)
        if fact.symlink:
            raise UnsafePathError("engine state file is a symlink", step_id=self.step_id)
        if not fact.exists:
            return None
        if fact.symlink or not fact.regular or fact.bytes is None or fact.bytes > 1024 * 1024:
            raise IntegrityError("invalid engine state file", step_id=self.step_id)
        _deadline(self.deadline, self.step_id)
        return self.context.read_json(path, deadline=self.deadline)

    def write(self, path, value):
        _deadline(self.deadline, self.step_id)
        self.context.write_json_atomic(path, _plain(value), deadline=self.deadline)

    def run(self, argv, *, cwd=None, env=None, check=True, deadline=None):
        limit = self.deadline if deadline is None else min(deadline, self.deadline)
        _deadline(limit, self.step_id)
        if not argv or any(not isinstance(a, str) or "\0" in a for a in argv):
            raise RecipeValidationError("engine command requires a nonempty public argv", step_id=self.step_id)
        result = self.context.run(CommandRequest(tuple(argv), cwd or self.plan.root,
                                                 self.env if env is None else env, limit))
        if result.timed_out:
            # The context may return this only after verifying exact owned stop.
            raise DeadlineExceeded("owned engine command exceeded deadline", step_id=self.step_id,
                                   retryable=True)
        if result.exit_code is None:
            raise self._custody_refusal(CustodyUnresolved, "command termination is unproven",
                                        reason="cleanup_unconfirmed", step_id=self.step_id,
                                        recovery_handle=result.job_id)
        if type(result.exit_code) is not int:
            raise TransportError("invalid command exit status", step_id=self.step_id)
        if check and result.exit_code != 0:
            error = CommandFailed('engine command exited with a nonzero status', step_id=self.step_id)
            # Retain private command diagnostics; the public CLI renders only fixed checks.
            error.command_output = {"argv": list(argv), "exit_code": result.exit_code,
                                    "stdout": result.stdout or "", "stderr": result.stderr or "",
                                    "truncated": bool(getattr(result, "stdout_truncated", False)
                                                      or getattr(result, "stderr_truncated", False))}
            raise error
        return result

    def sanity(self, command):
        """Run the operator's sanity command under the engine child env, between environments and models.

        ``command`` is a public argv string; ``--venv <primary venv>`` is appended. The child env is
        ``engine_child_env`` (the one ComfyUI gets), never the caller's. A nonzero exit aborts the
        install before any model download with a fixed public reason.
        """
        from ._engine_python_bootstrap import engine_child_env
        self.step_id = "sanity"
        argv = tuple(shlex.split(command))
        primary = next(e for e in self.recipe.environments if e.name == self.recipe.primary_environment)
        venv = self.path(primary.relative_path)
        env = engine_child_env(venv, self.env) if self.plan.platform.startswith("linux-") else dict(self.env)
        result = self.run(argv + ("--venv", venv), env=env, check=False)
        if result.exit_code != 0:
            raise CommandFailed('engine sanity command failed before any model download',
                                step_id="sanity")

    def payload(self, **extra):
        """The service uses the installed stem; helper selection also binds the declaring owner."""
        return {"schema": _HELPER_SCHEMA, "engine": self.plan.engine,
                "platform": self.plan.platform, "root": self.plan.root,
                "recipe_sha256": self.plan.recipe_sha256,
                "helper_sha256": self.helper_sha256, **extra}

    def helper(self, operation, **extra):
        # The declared owner travels with the helper request, so the target helper
        # re-selects exactly this contribution instead of re-discovering the engine
        # by bare stem.
        request = {**self.payload(**extra), "owner": self.plan.owner}
        if self.recipe.admission is not None:
            request["admission"] = self.recipe.admission.transport()
        result = self.run(("python3", "-I", "-m", "astrid.core.generation.engine_runner_target",
                           operation, _json(request)))
        value = self.response(result, _HELPER_SCHEMA, operation)
        if "error_code" in value:
            if set(value) != {"error_code", "reason"} or engine_reason(value["reason"]) is None:
                raise IntegrityError("invalid target helper response", step_id=self.step_id)
            from . import engine_contracts
            errors = {cls.code: cls for cls in (
                engine_contracts.IntegrityError, engine_contracts.UnsafePathError,
                engine_contracts.RecipeValidationError)}
            error = errors.get(value["error_code"], IntegrityError)
            raise error("target helper validation failed", reason=value["reason"], step_id=self.step_id)
        return value

    def response(self, result, schema, operation):
        try:
            value = json.loads(result.stdout)
        except (ValueError, TypeError) as exc:
            raise IntegrityError("invalid target helper response", step_id=self.step_id) from exc
        if (len(result.stdout.encode("utf-8")) > 262144
                or result.stdout_truncated or result.stderr_truncated or not isinstance(value, dict)
                or set(value) != {"schema", "operation", "facts"} or value["schema"] != schema
                or value["operation"] != operation or not isinstance(value["facts"], dict)):
            raise IntegrityError("unbound target helper response", step_id=self.step_id)
        return value["facts"]

    def service(self, operation, *, launch=None, deadline=None):
        request = {**self.payload(), "schema": _SERVICE_SCHEMA,
                   "launch": _plain(launch) if launch else None,
                   "owner_id": self.service_owner,
                   "timeout_seconds": self.recipe.health.timeout_seconds,
                   "poll_interval_seconds": self.recipe.health.poll_interval_seconds}
        result = self.run(("python3", "-I", "-m", "astrid.core.generation.engine_execution",
                           "--engine-service", operation, _json(request)), deadline=deadline)
        value = self.response(result, _SERVICE_SCHEMA, operation)
        keys = {"state", "engine", "platform", "root", "recipe_sha256", "helper_sha256",
                "launch_sha256", "owner_id", "healthy", "object_info_sha256", "required_nodes_present"}
        if set(value) != keys or any(value[k] != request[k] for k in (
                "engine", "platform", "root", "recipe_sha256", "helper_sha256")):
            raise self._custody_refusal(EndpointOwnershipError, "service evidence does not match installation",
                                        reason="request_mismatch", step_id=self.step_id)
        if value["state"] not in {"absent", "owned", "unowned"}:
            raise self._custody_refusal(EndpointOwnershipError, "invalid service ownership state",
                                        reason="request_mismatch", step_id=self.step_id)
        if value["state"] == "unowned":
            error = self._custody_refusal(EndpointOwnershipError, "engine port is occupied by an unowned service",
                                         reason="endpoint_unowned", step_id=self.step_id)
            error.port = self.recipe.start.port
            raise error
        if value["state"] == "owned":
            if (not isinstance(value["owner_id"], str) or not value["owner_id"]
                    or len(value["owner_id"]) > 256
                    or value["launch_sha256"] != _sha(self.launch_spec())
                    or self.service_owner is not None and value["owner_id"] != self.service_owner):
                raise self._custody_refusal(EndpointOwnershipError, "service incarnation or launch binding differs",
                                            reason="request_mismatch", step_id=self.step_id)
            self.service_owner = value["owner_id"]
        return value

    def launch_spec(self):
        request = self.adapter.start_request(self.recipe, self.plan.root, deadline=self.deadline,
                                             models_root=self.plan.models_root)
        if request.deadline != self.deadline or not request.argv:
            raise RecipeValidationError("adapter start request violates recipe binding", step_id=self.step_id)
        # Check all launch fields against the verified recipe's closed placeholders.
        values = self.placeholder_values()
        expected = {"argv": [s.format_map(values) for s in self.recipe.start.argv],
                    "cwd": self.recipe.start.cwd.format_map(values),
                    "env": {k: v.format_map(values) for k, v in self.recipe.start.env.items()}}
        if list(request.argv) != expected["argv"] or request.cwd != expected["cwd"]:
            raise RecipeValidationError("adapter launch differs from verified recipe", step_id=self.step_id)
        if any(request.env.get(k) != v for k, v in expected["env"].items()):
            raise RecipeValidationError("adapter launch environment differs from recipe", step_id=self.step_id)
        env = dict(request.env)
        env["CUDA_VISIBLE_DEVICES"] = self.visibility
        return {"argv": list(request.argv), "cwd": request.cwd, "env": env}

    def placeholder_values(self, environment=None):
        if environment is None:
            environment = next(e for e in self.recipe.environments if e.name == self.recipe.primary_environment)
        comfy_root = self.path(next(s.relative_path for s in self.recipe.sources if s.name == "comfyui"))
        return {"install_root": self.plan.root,
                "python": self.adapter.venv_python(self.path(environment.relative_path)),
                "comfy_root": comfy_root,
                "models_root": effective_models_root(self.plan.root, self.plan.models_root),
                "host": self.recipe.start.bind_host, "port": str(self.recipe.start.port)}

    def source(self, source, *, readonly=False):
        path = self.path(source.relative_path)
        if source.name == "comfyui" and not readonly:
            self.helper("cleanup-legacy-model-links", models_root=self.plan.models_root)
        fact, git = self.fact(path), self.fact(self.adapter.join(path, ".git"))
        if fact.symlink or git.symlink or git.exists and git.regular:
            raise UnsafePathError("source or Git directory is unsafe", step_id=self.step_id)
        changed = False
        if not git.exists:
            if readonly:
                raise IntegrityError("pinned source is absent", step_id=self.step_id)
            if fact.exists:
                if self.helper("empty-source", source=source.name) != {"empty": True}:
                    raise IntegrityError("source directory is not empty", step_id=self.step_id)
            self.context.ensure_dir(path, deadline=self.deadline)
            self.run(("git", "init", path))
            changed = True
        origin = self.run(("git", "-C", path, "remote", "get-url", "origin"), check=False)
        if origin.exit_code != 0:
            if readonly or origin.exit_code != 2:
                raise IntegrityError("pinned source origin is unavailable", step_id=self.step_id)
            self.run(("git", "-C", path, "remote", "add", "origin", source.pin.repository))
            changed = True
        elif origin.stdout.strip() != source.pin.repository:
            raise IntegrityError("source origin differs from canonical pin", step_id=self.step_id)
        dirty = self.run(("git", "-C", path, "status", "--porcelain", "--untracked-files=all"))
        entries = dirty.stdout.splitlines()
        allowed = (not dirty.stdout_truncated and entries
                   and self.helper("declared-source-modifications", source=source.name,
                                   entries=entries) == {"valid": True})
        if (dirty.stdout.strip() and not allowed) or dirty.stdout_truncated:
            patch = next((patch for patch in self.recipe.source_patches
                          if patch.source == source.name and any(line[3:] == patch.path for line in entries)), None)
            reason = ("source patch digest mismatch" if patch
                      else "source contains uncommitted content")
            error = IntegrityError(reason, step_id=self.step_id)
            # Porcelain lines carry only status codes and paths: no contents, no command output.
            error.porcelain = [line[:200] for line in dirty.stdout.splitlines()[:20]]
            raise error
        head = self.run(("git", "-C", path, "rev-parse", "HEAD"), check=False)
        if origin.stdout_truncated or head.stdout_truncated:
            raise IntegrityError("source validation output was truncated", step_id=self.step_id)
        if head.exit_code != 0 or head.stdout.strip() != source.pin.revision:
            if readonly:
                raise IntegrityError("source revision differs from canonical pin", step_id=self.step_id)
            if head.exit_code not in {0, 128}:
                raise CommandFailed("could not inspect source revision", step_id=self.step_id)
            self.run(("git", "-C", path, "fetch", "--depth=1", "origin", source.pin.revision))
            self.run(("git", "-C", path, "checkout", "--detach", source.pin.revision))
            changed = True
        if any(p.source == source.name for p in self.recipe.source_patches):
            operation = "verify-source-patches" if readonly else "apply-source-patches"
            result = self.helper(operation, source=source.name)
            changed = changed or result["changed"]
        if changed:
            self.source(source, readonly=True)
        self.commits[source.name] = source.pin.revision
        return "executed" if changed else "skipped", {"commit": source.pin.revision}

    def environment_state(self, environment):
        name = environment.name
        state = self.optional_json(self.path(".astrid-engine/environments", name, "receipt.json"))
        lock = self.fact(self.path(".astrid-engine/environments", name, "requirements.lock"), hashed=True)
        if lock.exists and (lock.symlink or not lock.regular or not lock.sha256):
            raise IntegrityError("unsafe requirements lock", step_id=self.step_id)
        if state is not None and not isinstance(state, Mapping):
            raise IntegrityError("invalid environment receipt", step_id=self.step_id)
        complete = (state is not None and state.get("validated") is True
                    and state.get("recipe_sha256") == self.plan.recipe_sha256
                    and state.get("environment") == name and lock.sha256 is not None
                    and state.get("requirements_lock_sha256") == lock.sha256)
        return state if complete else None, lock

    def environment(self, environment, *, readonly=False):
        name = environment.name
        state_path = self.path(".astrid-engine/environments", name, "receipt.json")
        lock_path = self.path(".astrid-engine/environments", name, "requirements.lock")
        identity = {"recipe_sha256": self.plan.recipe_sha256, "environment": name}
        state, lock = self.environment_state(environment)
        if environment.node_lock:
            ref = environment.node_lock
            source = next(s for s in self.recipe.sources if s.name == ref.source)
            node = self.fact(self.path(source.relative_path, ref.path), hashed=True)
            if not node.regular or node.symlink or node.sha256 != ref.sha256:
                raise IntegrityError("node lock differs from pinned source file", step_id=self.step_id)
            if self.helper("node-lock", environment=name) != {"valid": True}:
                raise IntegrityError("node lock verification failed", step_id=self.step_id)
        if state is not None:
            if self.environment_probe(environment, lock.sha256):
                self.locks[name] = lock.sha256
                return "skipped", {"requirements_lock_sha256": lock.sha256}
            if readonly:
                raise IntegrityError("installed environment no longer matches its lock", step_id=self.step_id)
        elif readonly:
            raise IntegrityError("environment has no verified receipt", step_id=self.step_id)
        # Invalidate completion before any destructive repair. Interrupted repairs
        # always recreate the environment instead of probing a half-built venv.
        self.context.ensure_dir(self.path(".astrid-engine/environments", name), deadline=self.deadline)
        self.write(state_path, {**identity, "requirements_lock_sha256": lock.sha256, "validated": False})
        self.helper("reset-environment", environment=name)
        uv = self.adapter.uv_executable(self.path("runtime"))
        python = self.adapter.venv_python(self.path(environment.relative_path))
        preparation = self.helper("lock-inputs", environment=name)
        lock = self.fact(lock_path, hashed=True)
        if preparation != {"lock_exists": lock.exists}:
            raise IntegrityError("requirements lock state changed", step_id=self.step_id)
        uv_verified = False
        extra_env = getattr(self.adapter, "environment_command_env", None)
        for index, argv in enumerate(self.adapter.environment_commands(self.recipe, environment, self.plan.root)):
            if argv and argv[0] == uv and not uv_verified:
                self.verify_uv(uv, environment.uv_version)
                uv_verified = True
            extra = {} if extra_env is None else extra_env(self.recipe, environment, self.plan.root, index)
            self.run(argv, env={**self.env, **extra} if extra else None)
        if not uv_verified:
            self.verify_uv(uv, environment.uv_version)
        if not lock.exists:
            if environment.requirements.mode == "resolve-once":
                inputs = [self.path(next(s.relative_path for s in self.recipe.sources if s.name == p.source), p.path)
                          for p in environment.requirements.input_paths]
                inputs.append(self.path(".astrid-engine/environments", name, "requirements.in"))
                windows_whisper = (self.recipe.engine == "comfyui"
                                   and self.recipe.platform == "windows-x86_64-cu130")
                build_constraints = self.path(".astrid-engine/environments", name,
                                              "whisper-compile-build-constraints.txt")
                if windows_whisper:
                    self.helper("stage-whisper-artifacts", environment=name)
                self.run((uv, "--no-config", "pip", "compile", "--python", python,
                          "--no-sources", "--generate-hashes", "--only-binary", ":all:",
                          *(("--no-binary", "openai-whisper")
                            if (self.recipe.engine == "comfyui"
                                and self.recipe.platform == "windows-x86_64-cu130") else ()),
                          *(("--build-constraints", build_constraints) if windows_whisper else ()),
                          "--exclude-newer", environment.requirements.exclude_newer,
                          "--index-url", "https://pypi.org/simple", "-o", lock_path + ".tmp", *inputs))
            self.helper("commit-lock", environment=name)
        lock = self.fact(lock_path, hashed=True)
        if not lock.regular or lock.symlink or not lock.sha256:
            raise IntegrityError("hash-bearing requirements lock was not persisted", step_id=self.step_id)
        # Persist the resolved lock identity before installing anything; retries
        # may repair the environment but can never silently re-resolve this lock.
        self.locks[name] = lock.sha256
        self.write(state_path, {**identity, "requirements_lock_sha256": lock.sha256, "validated": False})
        self.helper("install-locks", environment=name)
        support = self.path(".astrid-engine/environments", name, "support.lock")
        whisper_build_constraints = self.path(".astrid-engine/environments", name,
                                             "whisper-build-constraints.lock")
        wheels = self.path(".astrid-engine/environments", name, "wheels.lock")
        sync = (uv, "--no-config", "pip", "sync", "--python", python,
                "--index-url", "https://pypi.org/simple", "--require-hashes")
        if (self.recipe.engine == "comfyui" and self.recipe.platform == "linux-x86_64-cu130"
                and environment.requirements.mode == "packaged"):
            sync += ("--only-binary", ":all:", "--no-binary", "openai-whisper",
                     "--no-binary", "argbind", "--no-binary", "randomname",
                     "--build-constraints", support)
        elif (self.recipe.engine == "comfyui" and self.recipe.platform == "windows-x86_64-cu130"
              and environment.requirements.mode == "resolve-once"):
            sync += ("--only-binary", ":all:", "--no-binary", "openai-whisper",
                     "--build-constraints", whisper_build_constraints)
        self.run((*sync, support))
        for install in environment.source_installs:
            cwd = self.path(next(s.relative_path for s in self.recipe.sources if s.name == install.source))
            argv = tuple(a.format_map(self.placeholder_values(environment)) for a in install.argv)
            if "--no-deps" not in argv or "--no-build-isolation" not in argv:
                raise RecipeValidationError("source install must disable dependency resolution and build isolation",
                                            step_id=self.step_id)
            self.run(argv, cwd=cwd)
        if environment.final_wheels:
            self.run((uv, "--no-config", "pip", "install", "--python", python,
                      "--force-reinstall", "--no-deps", "--require-hashes", "-r", wheels))
        self.run((uv, "--no-config", "pip", "check", "--python", python))
        self.write_install_receipts(environment)
        if not self.environment_probe(environment, lock.sha256):
            raise IntegrityError("environment final verification failed", step_id=self.step_id)
        self.write(state_path, {**identity, "requirements_lock_sha256": lock.sha256, "validated": True})
        return "executed", {"requirements_lock_sha256": lock.sha256}

    def write_install_receipts(self, environment):
        """Persist per-wheel receipts after the hash-pinned (--require-hashes) install.

        uv leaves archive_info empty, so the later probe relies on these receipts
        plus the installed RECORD digest captured here.
        """
        if not environment.final_wheels:
            return
        from .engine_runner_target import _RECEIPT_SCRIPT, receipt_name
        python = self.adapter.venv_python(self.path(environment.relative_path))
        wheels = {w.name: {"version": w.version} for w in environment.final_wheels}
        result = self.run((python, "-I", "-c", _RECEIPT_SCRIPT, _json({"wheels": wheels})),
                          env={**self.env, "CUDA_VISIBLE_DEVICES": ""})
        try:
            digests = json.loads(result.stdout)["record_sha256"]
        except (ValueError, KeyError, TypeError):
            raise IntegrityError("installed wheel RECORD digests are unreadable", step_id=self.step_id)
        for wheel in environment.final_wheels:
            digest = digests.get(wheel.name) if isinstance(digests, dict) else None
            if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
                raise IntegrityError("installed wheel RECORD digest is missing", step_id=self.step_id)
            self.write(self.path(".astrid-engine/environments", environment.name, receipt_name(wheel.name)),
                       {"name": wheel.name, "version": wheel.version, "url": wheel.url,
                        "sha256": wheel.sha256, "record_sha256": digest})

    def verify_uv(self, executable, version):
        result = self.run((executable, "--version"))
        if result.stdout_truncated or result.stdout.split()[:2] != ["uv", version]:
            raise IntegrityError("uv version differs from recipe", step_id=self.step_id)

    def environment_probe(self, environment, lock_digest):
        # This is static product verification code, never recipe-supplied code
        # or an installer blob. It runs under the context's process custody.
        from .engine_runner_target import _ENV_PROBE
        value = self.helper("environment-spec", environment=environment.name)
        if (set(value) != {"expected", "requirements_lock_sha256"}
                or not isinstance(value["expected"], dict)
                or value["requirements_lock_sha256"] != lock_digest):
            raise IntegrityError("environment probe inputs differ from persisted lock", step_id=self.step_id)
        python = self.adapter.venv_python(self.path(environment.relative_path))
        env = {**self.env, "CUDA_VISIBLE_DEVICES": ""}
        probe = self.run((python, "-I", "-c", _ENV_PROBE, _json(value["expected"])), env=env, check=False)
        if probe.exit_code:
            return False
        uv = self.adapter.uv_executable(self.path("runtime"))
        return self.run((uv, "--no-config", "pip", "check", "--python", python),
                        env=env, check=False).exit_code == 0

    def start(self, *, readonly=False):
        launch = self.launch_spec()
        probe = self.service("probe", launch=launch)
        if probe["state"] == "owned":
            return "skipped", {"owner_id": self.service_owner, "launch_sha256": _sha(launch),
                               "cuda_visible_devices": self.visibility}
        if readonly:
            raise EndpointHealthError("owned engine server is absent", step_id=self.step_id)
        result = self.service("start", launch=launch)
        if result["state"] != "owned":
            raise self._custody_refusal(EndpointOwnershipError, "server start did not establish ownership",
                                        reason="endpoint_unowned", step_id=self.step_id)
        return "executed", {"owner_id": self.service_owner, "launch_sha256": _sha(launch),
                            "cuda_visible_devices": self.visibility}

    def check_health(self):
        limit = min(self.deadline, time.monotonic() + self.recipe.health.timeout_seconds)
        value = self.service("health", launch=self.launch_spec(), deadline=limit)
        if value["state"] != "owned":
            raise EndpointHealthError("owned engine is absent", step_id=self.step_id)
        digest = value["object_info_sha256"]
        if (value["healthy"] is not True or value["required_nodes_present"] is not True
                or not isinstance(digest, str) or not _DIGEST.fullmatch(digest)):
            raise EndpointHealthError("engine health or required nodes failed", step_id=self.step_id)
        self.health = HealthEvidence("healthy", _now(), digest, True)
        return "skipped", {"object_info_sha256": digest, "required_nodes_present": True}

    def execute(self, step, *, readonly=False):
        self.step_id = step.id
        _deadline(self.deadline, step.id)
        if not set(step.depends_on).issubset({s.id for s in self.steps if s.validation == "passed"}):
            raise IntegrityError("step dependencies have not passed", step_id=step.id)
        if step.kind == "source":
            action, facts = self.source(next(s for s in self.recipe.sources if "source:" + s.name == step.id), readonly=readonly)
        elif step.kind == "environment":
            action, facts = self.environment(next(e for e in self.recipe.environments if "environment:" + e.name == step.id), readonly=readonly)
        elif step.kind == "start":
            action, facts = self.start(readonly=readonly)
        else:
            action, facts = self.check_health()
            if not readonly and any(s.action == "executed" for s in self.steps):
                action = "executed"
        self.steps.append(StepReceipt(step.id, step.kind, action, "passed", facts))

    def receipt(self, status, error_code=None):
        return InstallReceipt("astrid.engine-install.v1", self.receipt_id, self.plan.engine,
                              self.plan.platform, self.plan.placement, self.plan.root, status, False,
                              self.plan.recipe_sha256, self.plan.models_lock_sha256, dict(self.locks),
                              dict(self.commits), tuple(self.models), tuple(self.steps), self.health,
                              self.started_at, None if status == "installing" else _now(), error_code,
                              models_root=self.plan.models_root,
                              managed_offer_sha256=self.managed_offer_sha256)


SANITY_CMD_ENV = "ASTRID_ENGINE_SANITY_CMD"


def install_engine(plan: InstallPlan, *, context: ExecutionContext,
                   adapter: PlatformAdapter, deadline: Deadline, sanity_cmd: str | None = None,
                   managed_offer_sha256: str | None = None, before_managed_install=None) -> InstallReceipt:
    """Install the engine. ``sanity_cmd`` (default: ``ASTRID_ENGINE_SANITY_CMD``) runs once after the
    last environment step and before start; a failure aborts the install there. The install is
    model-free (Plan 32 T5h): align fetches the models a job's manifest needs.
    """
    sanity_cmd = sanity_cmd if sanity_cmd is not None else os.environ.get(SANITY_CMD_ENV, "")
    runner = _Runner(plan, context, adapter, deadline)
    if ((managed_offer_sha256 is None) != (before_managed_install is None)
            or managed_offer_sha256 is not None and (
                not isinstance(managed_offer_sha256, str) or not _DIGEST.fullmatch(managed_offer_sha256)
                or not callable(before_managed_install) or plan.placement != "local")):
        raise RecipeValidationError("invalid install receipt evidence")
    runner.managed_offer_sha256 = managed_offer_sha256
    with context.acquire_install_lock(plan.root, deadline=deadline, kind="install"):
        # The consent/capacity check is refreshed under the existing transaction
        # lock, before stopping an engine or rewriting its receipt or environment.
        if before_managed_install is not None:
            before_managed_install()
        from .engine_custody import stop_engine_for_converge
        stop_engine_for_converge(plan, context=context, deadline=deadline)
        # Also bind installed target code/data before any source/environment action.
        runner.step_id = "helper-identity"
        try:
            if runner.helper("identity") != {"helper_sha256": runner.helper_sha256}:
                raise IntegrityError("target engine helper identity differs", step_id=runner.step_id)
        except EngineError as exc:
            if exc.step_id is None:
                exc.step_id = runner.step_id
            raise
        runner.step_id = None
        previous = runner.optional_json(runner.path(_RECEIPT))
        if previous is not None:
            parsed = _parse_receipt(previous, plan)
            if plan.models_root is None and parsed.models_root is not None:
                plan = plan_from_receipt(runner.recipe, parsed, root=plan.root, placement=plan.placement)
                runner.plan = plan
            if parsed.error_code == "custody_unresolved":
                handle = next((s.facts.get("recovery_handle") for s in reversed(parsed.steps)
                               if s.facts.get("recovery_handle")), None)
                raise runner._custody_refusal(
                    CustodyUnresolved, "recover the exact prior command before retrying installation",
                    reason="cleanup_unconfirmed",
                    step_id=next((s.id for s in reversed(parsed.steps) if s.validation == "failed"), None),
                    recovery_handle=handle)
        context.ensure_dir(runner.path(".astrid-engine"), deadline=deadline)
        runner.write(runner.path(_RECEIPT), runner.receipt("installing"))
        try:
            sanity_pending = bool(sanity_cmd.strip())
            for step in plan.steps:
                if sanity_pending and step.kind not in {"source", "environment"}:
                    sanity_pending = False
                    runner.sanity(sanity_cmd)
                runner.execute(step)
                runner.write(runner.path(_RECEIPT), runner.receipt("installing"))
            # Revalidate pinned trees after package builds, and lock/model facts
            # immediately before committing admission. No installer runs here.
            for source in runner.recipe.sources:
                runner.step_id = "source:" + source.name
                runner.source(source, readonly=True)
            for environment in runner.recipe.environments:
                runner.step_id = "environment:" + environment.name
                runner.environment(environment, readonly=True)
            runner.step_id = "health"
            _, facts = runner.check_health()
            runner.steps[-1] = replace(runner.steps[-1], facts=facts)
            result = runner.receipt("installed")
            runner.write(runner.path(_RECEIPT), result)
            return result
        except EngineError as exc:
            if exc.step_id is None:
                exc.step_id = runner.step_id
            step = next((s for s in plan.steps if s.id == runner.step_id), None)  # None: the sanity hook
            exc.diagnostics = _failure_diagnostics(exc)
            if step is not None:
                facts = {"error_code": exc.code, **exc.diagnostics}
                if exc.recovery_handle is not None:
                    facts["recovery_handle"] = exc.recovery_handle
                failed = StepReceipt(step.id, step.kind, "executed", "failed", facts)
                indexes = [i for i, s in enumerate(runner.steps) if s.id == step.id]
                if indexes:
                    runner.steps[indexes[0]] = failed
                else:
                    runner.steps.append(failed)
            # Never mask timeout/cancellation/custody with a failed journal write.
            # No new cleanup deadline is invented; context owns recovery custody.
            try:
                runner.write(runner.path(_RECEIPT), runner.receipt("failed", exc.code))
            except (EngineError, OSError):
                pass
            raise


def _failure_diagnostics(exc):
    """Bounded, secret-free detail for a failed step: fixed reason text and porcelain paths/status only.

    Every typed failure carries a closed-vocabulary reason. Transport messages
    and captured command output never reach the receipt or the caller here.
    """
    reason = engine_reason(exc.reason)
    diagnostics = {"reason": reason} if reason is not None else {}
    porcelain = getattr(exc, "porcelain", None)
    if porcelain:
        diagnostics["porcelain"] = "\n".join(porcelain)
    return diagnostics


def _parse_receipt(raw, plan):
    """Strict JSON receipt reconstruction; a receipt is evidence, never instructions."""
    def obj(value, cls):
        if cls is InstallReceipt and isinstance(value, Mapping):
            value = {"failed_step_id": None, "models_root": None, "managed_offer_sha256": None, **value}
            value.pop("helper_sha256", None)
        if not isinstance(value, Mapping) or set(value) != {f.name for f in fields(cls)}:
            raise IntegrityError("invalid install receipt fields")
        return dict(value)
    value = obj(raw, InstallReceipt)
    for key in ("engine", "platform", "placement", "root"):
        if value[key] != getattr(plan, key):
            raise IntegrityError("install receipt identity differs")
    # The receipt records the model directory it bound. A plan that names one must match it; a plan
    # that names none (readers of an existing install) takes the receipt's record.
    if value["root"] != plan.root:
        raise IntegrityError("install receipt root differs")
    if value["placement"] != plan.placement:
        raise IntegrityError("install receipt placement differs")
    if value["models_root"] is not None:
        _models_root(value["root"], value["models_root"])
    if plan.models_root is not None and value["models_root"] != plan.models_root:
        raise IntegrityError("install receipt identity differs")
    if (value["schema"] != "astrid.engine-install.v1" or value["qualified"] is not False
            or value["status"] not in ("installing", "installed", "failed")
            or not isinstance(value["receipt_id"], str) or not 1 <= len(value["receipt_id"]) <= 256):
        raise IntegrityError("invalid install receipt state")
    try:
        for key in ("recipe_sha256", "models_lock_sha256"):
            if not isinstance(value[key], str) or not _DIGEST.fullmatch(value[key]):
                raise ValueError
        managed_digest = value["managed_offer_sha256"]
        if managed_digest is not None and (not isinstance(managed_digest, str)
                or not _DIGEST.fullmatch(managed_digest) or value["placement"] != "local"):
            raise ValueError
        for key in ("started_at", "completed_at"):
            stamp = value[key]
            if stamp is not None and datetime.fromisoformat(stamp).utcoffset() is None:
                raise ValueError
        if value["started_at"] is None:
            raise ValueError
        if value["error_code"] is not None and (not isinstance(value["error_code"], str)
                or not re.fullmatch("[a-z_]+", value["error_code"])):
            raise ValueError
        failed_step = value["failed_step_id"]
        if failed_step is not None and (
                not isinstance(failed_step, str)
                or value["status"] != "failed"):
            raise ValueError
        for key in ("requirements_locks", "source_commits"):
            if not isinstance(value[key], Mapping):
                raise ValueError
        if not all(isinstance(v, str) and _DIGEST.fullmatch(v) for v in value["requirements_locks"].values()):
            raise ValueError
        if not all(isinstance(v, str) and re.fullmatch("[0-9a-f]{40}", v) for v in value["source_commits"].values()):
            raise ValueError
        if not isinstance(value["models"], (list, tuple)) or not isinstance(value["steps"], (list, tuple)):
            raise ValueError
        # Preserve old receipt paths as historical evidence alongside the current binding.
        model_roots = (effective_models_root(plan.root, value["models_root"]) + "/",)
        if value["models_root"] is None:
            model_roots += (plan.root + "/models/",)
        models = []
        for model_raw in value["models"]:
            row = obj(model_raw, DownloadResult)
            if (not isinstance(row["model"], str) or not isinstance(row["path"], str)
                    or not row["path"].startswith(model_roots) or row["verified"] is not True
                    or row["action"] not in {"downloaded", "resumed", "skipped"}
                    or type(row["bytes"]) is not int or row["bytes"] < 0
                    or not isinstance(row["sha256"], str) or not _DIGEST.fullmatch(row["sha256"])
                    or type(row["resumed_from_bytes"]) is not int or row["resumed_from_bytes"] < 0):
                raise ValueError
            models.append(DownloadResult(**row))
        models = tuple(models)
        # Legacy receipts also carry one kind == "model" step per model row. Their shape is checked
        # here; ordinary rows are omitted from current-plan comparison, except for custody evidence.
        step_rows = [obj(v, StepReceipt) for v in value["steps"]]
        for row in step_rows:
            if row["kind"] == "model" and (not isinstance(row["id"], str) or not row["id"].startswith("model:")
                    or row["action"] not in {"executed", "skipped"} or row["validation"] not in {"passed", "failed"}
                    or not isinstance(row["facts"], Mapping)):
                raise ValueError
            if (row["kind"] == "model" and value["status"] == "failed"
                    and value["error_code"] == "custody_unresolved"
                    and "recovery_handle" in row["facts"]
                    and (not isinstance(row["facts"]["recovery_handle"], str)
                         or not row["facts"]["recovery_handle"])):
                raise ValueError
        # Old receipts normally discard model rows from the current step projection. Keep a
        # recovery-bearing one in failed custody receipts so a retry can resume exact custody.
        steps = tuple(StepReceipt(**row) for row in step_rows
                      if row["kind"] != "model" or value["status"] == "failed"
                      and value["error_code"] == "custody_unresolved"
                      and "recovery_handle" in row["facts"])
        health = None if value["health"] is None else HealthEvidence(**obj(value["health"], HealthEvidence))
        if len({s.id for s in steps}) != len(steps):
            raise ValueError
        for step in steps:
            if (not isinstance(step.id, str) or not isinstance(step.kind, str)
                    or step.action not in {"executed", "skipped"} or step.validation not in {"passed", "failed"}
                    or not isinstance(step.facts, Mapping)
                    or not all(isinstance(k, str) and (v is None or type(v) in {str, int, bool})
                               for k, v in step.facts.items())):
                raise ValueError
        if health is not None and (
                health.status not in {"healthy", "unhealthy", "unknown"}
                or type(health.required_nodes_present) is not bool
                or datetime.fromisoformat(health.checked_at).utcoffset() is None
                or health.object_info_sha256 is not None and (
                    not isinstance(health.object_info_sha256, str)
                    or not _DIGEST.fullmatch(health.object_info_sha256))):
            raise ValueError
        if value["status"] == "installed" and (
                any(s.validation != "passed" for s in steps) or health is None
                or health.status != "healthy" or health.required_nodes_present is not True
                or not isinstance(health.object_info_sha256, str) or not _DIGEST.fullmatch(health.object_info_sha256)
                or value["completed_at"] is None or value["error_code"] is not None):
            raise ValueError
    except (TypeError, ValueError, KeyError) as exc:
        raise IntegrityError("invalid install receipt evidence") from exc
    return InstallReceipt(**{**value, "models": models, "steps": steps, "health": health})


def refresh_installed_launch(runner, raw, *, start_action, start_facts, health_action, health_facts, check):
    """Commit verified live launch facts while the caller holds the install lock.

    Preserve the raw receipt, including legacy rows that its parsed projection drops.
    A failed or cancelled pre-commit check leaves it untouched. An exception after
    atomic replace never restores the stale receipt.
    """
    original = _parse_receipt(raw, runner.plan)
    if original.status != "installed":
        raise IntegrityError("managed launch requires a completed installation")
    require_current_receipt(original, runner.plan, runner.recipe)
    if (runner.health is None or not isinstance(runner.service_owner, str) or not runner.service_owner
            or not isinstance(runner.health.object_info_sha256, str)
            or not _DIGEST.fullmatch(runner.health.object_info_sha256)
            or start_action not in {"executed", "skipped"}
            or health_action not in {"executed", "skipped"}
            or start_facts != {"owner_id": runner.service_owner, "launch_sha256": _sha(runner.launch_spec()),
                               "cuda_visible_devices": runner.visibility}
            or health_facts != {"object_info_sha256": runner.health.object_info_sha256,
                                "required_nodes_present": runner.health.required_nodes_present}
            or runner.health.status != "healthy" or runner.health.required_nodes_present is not True):
        raise IntegrityError("live launch evidence is not verified")
    updated = copy.deepcopy(raw)
    for step in updated["steps"]:
        if step["kind"] == "start":
            step.update(action=start_action, validation="passed", facts={**step["facts"], **start_facts})
        elif step["kind"] == "health":
            step.update(action=health_action, validation="passed", facts={**step["facts"], **health_facts})
    updated["health"] = _plain(runner.health)
    _parse_receipt(updated, runner.plan)
    path = runner.path(_RECEIPT)
    check()
    if runner.context.read_json(path, deadline=runner.deadline) != raw:
        raise IntegrityError("installed receipt changed during managed preparation")
    check()
    runner.context.write_json_atomic(path, updated, deadline=runner.deadline)
    committed = runner.context.read_json(path, deadline=runner.deadline)
    if committed != updated:
        raise IntegrityError("committed installed receipt differs from verified launch")
    _parse_receipt(committed, runner.plan)
    fact = runner.context.file_fact(path, hash_bytes=True, deadline=runner.deadline)
    expected = _json(committed).encode("utf-8")
    if (not fact.exists or not fact.regular or fact.symlink or fact.bytes != len(expected)
            or fact.sha256 != hashlib.sha256(expected).hexdigest()):
        raise IntegrityError("committed installed receipt bytes differ")
    return fact.sha256


def engine_status(engine: EngineId, *, platform: PlatformKey, placement: Placement, root: TargetPath,
                  context: ExecutionContext, deadline: Deadline) -> InstallReceipt | None:
    recipe = recipes._reload(engine, platform, getattr(context, "admission", None))
    plan = plan_install(recipe, root=root, placement=placement)
    # No platform implementation import is needed for a read-only Linux status.
    # The same target path/launch spelling is supplied by the context's adapter
    # only through A2's platform factory when a receipt actually exists.
    _deadline(deadline)
    if context.platform != platform or context.placement != placement:
        raise UnsupportedPlatform("status context does not match requested target")
    if platform.startswith("windows-"):
        raise UnsupportedPlatform("Windows status requires the A7 adapter")
    path = posixpath.join(plan.root, _RECEIPT)
    fact = context.file_fact(path, hash_bytes=False, deadline=deadline)
    if fact.symlink:
        raise UnsafePathError("install receipt is a symlink")
    if not fact.exists:
        return None
    if fact.symlink or not fact.regular or fact.bytes is None or fact.bytes > 1024 * 1024:
        raise IntegrityError("invalid install receipt file")
    receipt = _parse_receipt(context.read_json(path, deadline=deadline), plan)
    plan = plan_from_receipt(recipe, receipt, root=root, placement=placement)
    if receipt.status != "installed":
        return receipt
    try:
        require_current_receipt(receipt, plan, recipe)
    except IntegrityError:
        return replace(receipt, status="failed", error_code="integrity_failed", failed_step_id="receipt-evidence",
                       health=HealthEvidence("unhealthy", _now(), None, False), models=(), steps=())
    # Lazy optional production adapter dependency, absent from lookup/planning.
    try:
        from .engine_platforms import platform_adapter
    except ImportError as exc:
        raise UnsupportedPlatform("installed status requires the A2 production Linux adapter") from exc
    start_facts = next(step.facts for step in receipt.steps if step.kind == "start")
    if "cuda_visible_devices" not in start_facts:
        raise IntegrityError("installed launch has no bound GPU visibility")
    runner = _Runner(plan, context, platform_adapter(platform), deadline,
                     visibility=start_facts["cuda_visible_devices"])
    runner.receipt_id, runner.started_at = receipt.receipt_id, receipt.started_at
    failed_step_id = "helper-identity"
    try:
        for environment in runner.recipe.environments:
            failed_step_id = "environment:" + environment.name
            runner.step_id = failed_step_id
            runner.environment_state(environment)
        failed_step_id = "helper-identity"
        runner.step_id = failed_step_id
        if runner.helper("identity") != {"helper_sha256": runner.helper_sha256}:
            raise IntegrityError("target engine helper identity differs")
        for step in plan.steps:
            failed_step_id = step.id
            runner.execute(step, readonly=True)
        failed_step_id = "receipt-evidence"
        if (runner.locks != receipt.requirements_locks or runner.commits != receipt.source_commits
                or runner.health.object_info_sha256 != receipt.health.object_info_sha256):
            raise IntegrityError("current evidence differs from installed receipt")
    except CustodyUnresolved as exc:
        if not hasattr(exc, "custody_details"):
            runner.custody_error(exc, "cleanup_unconfirmed")
        raise
    except DeadlineExceeded:
        raise
    except EngineError as exc:
        # Use the active trusted boundary, never transport-supplied step IDs,
        # exception text, command output, recovery handles or arbitrary facts.
        code = exc.code if isinstance(exc.code, str) and exc.code in _STATUS_ERROR_CODES else EngineError.code
        return replace(receipt, status="failed", health=HealthEvidence("unhealthy", _now(), None, False),
                       error_code=code,
                       failed_step_id=failed_step_id if failed_step_id in _status_step_ids(plan) else None,
                       # The prior inventory describes the last install, not this failed revalidation.
                       models=(), steps=())
    return replace(receipt, steps=tuple(runner.steps), models=tuple(runner.models), health=runner.health)

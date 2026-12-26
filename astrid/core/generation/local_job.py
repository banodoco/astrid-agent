"""``astrid generate <entry> --placement local --job FILE --out DIR --json`` (Plan 32 T4g).

The pod-side command of a rented machine: read the ``astrid.machine-job.v1``
file the controller wrote, resolve the entry's requirements manifest, and run
the one local run path with the job's ``align``. Progress goes to
``ASTRID_PROGRESS_PATH``.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any

SCHEMA = "astrid.machine-job.v1"
ALIGN_MODES = ("align", "check", "trust")
#: The ``kind`` of a job the common runner hands to the selected engine's ``execute``.
MACHINE_JOB = "astrid.machine-job.v1/execute"


class JobFileError(ValueError):
    """The job file is unreadable or not an astrid.machine-job.v1 document."""


class JobInputError(JobFileError):
    """An explicitly rejected public generation input."""


def _verify_worker_job(body: dict[str, Any]) -> bool:
    """Only the controller launch can bind a worker job, never the file itself."""
    from astrid.core.execution.machine_run import MachineJob

    expected = os.environ.get(MachineJob.WORKER_DIGEST_ENV)
    if expected is None and "admission" not in body:
        return False  # Existing standalone v1 local job.
    if not expected or MachineJob.worker_digest(body) != expected:
        raise JobInputError("worker job differs from the admitted request or lacks trusted context")
    return True


def read_job(path: str | Path) -> dict[str, Any]:
    try:
        body = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise JobFileError(f"job file could not be read: {path}: {exc}") from exc
    if not isinstance(body, dict) or body.get("schema") != SCHEMA:
        raise JobFileError(f"job file is not {SCHEMA}")
    _verify_worker_job(body)
    if body.get("align") not in ALIGN_MODES:
        raise JobFileError(f"job align must be one of {', '.join(ALIGN_MODES)}")
    if not isinstance(body.get("inputs"), dict):
        raise JobFileError("job inputs must be an object")
    from .node_approvals import _records
    try:
        body["code_approvals"] = _records(body.get("code_approvals", []))
    except ValueError as exc:
        raise JobFileError("job code approvals are invalid") from exc
    if "generation_settings" in body:
        projected = body["generation_settings"]
        if (not isinstance(projected, dict) or set(projected) != {"models"}
                or not isinstance(projected["models"], dict)
                or set(projected["models"]) != {"trust_unchanged"}
                or type(projected["models"]["trust_unchanged"]) is not bool):
            raise JobFileError("job generation settings must declare boolean models.trust_unchanged")
    volume = body.get("storage_volume")
    if volume is not None:
        if (not isinstance(volume, dict) or set(volume) != {"id", "size_gb", "mount_path"}
                or not isinstance(volume["id"], str) or not volume["id"].strip()
                or type(volume["size_gb"]) is not int or volume["size_gb"] <= 0
                or not isinstance(volume["mount_path"], str)
                or not Path(volume["mount_path"]).is_absolute()
                or ".." in Path(volume["mount_path"]).parts):
            raise JobFileError("job storage volume must declare an id, positive size_gb and absolute mount_path")
    return body


def run_job(entry: str, job_path: str | Path, out: str | Path, *, mode: str | None = None,
            align: str | None = None) -> dict[str, Any]:
    """Run with this job's validated trust choice scoped to the execution."""
    from . import settings
    from .model_storage import DECLARED_VOLUME, DeclaredVolume
    from .target_inventory import POD_ALIGN

    job = read_job(job_path)
    if align is not None and align not in ALIGN_MODES:
        raise JobFileError(f"align must be one of {', '.join(ALIGN_MODES)}")
    token = POD_ALIGN.set(align or job['align'])
    volume = job.get("storage_volume")
    storage_token = DECLARED_VOLUME.set(
        DeclaredVolume(Path(volume["mount_path"]), volume["size_gb"]) if volume is not None else None)
    projected = job.get("generation_settings")
    policy = settings.using_model_trust_unchanged(
        projected["models"]["trust_unchanged"] if projected is not None else True)
    try:
        with policy:
            return _run_job(entry, job, out, mode=mode, align=align)
    finally:
        DECLARED_VOLUME.reset(storage_token)
        POD_ALIGN.reset(token)


def _admit_local_build(proposal, *, task: str, attempt: str) -> dict[str, Any]:
    """Retain the local host's proposal before its output hook can run."""
    from astrid.core.execution.build_commitment import freeze_proposal_authority, retain_context
    from astrid.core.execution.host_errors import HostError

    try:
        retained = retain_context(freeze_proposal_authority(None, proposal), task_id=task, attempt_id=attempt)
    except HostError as exc:
        raise JobInputError(str(exc)) from exc
    if retained is None or len(retained.output_roles) != 1:
        raise JobInputError("local build admission requires one output role")
    return retained.for_role(retained.output_roles[0])


def _run_job(entry: str, job: dict[str, Any], out: str | Path, *, mode: str | None = None,
             align: str | None = None) -> dict[str, Any]:
    """Run one job file locally. Only standalone v1 jobs accept overrides."""
    placement_class = "runpod"  # Legacy pod contract.
    trusted = _verify_worker_job(job)
    if trusted:
        if (entry != (job["entry"] or "workflow") or mode is not None and mode != job["mode"]
                or align is not None and align != job["align"]):
            raise JobInputError("worker command differs from the admitted entry, mode or align")
        if "admission" in job:
            admission = job["admission"]
            placement_class = admission["placement_class"]
            for name, digest in admission["file_sha256"].items():
                path = Path(name)
                if path.is_symlink() or not path.is_file():
                    raise JobInputError("admitted worker input is not a regular file")
                with path.open("rb") as stream:
                    if hashlib.file_digest(stream, "sha256").hexdigest() != digest:
                        raise JobInputError("worker input differs from its admitted digest")

    from astrid.core.generation import entries
    from astrid.core.generation.progress import write_progress

    write_progress("prepare")
    if align is not None and align not in ALIGN_MODES:
        raise JobFileError(f"align must be one of {', '.join(ALIGN_MODES)}")
    discovery = entries._EntryDiscovery()
    inputs = dict(job["inputs"])
    execution = job.get("execution")
    if execution is not None:
        if not isinstance(execution, dict):
            raise JobFileError("job execution must be an object")
        execution = dict(execution)
    task = job.get("task_identity") or "pod-job"
    attempt = job.get("attempt_identity") or "-"
    if job.get("entry") not in (None, entry) and entry != "workflow":
        raise JobFileError(f"job entry {job.get('entry')!r} differs from the requested {entry!r}")
    described = None
    if entry != "workflow" and execution is None:
        described = discovery.find_entry(entry)
        if described is None:
            raise JobFileError(f"entry {entry!r} is not available on this machine")
    name, engine = _selected_engine(job, described, trusted=trusted)
    local_admission = {}
    if entry != "workflow" and (execution is None or (
            execution.get("build_execution_context") is None
            and "task_identity" not in job and "attempt_identity" not in job)):
        # A prepared claim must carry its existing admission. Eligible local
        # builds may request host authority; the pack decides whether it needs it.
        def admit_build(proposal):
            from uuid import uuid4

            return _admit_local_build(proposal,
                task=job.get("task_identity") or f"local-job-{uuid4().hex}",
                attempt=f"local-attempt-{uuid4().hex}")

        local_admission = {"admit_build": admit_build}
    bindings = None
    if execution is not None:
        bindings = job.get("bindings", json.loads(execution.get("workflow_inputs") or "{}"))
        if not isinstance(bindings, dict):
            raise JobFileError("job entry bindings must be an object")
    # Plan 12 E1: the one selected engine owns execution; this runner names no engine.
    return engine.execute({
        "kind": MACHINE_JOB, "engine": name, "entry": entry, "described": described, "inputs": inputs,
        "execution": execution, "bindings": bindings, "out": Path(out), "task_identity": task,
        "attempt_identity": attempt, "mode": mode or job.get("mode"), "align": align or job["align"],
        "discovery": discovery, "code_approvals": job["code_approvals"],
        "placement_class": placement_class, **local_admission})


def _selected_engine(job: dict[str, Any], described: dict[str, Any] | None, *,
                     trusted: bool) -> tuple[str, Any]:
    """The one generation.engine for this job, from its admission, its document or its entry.

    An engine absent from all three sources is not refused universally; the trust scope decides.
    ``trusted=True`` (a controller-bound worker job) must carry its engine: an absent one is refused
    before any execution rather than silently defaulting to ComfyUI, which is how a legacy worker
    document that dropped ``policy["engine"]`` used to run the wrong engine. ``trusted=False`` (a
    standalone v1 local job) is not refused: it retains the explicit ``"comfyui"`` compatibility
    default, matching ``astrid/sdk/generation.py:2460``, where the SDK prepares only ComfyUI
    workflows and defaults ``remote_engine`` the same way; such a document names no engine in any
    source yet legitimately runs once on that default.
    """
    from astrid.core.generation import entries
    from astrid.core.generation.targets import canonical_engine

    admitted = (job.get("admission") or {}).get("engine_ref")
    choices = [canonical_engine(value) for value in (admitted, job.get("engine"), (described or {}).get("engine"))
               if value is not None]
    if len(set(choices)) > 1:
        raise JobInputError(f"job engine choices disagree: {', '.join(sorted(set(choices)))}")
    if not choices:
        if trusted:
            raise JobInputError("worker job names no admitted generation.engine")
        name = "comfyui"
    else:
        name = choices[0]
    engine = entries.engine_table().get(name)
    if engine is None or not callable(getattr(engine, "execute", None)):
        raise JobInputError(f"no admitted generation.engine contribution implements {name!r}")
    return name, engine

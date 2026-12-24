"""The rented job's hand-off to the pod's resident pack host (Plan 54 SP-3, claim 1).

``machine.generation_admission_command`` used to start one interpreter per job for
the admission (``python -m astrid.packs.runpod.admitted_job``) plus one for
``active-job.json``. Both starts are gone: the job's own shell command publishes
one frame into the resident pack host's inbox and waits for the host to write
``result.json``.

The host — the pod's one long-lived pack host, already resident — performs the
job's single admission, ``WorkspaceClient.admit_task(..., idempotency_key=<the
job's stored key>)``, over the prepared connection the frame names (the reset
publishes it), then observes the task to its terminal state and writes the result
the controller reads. ``claim_next`` and ``claim_delegated_child`` are never used
here: they claim work that is already queued and neither takes the caller's key.

Two processes, two halves:

* the job's shell command writes ``<inbox>/<token>.frame.json`` — a
  ``astrid.host-inbox.v1`` document naming the shipped job document, the run
  root, the result path, the prepared connection and the transport deadline;
* :class:`HostJobInbox` runs in the host's claim loop, claims one frame at a
  time, admits it once and watches it on a daemon thread, because the host must
  stay free to claim and serve the task it just admitted.

No custody moves: the controller still reads ``result.json`` and the run's
manifest from the pod filesystem on either route.
"""

from __future__ import annotations

import json
import os
import threading
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

#: The shipped job document's schema (``machine.JOB_NAME`` on the pod).
SCHEMA = "astrid.machine-job.v1"
#: The frame the job's shell command publishes into the host's inbox.
FRAME_SCHEMA = "astrid.host-inbox.v1"
#: The job-document key naming the retained generation session this job is served by.
SESSION_KEY = "generation_session"
#: The admitted-spec key the pack host reads to select the retained child.
SPEC_KEY = "generation_session"
#: The host's inbox directory name, under its ``--support-root``. The pod's host is
#: launched with ``--support-root <ASTRID_RUNTIME_DATA_ROOT>/runtime``
#: (``astrid_runtime.paths.RuntimePaths.runtime_support``), so both sides derive one
#: path from the data root the pod already exports.
INBOX_DIRNAME = "job-inbox"
#: The support directory under the data root (``RuntimePaths.runtime_support``).
SUPPORT_DIRNAME = "runtime"
FRAME_SUFFIX = ".frame.json"
_ADMITTING_SUFFIX = ".admitting"
_TERMINAL_STATUSES = frozenset({"completed", "failed", "cancelled", "canceled"})
_REQUIRED_SESSION_FIELDS = ("capability_id", "capability_digest", "input_object_ids")
_REQUIRED_FRAME_FIELDS = ("job", "run_root", "result_path", "prepared")
DEFAULT_TIMEOUT_SECONDS = 3600.0


class AdmissionError(RuntimeError):
    """The job is not admissible on this pod, or the admission was refused."""


def inbox_dir(data_root: str | Path, *, support_dirname: str = SUPPORT_DIRNAME) -> Path:
    """The host's inbox on a pod whose data root is ``data_root``.

    The pod host is launched with ``--support-root <data root>/runtime`` and drains
    ``<support root>/job-inbox``, so this is the same directory the host watches.
    """
    return Path(data_root) / support_dirname / INBOX_DIRNAME


def read_generation_job(path: str | Path) -> dict[str, Any]:
    """The job document, refused unless it proves the retained transport complete."""
    try:
        body = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise AdmissionError(f"the job file could not be read: {path}: {exc}") from exc
    if not isinstance(body, dict) or body.get("schema") != SCHEMA:
        raise AdmissionError(f"the job file is not {SCHEMA}")
    key = body.get("idempotency_key")
    if not isinstance(key, str) or not key.strip():
        raise AdmissionError("the job names no stored idempotency key")
    session = body.get(SESSION_KEY)
    if not isinstance(session, Mapping):
        raise AdmissionError("the job names no retained generation session")
    missing = [name for name in _REQUIRED_SESSION_FIELDS if session.get(name) in (None, "", [])]
    if missing:
        raise AdmissionError("the retained generation session is missing: " + ", ".join(missing))
    objects = session["input_object_ids"]
    if (not isinstance(objects, list) or not objects
            or any(not isinstance(row, str) or not row for row in objects)):
        raise AdmissionError("the retained generation session names invalid input objects")
    return body


def admission_arguments(body: Mapping[str, Any]) -> dict[str, Any]:
    """The one admission call's arguments, the job's stored key among them.

    ``WorkspaceClient.admit_task`` is the admission call that takes the caller's
    key; the key here is the document's stored ``idempotency_key``, unchanged.
    """
    session = body.get(SESSION_KEY)
    if not isinstance(session, Mapping) or not isinstance(body.get("idempotency_key"), str):
        raise AdmissionError("the job names no retained generation session")
    arguments: dict[str, Any] = {
        "capability_id": str(session["capability_id"]),
        "capability_digest": str(session["capability_digest"]),
        "input_object_ids": [str(row) for row in session["input_object_ids"]],
        "idempotency_key": str(body["idempotency_key"]),
        "spec": {SPEC_KEY: dict(session)},
    }
    project = session.get("project_id")
    if isinstance(project, str) and project:
        arguments["project_id"] = project
    return arguments


def job_frame(*, job: str | Path, run_root: str | Path, result_path: str | Path,
              prepared: str | Path, timeout: float = DEFAULT_TIMEOUT_SECONDS) -> dict[str, Any]:
    """The frame one job publishes: where its document, result and connection are.

    The frame carries paths, not bytes and never a secret: ``prepared`` is the
    reset-published connection file (endpoint, realm, and a path to the owner-only
    credential), and the job document itself stays in the run root where the
    controller shipped it.
    """
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or timeout <= 0:
        raise AdmissionError("the retained transport deadline must be positive")
    document = Path(job)
    root = Path(run_root)
    if document.parent != root:
        raise AdmissionError("the job document is not inside its run root")
    for name, value in (("job", document), ("run_root", root), ("result_path", Path(result_path)),
                        ("prepared", Path(prepared))):
        if not value.is_absolute() or ".." in value.parts:
            raise AdmissionError(f"the frame's {name} is not an absolute pod path")
    return {
        "schema": FRAME_SCHEMA,
        "job": str(document),
        "run_root": str(root),
        "result_path": str(Path(result_path)),
        "prepared": str(Path(prepared)),
        "deadline_seconds": float(timeout),
    }


def frame_text(frame: Mapping[str, Any]) -> str:
    """The exact bytes the shell command publishes, so the host reads one document."""
    return json.dumps(dict(frame), sort_keys=True, indent=2) + "\n"


def read_frame(path: str | Path) -> dict[str, Any]:
    """The published frame, refused unless every transport field is present and absolute."""
    try:
        frame = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise AdmissionError(f"the job frame could not be read: {path}: {exc}") from exc
    if not isinstance(frame, Mapping) or frame.get("schema") != FRAME_SCHEMA:
        raise AdmissionError(f"the job frame is not {FRAME_SCHEMA}")
    missing = [name for name in _REQUIRED_FRAME_FIELDS
               if not isinstance(frame.get(name), str) or not str(frame[name]).strip()]
    if missing:
        raise AdmissionError("the job frame is missing: " + ", ".join(missing))
    for name in _REQUIRED_FRAME_FIELDS:
        if not Path(str(frame[name])).is_absolute():
            raise AdmissionError(f"the job frame's {name} is not an absolute pod path")
    if Path(str(frame["job"])).parent != Path(str(frame["run_root"])):
        raise AdmissionError("the job frame's document is not inside its run root")
    deadline = frame.get("deadline_seconds")
    if isinstance(deadline, bool) or not isinstance(deadline, (int, float)) or deadline <= 0:
        raise AdmissionError("the job frame names no positive transport deadline")
    return dict(frame)


def frame_arguments(frame: Mapping[str, Any]) -> dict[str, Any]:
    """The admitted call, the result file and the deadline one frame asks for."""
    return {
        "admission": admission_arguments(read_generation_job(str(frame["job"]))),
        "result_path": Path(str(frame["result_path"])),
        "deadline_seconds": float(frame["deadline_seconds"]),
    }


def _field(record: Any, name: str) -> Any:
    if isinstance(record, Mapping):
        return record.get(name)
    return getattr(record, name, None)


def _task_id(receipt: Any) -> str | None:
    """The admitted task's id, wherever the generated client put it."""
    for candidate in (receipt, _field(receipt, "data")):
        for name in ("task_id", "id"):
            value = _field(candidate, name)
            if isinstance(value, str) and value:
                return value
    task = _field(receipt, "task")
    value = _field(task, "id")
    return value if isinstance(value, str) and value else None


def _terminal(record: Any) -> bool:
    status = _field(record, "status")
    return isinstance(status, str) and status.lower() in _TERMINAL_STATUSES


def result_document(task_id: str, record: Any) -> dict[str, Any]:
    """The result the controller reads, whether the job settled or failed."""
    status = str(_field(record, "status") or "").lower()
    return {
        "ok": status == "completed",
        "task_id": task_id,
        "status": status,
        "result": _field(record, "result"),
        "outputs": _field(record, "outputs") or [],
        "error": _field(record, "error"),
    }


def failed_result(task_id: str | None, error: str, *, status: str = "failed") -> dict[str, Any]:
    """A result for a job that never settled, reported without inventing an outcome.

    ``status`` is ``failed`` only for a refused admission. An admission or an
    observation the host could not complete is reported ``unknown`` (SP-42): the
    submission may exist, so the outcome is ambiguous and must be reconciled, never
    retried.
    """
    return {"ok": False, "task_id": task_id, "status": status, "result": None, "outputs": [],
            "error": error}


def write_result(path: str | Path, document: Mapping[str, Any]) -> Path:
    """Publish the result atomically, owner-only, so the waiting job never reads a partial file."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    partial = target.with_name(target.name + ".partial")
    fd = os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump(dict(document), handle, sort_keys=True, default=str)
    os.replace(partial, target)
    return target


def observe_task(client: Any, task_id: str, *, timeout: float,
                 clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep,
                 poll_seconds: float = 1.0) -> Any:
    """Read the admitted task until it is terminal; never claims, never resubmits."""
    deadline = clock() + float(timeout)
    record: Any = client.get_task(task_id)
    while not _terminal(record):
        if clock() >= deadline:
            raise AdmissionError(f"the admitted task {task_id} did not settle within the transport deadline")
        sleep(poll_seconds)
        record = client.get_task(task_id)
    return record


class HostJobInbox:
    """Admit the jobs a caller hands this resident host, one frame at a time.

    ``root`` is the host's inbox directory (``<support root>/job-inbox``). The
    job's shell command creates it and publishes one frame per job, so the frame is
    the whole per-job cost of starting a warm job: no interpreter, no audit and no
    catalogue listing runs for it.

    The consumer is called from the host's claim loop and must not block it — the
    host has to stay free to claim and serve the task it just admitted. It
    therefore admits synchronously (one ``admit_task`` call, the job's stored key)
    and watches the task on a daemon thread that writes ``result.json`` where the
    job waits for it.
    """

    def __init__(self, root: str | Path, *, opener: Callable[[str], Any] | None = None,
                 clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep,
                 poll_seconds: float = 1.0) -> None:
        self.root = Path(root)
        self.clock = clock
        self.sleep = sleep
        self.poll_seconds = float(poll_seconds)
        self.opener = opener if opener is not None else _open_prepared

    def serve_once(self) -> bool:
        """Admit at most one published frame; its observation continues on a thread."""
        if not self.root.is_dir():
            return False
        for path in sorted(self.root.glob("*" + FRAME_SUFFIX)):
            admitting = path.with_name(path.name + _ADMITTING_SUFFIX)
            try:
                os.replace(path, admitting)
            except OSError:
                continue  # another reader claimed this frame first
            try:
                self.admit_frame(admitting)
            finally:
                admitting.unlink(missing_ok=True)
            return True
        return False

    def admit_frame(self, path: str | Path) -> dict[str, Any]:
        """Read one frame, admit its job once, and watch the task; returns the admission facts.

        Direct entry for tests and for a caller that already owns one frame file.
        """
        frame = read_frame(path)
        run_root = Path(str(frame["run_root"]))
        result_path = Path(str(frame["result_path"]))
        if not run_root.is_dir():
            # A reset swept this job's folders: there is nothing left to serve.
            return {"admitted": False, "reason": "run_root_gone", "task_id": None}
        if result_path.exists():
            # The result is already published; this job is never admitted twice.
            return {"admitted": False, "reason": "result_published", "task_id": None}
        arguments = frame_arguments(frame)
        try:
            client = self.opener(str(frame["prepared"]))
            receipt = client.admit_task(**arguments["admission"])
        except Exception as exc:  # noqa: BLE001 - a refused admission is reported, never retried
            write_result(result_path, failed_result(None, f"{type(exc).__name__}: {exc}", status="unknown"))
            raise
        task_id = _task_id(receipt)
        if task_id is None:
            write_result(result_path, failed_result(
                None, "the Runtime admission returned no task identity", status="unknown"))
            raise AdmissionError("the Runtime admission returned no task identity")
        self._watch(client, task_id, result_path, arguments["deadline_seconds"])
        return {"admitted": True, "reason": None, "task_id": task_id}

    def _watch(self, client: Any, task_id: str, result_path: Path, timeout: float) -> None:
        def observe() -> None:
            try:
                record = observe_task(client, task_id, timeout=timeout, clock=self.clock,
                                      sleep=self.sleep, poll_seconds=self.poll_seconds)
            except Exception as exc:  # noqa: BLE001 - an unsettled observation is reported, never retried
                write_result(result_path, failed_result(task_id, f"{type(exc).__name__}: {exc}",
                                                        status="unknown"))
                return
            write_result(result_path, result_document(task_id, record))

        threading.Thread(target=observe, name=f"astrid-job-inbox-{task_id}", daemon=True).start()


def _open_prepared(path: str) -> Any:
    from .pod_reset import open_prepared

    return open_prepared(path)

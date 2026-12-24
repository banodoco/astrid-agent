"""The rented job's one pod process: admit the job once, then observe. Never run it.

Plan 54 SP-3 RS1.6. ``machine.generation_admission_command`` runs this where the
cold route ran ``POD_VENV/bin/astrid generate <entry> --placement local --job …``
(``astrid/core/generation/cli.py:_job_command`` → ``local_job.run_job``), which
executed the generation in the job's own process. The generation now belongs to
the pack host's retained generation child
(``generic_host.py:_ManagedGenerationChildAdapter``), so this process only

* opens the prepared connection the reset already published — ``open_prepared``
  (no ``up``, no ``connect``) — and
* makes the job's one admission call, ``WorkspaceClient.admit_task(…,
  idempotency_key=<the job's stored key>)``, naming the retained generation
  session in the admitted spec, then observes the task to its terminal state.

The job's stored key is the admission key, never a host-made one: the reconciler
compares the durable task's admission key by exactly this value
(``astrid/core/execution/reconciler.py``), so a lost acknowledgement reconciles
the one submission instead of generating a second time. ``claim_next`` and
``claim_delegated_child`` are deliberately not used here — they claim work that
is already queued, and neither takes the caller's key.

No custody moves: the controller still reads ``result.json`` and the run's
manifest from the pod filesystem exactly as it does on the cold route.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Callable

SCHEMA = "astrid.machine-job.v1"
#: The job-document key naming the retained generation session this job is served by.
SESSION_KEY = "generation_session"
#: The admitted-spec key the pack host reads to select the retained child.
SPEC_KEY = "generation_session"
_TERMINAL_STATUSES = frozenset({"completed", "failed", "cancelled", "canceled"})
_REQUIRED_SESSION_FIELDS = ("capability_id", "capability_digest", "input_object_ids")
DEFAULT_TIMEOUT_SECONDS = 3600.0


class AdmissionError(RuntimeError):
    """The job is not admissible on this pod, or the admission was refused."""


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


def admit_generation_job(
    job_path: str | Path,
    result_path: str | Path,
    *,
    opener: Callable[[], Any] | None = None,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    poll_seconds: float = 1.0,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Admit the job once, observe it to a terminal state, write the result.

    ``opener`` is the prepared connection (:func:`pod_reset.open_prepared` in
    production). ``admit_task`` is called exactly once, and only the task's own
    readback decides the outcome: this process never runs the generation and
    never resubmits.
    """
    if timeout <= 0:
        raise AdmissionError("the retained transport deadline must be positive")
    body = read_generation_job(job_path)
    client = (opener or _open_prepared)()
    receipt = client.admit_task(**admission_arguments(body))
    task_id = _task_id(receipt)
    if task_id is None:
        raise AdmissionError("the Runtime admission returned no task identity")
    deadline = clock() + timeout
    record: Any = receipt
    while not _terminal(record):
        if clock() >= deadline:
            raise AdmissionError(f"the admitted task {task_id} did not settle within the transport deadline")
        sleep(poll_seconds)
        record = client.get_task(task_id)
    status = str(_field(record, "status") or "").lower()
    result = {
        "ok": status == "completed",
        "task_id": task_id,
        "status": status,
        "result": _field(record, "result"),
        "outputs": _field(record, "outputs") or [],
        "error": _field(record, "error"),
    }
    Path(result_path).write_text(json.dumps(result, sort_keys=True, default=str), encoding="utf-8")
    return result


def _open_prepared() -> Any:
    from .pod_reset import open_prepared

    return open_prepared()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m astrid.packs.runpod.admitted_job")
    parser.add_argument("--job", required=True, type=Path, help="the shipped astrid.machine-job.v1 file")
    parser.add_argument("--out", required=True, type=Path, help="where the settled result is written")
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT_SECONDS)
    args = parser.parse_args(argv)
    try:
        result = admit_generation_job(args.job, args.out, timeout=args.timeout)
    except Exception as exc:  # noqa: BLE001 (the controller releases the pod on a non-zero exit)
        result = {"ok": False, "status": "failed", "error": f"{type(exc).__name__}: {exc}"}
        args.out.write_text(json.dumps(result, sort_keys=True), encoding="utf-8")
        print(json.dumps(result, sort_keys=True))
        return 1
    print(json.dumps(result, sort_keys=True, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())

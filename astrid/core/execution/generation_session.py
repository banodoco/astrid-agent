"""Resident generation-session machinery for the generic execution host.

Plan 54 SP-3/SP-15. The retained interpreter that serves admitted generation
jobs with no per-job start, the one job frame it executes, the pod job inbox a
caller that cannot start an interpreter publishes its frame through, the host
methods that prepare, invoke, admit and park on all of it, and the serving-slot
claim loop that drives them. Extracted from ``generic_host`` so that module
keeps only thin wiring: ``GenericPackHost`` composes
:class:`GenerationSessionMixin`, ``RuntimeProtocolClient`` composes
:class:`RuntimeTaskWaitMixin`.

The host-only helpers this code calls (``_json_safe``, ``_claim_field``,
``_configured_claim_target``, ``_is_withdrawn``, ``_terminate_process_group``,
``BUSY_NAME``) are imported lazily inside the functions that need them, so this
module never imports ``generic_host`` at module scope and the two modules do not
form an import cycle.
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import queue
import secrets as secrets_module
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, Callable, Mapping

from runtime_protocol import platform
from runtime_protocol.dirfd import filesystem as filesystem

from astrid.core.env_vars import ASTRID_GENERATION_SESSION, ASTRID_INTERNAL_INVOCATION
from astrid.core.execution.host_errors import HostError
from astrid.core.execution.managed_tool_session import (
    AdmissionToken,
    CapabilityDescriptor,
    SessionBinding,
    StaleAdmissionError,
)

if TYPE_CHECKING:
    from astrid.core.execution.generic_host import CapabilityRecord, GenericPackHost
    from astrid.core.execution.pipe_io import PipeReader, PipeWriter


def _host():
    """The host module, resolved lazily.

    The extracted machinery resolves its collaborators through ``generic_host``'s
    globals exactly as it did in place, so a module-level substitution (a test
    patches ``generic_host.popen_owned_group``) still takes effect. Resolved
    lazily because ``generic_host`` imports this module while it is still
    executing.
    """
    from astrid.core.execution import generic_host
    return generic_host


def _generation_job_frame(*, record: CapabilityRecord, task_data: Mapping[str, Any],
                          inputs: Mapping[str, Any], output_root: Path, attempt: Path,
                          admission: Mapping[str, Any]) -> dict[str, Any]:
    """The one frame the retained generation child executes for this job.

    This is SP-3's per-job command: the payload ``invoke_capability`` writes for a
    per-invocation worker — the admitted definition, the job's inputs, the
    admission and the result file the job must write — plus the job's own log
    directory and the progress file this job publishes to. Handing it to
    ``_ManagedGenerationChildAdapter.invoke`` is the whole cost of starting a
    warm job; no interpreter is started for it. The child runs it in-process and
    writes ``result_path``, so the host reads one result contract whichever
    route ran — and one progress contract too: the per-invocation worker is
    launched with the same file named in its environment.
    """
    return {
        "remotion_host_fd": None,
        "capability_kind": "executor",
        "capability_id": record.id,
        "request": _host()._json_safe({
            "out": str(output_root),
            "inputs": inputs,
            "project": task_data.get("project_id"),
            "project_was_auto_resolved": True,
            "python_exec": sys.executable,
            "run_id": task_data.get("run_id"),
            "run_root": str(attempt),
            "invocation": "runtime",
        }),
        "definition": _host()._json_safe(record.definition.to_dict()),
        "admission": _host()._json_safe(admission),
        "result_path": str(Path(attempt) / ".astrid-capability-result.json"),
        "log_dir": str(attempt),
        "progress_path": str(Path(attempt) / ".astrid-progress.json"),
    }


class _ManagedGenerationChildAdapter:
    """One MTS-owned interpreter that serves generation jobs with no per-job start.

    The mirror of :class:`_ManagedWanChildAdapter` for the generation path: the
    interpreter is started once by ``start()`` under the host's managed session
    slot, and every later job is one control frame to that retained child —
    ``invoke_capability`` starts a dedicated interpreter for each job, and this
    adapter is the resident alternative SP-3 puts beside it. The child is the
    existing owned-process/JSONL worker; only its launch mode differs
    (``--generation-session``).

    The retained child runs each job in-process and writes the same result file
    the per-invocation worker writes, so the host reads one result contract
    whichever route ran. Custody is the host's: the child's lock is the
    deployment's stable ``owner_dir`` lock and is inherited, so a host crash
    cannot unlock a live orphan.
    """

    MAX_FRAME_BYTES = 1048576

    def __init__(self, *, spec: Mapping[str, Any], binding: SessionBinding,
                 readiness_timeout: float, release_timeout: float,
                 track: Callable[[subprocess.Popen], None],
                 untrack: Callable[[subprocess.Popen], None]) -> None:
        self.spec = dict(spec)
        self.binding = binding
        self.readiness_timeout = readiness_timeout
        self.release_timeout = release_timeout
        self.track = track
        self.untrack = untrack
        self.process: subprocess.Popen | None = None
        self.ready = False
        self.jobs = 0
        self.fenced = threading.Event()
        self._buffer = bytearray()
        self._command_lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._active_identity: dict[str, Any] | None = None
        self._cancel_requested = False
        self._terminal_frame: dict[str, Any] | None = None
        self._owner_lock: Any = None
        self._diagnostic: Any = None
        self._pipe_reader: PipeReader | None = None
        self._pipe_writer: PipeWriter | None = None

    def start(self) -> None:
        owner_dir = Path(self.spec["owner_dir"])
        owner_dir.mkdir(parents=True, exist_ok=True)
        # Inherited by the child: a host crash cannot unlock a live orphan.
        # Never read a PID file, adopt an orphan, or terminate a foreign child.
        fd = filesystem.open(owner_dir / "generation-child.lock",
                             filesystem.O_CREAT | filesystem.O_RDWR | getattr(filesystem, "O_NOFOLLOW", 0), 0o600)
        self._owner_lock = filesystem.fdopen(fd, "a+b")
        try:
            platform.lock_file(fd, blocking=False)
        except BlockingIOError as exc:
            self._owner_lock.close()
            self._owner_lock = None
            raise HostError("generation child ownership is occupied; reconcile the prior host") from exc
        self._diagnostic = (owner_dir / f"generation-{self.binding.process_birth_id}.stderr").open("xb")
        from astrid.core.generation._engine_python_bootstrap import engine_process_env

        environment = {key: filesystem.environ[key] for key in ("PATH", "LANG", "LC_ALL", "SYSTEMROOT") if key in filesystem.environ}
        environment["PYTHONPATH"] = str(Path(__file__).resolve().parents[3])
        # The worker keeps marking itself an internal invocation for every
        # retained job; the flag is fixed at start, as the cold worker's is.
        environment[ASTRID_INTERNAL_INVOCATION] = "1"
        # Plan 55 LS-8/LS-15: this interpreter serves several jobs, so a pack's
        # per-target session may hold facts across them. A per-job worker never
        # sets it, so it keeps today's full path.
        environment[ASTRID_GENERATION_SESSION] = "1"
        environment = engine_process_env(environment, str(owner_dir))
        self.process = _host().popen_owned_group(
            [self.spec["python"], "-X", "utf8", "-m", "astrid.core.execution.generic_host_worker", "--generation-session"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self._diagnostic,
            env=environment, pass_fds=(fd,), cwd=owner_dir,
        )
        self.track(self.process)
        self._pipe_reader = _host().PipeReader(self.process.stdout)
        self._pipe_writer = _host().PipeWriter(self.process.stdin)
        deadline = time.monotonic() + self.readiness_timeout
        self._write({"birth": self.binding.process_birth_id}, deadline)
        frame = self._read(deadline)
        if frame.get("kind") != "ready" or frame.get("pid") != self.process.pid:
            raise HostError(f"generation child readiness failed: {frame.get('error', 'invalid readiness')}")
        self.ready = True

    def _write(self, frame: Mapping[str, Any], deadline: float) -> None:
        data = json.dumps(frame, sort_keys=True).encode() + b"\n"
        if len(data) > self.MAX_FRAME_BYTES:
            raise HostError("generation control frame exceeds bound")
        if self.process is None or self.process.stdin is None:
            raise HostError("generation child is absent")
        with self._write_lock:
            def guard():
                if self.process.poll() is not None:
                    raise HostError("generation child exited before job")
            if self._pipe_writer is None:
                self._pipe_writer = _host().PipeWriter(self.process.stdin)
            try:
                self._pipe_writer.write(data, deadline=deadline, guard=guard)
            except TimeoutError as error:
                raise TimeoutError("generation child write timed out") from error

    def _read(self, deadline: float) -> dict[str, Any]:
        if self.process is None or self.process.stdout is None:
            raise HostError("generation child is absent")
        if self._pipe_reader is None:
            self._pipe_reader = _host().PipeReader(self.process.stdout)
        def guard():
            if self.fenced.is_set():
                raise HostError("generation job cancelled or fenced")
        while b"\n" not in self._buffer:
            guard()
            try:
                data = self._pipe_reader.read(deadline=deadline, guard=guard)
            except TimeoutError as error:
                raise TimeoutError("generation child observation timed out") from error
            if not data:
                raise HostError("generation child exited without terminal evidence")
            self._buffer.extend(data)
            if len(self._buffer) > self.MAX_FRAME_BYTES:
                raise HostError("generation child frame exceeds bound")
        line, _, remainder = self._buffer.partition(b"\n")
        self._buffer = bytearray(remainder)
        frame = json.loads(line)
        if not isinstance(frame, dict) or frame.get("birth") != self.binding.process_birth_id:
            raise HostError("stale generation child session frame")
        return frame

    @staticmethod
    def identity(token: AdmissionToken) -> dict[str, Any]:
        return {"token_id": token.token_id, "invocation_id": token.invocation_id,
                "session_id": token.session_id,
                "generation": token.generation, "binding_identity": list(token.binding_identity)}

    def invoke(self, token: AdmissionToken, payload: Mapping[str, Any], *, timeout: float,
               cancelled: Callable[[], bool]) -> dict[str, Any]:
        """Send one job to the retained child; return its terminal frame.

        No process is started here: the job is one frame to the interpreter
        ``start()`` already owns, which writes the result file named by the
        payload. A cancellation observed between frames is sent to the child as
        ``op=cancel`` and stops the *next* job; a job already executing owns the
        interpreter until it finishes (SP-5 owns the fenced-cancel proof).
        """
        if not self._command_lock.acquire(blocking=False):
            raise HostError("generation child already has an executing job")
        try:
            if cancelled() or self.observe(binding=self.binding).get("ok") is not True:
                raise HostError("generation child is not admissible")
            identity = self.identity(token)
            self._active_identity = identity
            self._cancel_requested = False
            self._terminal_frame = None
            deadline = time.monotonic() + timeout
            self._write({"birth": self.binding.process_birth_id, "op": "run",
                         "identity": identity, "payload": _host()._json_safe(payload)}, deadline)
            while True:
                if cancelled() and not self._cancel_requested:
                    self._write({"birth": self.binding.process_birth_id, "op": "cancel",
                                 "identity": identity}, deadline)
                    self._cancel_requested = True
                read_deadline = min(deadline, time.monotonic() + 0.1)
                try:
                    frame = self._read(read_deadline)
                except TimeoutError:
                    if time.monotonic() >= deadline:
                        raise
                    continue
                if frame.get("identity") != identity or frame.get("kind") not in {"result", "error"}:
                    raise HostError("stale or unexpected generation invocation frame")
                self._terminal_frame = frame
                self.jobs += 1
                return {**identity, "native_job_id": f"{identity['invocation_id']}#{self.jobs}",
                        "birth": self.binding.process_birth_id, "process_id": self.process.pid,
                        "jobs": self.jobs, "returncode": frame.get("returncode"),
                        "terminal": frame.get("kind") == "result",
                        "result_path": frame.get("result_path"),
                        "native_error": frame.get("error")}
        finally:
            self._active_identity = None
            self._command_lock.release()

    def observe(self, *, binding: SessionBinding) -> dict[str, Any]:
        return {"ok": self.ready and not self.fenced.is_set()
                and binding == self.binding and self.process is not None and self.process.poll() is None}

    def fence(self, *, reason: str) -> dict[str, Any]:
        self.fenced.set()
        return {"ok": True, "fenced": True, "reason": reason}

    def cancel(self, *, reason: str) -> dict[str, Any]:
        identity = self._active_identity
        if identity is None:
            terminal = self._terminal_frame
            return {"ok": bool(terminal is not None and terminal.get("kind") == "error"),
                    "cancelled": bool(terminal is not None and terminal.get("kind") == "error"),
                    "reason": reason}
        try:
            self._write({"birth": self.binding.process_birth_id, "op": "cancel",
                         "identity": dict(identity)}, time.monotonic() + self.release_timeout)
            self._cancel_requested = True
            # The host stays fenced until the invocation reader observes the
            # child's terminal frame, exactly as the Wan child does.
            return {"ok": False, "cancelled": False, "cancel_requested": True, "reason": reason}
        except (HostError, OSError, TimeoutError):
            self.fence(reason=reason)
            return {"ok": False, "cancelled": False, "reason": reason}

    def release(self, *, reason: str) -> dict[str, Any]:
        self.fence(reason=reason)
        process = self.process
        if process is not None:
            try:
                if process.poll() is None:
                    try:
                        self._write({"birth": self.binding.process_birth_id, "op": "close"},
                                    time.monotonic() + self.release_timeout)
                        process.wait(timeout=self.release_timeout)
                    except (OSError, ValueError, HostError, TimeoutError, subprocess.TimeoutExpired):
                        _host()._terminate_process_group(process, grace_seconds=self.release_timeout)
                _host()._release_owned_group(process)
            finally:
                if process.poll() is not None:
                    _host().close_pipe_workers(self._pipe_reader, self._pipe_writer, timeout=self.release_timeout)
            # Close() or a clean leader exit alone cannot prove group release.
            if sys.platform == "win32":
                _host().verify_tree_absent(process)
            else:
                snapshot = _host()._process_snapshot()
                if not snapshot:
                    raise HostError("generation child release census unavailable")
                if sys.platform == "darwin":
                    group_live = any(info.pgid == process.pid for info in snapshot.values())
                else:
                    ps = subprocess.run(["/bin/ps", "-axo", "pid=,pgid="], stdin=subprocess.DEVNULL,
                                        capture_output=True, timeout=1, check=False)
                    if ps.returncode != 0:
                        raise HostError("generation child release census failed")
                    members = [row.split() for row in ps.stdout.decode().splitlines()]
                    group_live = any(len(row) == 2 and row[1] == str(process.pid) for row in members)
                if process.poll() is None or group_live or any(info.pgid == process.pid for info in snapshot.values()):
                    return {"ok": False, "released": False, "reason": reason}
            if not self._command_lock.acquire(timeout=self.release_timeout):
                return {"ok": False, "released": False, "reason": reason}
            try:
                self._pipe_reader = self._pipe_writer = None
                self.untrack(process)
                for pipe in (process.stdin, process.stdout):
                    if pipe is not None:
                        pipe.close()
            finally:
                self._command_lock.release()
        if self._diagnostic is not None:
            self._diagnostic.close()
        if self._owner_lock is not None:
            self._owner_lock.close()
            self._owner_lock = None
        self.ready = False
        return {"ok": True, "released": True, "exit_code": process.returncode if process else None}


class RuntimeTaskWaitMixin:
    """``RuntimeProtocolClient`` methods for a Runtime that delivers work itself.

    SP-15: the generated client only provides ``wait_for_work`` after the re-pin,
    so the capability is negotiated and the host falls back to its own claim poll
    when it is absent.
    """

    if TYPE_CHECKING:
        # ``RuntimeProtocolClient`` supplies this Runtime surface; declared here so the
        # mixin's ``wait_for_work`` path type-checks.
        generated: Any
        executor_id: str | None

        def _authenticate_worker(self, executor_id: str) -> str: ...
        def _current_runtime_epoch(self, *, deadline: float | None = None) -> int: ...

    def supports_task_waits(self) -> bool:
        """Whether this Runtime waits for work itself, instead of the host polling.

        The generated client only provides ``wait_for_work`` after the SP-15
        re-pin; the capability is negotiated in the worker handshake so an older
        or rented Runtime keeps the host's existing one-second claim poll.
        """
        if not callable(getattr(self.generated, "wait_for_work", None)):
            return False
        info = self.generated.handshake_info
        if info is None:
            if self.executor_id is None:
                return False
            self._authenticate_worker(str(self.executor_id))
            info = self.generated.handshake_info
        capabilities = (info.get("capabilities", ()) if isinstance(info, Mapping)
                        else getattr(info, "capabilities", ()))
        return "task_waits.v1" in capabilities

    def cancel_waits(self) -> None:
        """End this worker's subscriptions without touching an admitted attempt."""
        cancel = getattr(self.generated, "cancel_waits", None)
        if callable(cancel):
            cancel()

    def wait_for_work(self, *, executor_id: str, capability_ids: list[str],
                      timeout_seconds: float, target: Mapping[str, Any] | None = None):
        """Block on this Runtime until one of ``capability_ids`` may be claimable.

        One committed observation replaces the host's empty-claim poll; the host
        still claims that work separately, so custody never moves.
        """
        return self.generated.wait_for_work(
            executor_id=executor_id, capability_ids=capability_ids,
            runtime_epoch=self._current_runtime_epoch(), target=target,
            timeout_seconds=timeout_seconds)


class GenerationSessionMixin:
    """Host methods for the retained generation child, the pod job inbox and the serving loop.

    Composed by ``GenericPackHost`` ahead of the other mixins: every method uses
    the host's own managed tool session, capability registry and claim-loop
    bookkeeping, and the serving-slot loop that drives them.
    """

    if TYPE_CHECKING:
        # ``GenericPackHost`` supplies this host surface; declared here so the mixin's
        # methods type-check exactly as they did in place.
        client: Any
        capabilities: Any
        managed_tool_session: Any
        _handoff_accounting_owner: GenericPackHost
        _target_bindings: Any
        executor_id: str | None
        runtime_state: dict[str, Any]
        source_epoch: str
        max_concurrency: int
        attempt_root: Path | None
        _shutdown: threading.Event
        _claim_loop_lock: threading.Lock
        _registration_refresh_deadline: float
        _registration_refresh_blocked: bool
        _runtime_registration_fence: str | None
        _remotion_full_preflight: dict[str, tuple[str, dict[str, Any]]]
        _handoff_condition: threading.Condition
        _handoff_claim_gate_closed: bool
        _claim_slots: tuple[GenericPackHost, ...]

        def discover(self) -> tuple[CapabilityRecord, ...]: ...
        def _preflight(self, capability_id: str | None = None, *,
                       full_remotion: bool) -> tuple[CapabilityRecord, ...]: ...
        def prepare_wan_session(
            self, *, owner_dir: str | Path, root: str | Path, python: str | Path,
            source_digest: str, config_digest: str, readiness_timeout: float,
            release_timeout: float, init_options: Mapping[str, Any] | None = None,
        ) -> SessionBinding: ...
        def _wan_session_context(self, task_data: Mapping[str, Any]) -> dict[str, Any]: ...
        def _open_managed_task_session(
            self, *, capability: CapabilityDescriptor, binding: SessionBinding, adapter: Any,
        ) -> None: ...
        def _new_claim_slot(self) -> GenericPackHost: ...
        def _track_process(self, process: subprocess.Popen) -> None: ...
        def _untrack_process(self, process: subprocess.Popen) -> None: ...
        def _observe_machines(self, now: float) -> None: ...
        def _latch_cleanup_uncertainty(self, reason: str) -> None: ...
        def _renew_executor_registration(
            self, *, idle: bool = True, deliberate: bool = False,
            source_inventory: Mapping[str, tuple[str, str]] | None = None,
        ) -> None: ...
        def acknowledge_pack_refresh(self) -> bool: ...
        def _record_pack_refresh_failure(self, reason: str) -> None: ...
        def _pack_refresh_delay(self) -> float: ...

    def _init_session_state(self) -> None:
        """Install the SP-3/SP-15 serving state the claim loop and job inbox read."""
        # SP-3 claim 1: the support root whose job inbox a caller that cannot start
        # an interpreter hands this host one frame through. ``None`` — every host
        # without a pod support root — keeps the host exactly as it is.
        self.job_inbox_support_root: Path | None = None
        self._job_inbox_consumer: Any = None
        # SP-15: with a Runtime that waits for work, each serving slot blocks in
        # ``wait_for_work`` instead of sleeping between empty claims. The
        # coordinator parks on this event until a slot reports its observation.
        self._claim_loop_wake = threading.Event()
        self._waiting_for_work = False
        # Last machine-liveness pass, so a coordinator parked on
        # ``_claim_loop_wake`` still wakes to observe retained leases.
        self._machines_observed_at: float = float("-inf")

    def bind_support_root(self, support_root: Path) -> None:
        """Bind the deployment's support root: its busy file and job inbox.

        A host attached to a pod support root publishes its busy state beside the
        cleanup latch and watches the inbox a rented job publishes its one job
        frame into (Plan 54 SP-3 claim 1).
        """
        self.busy_path = support_root / _host().BUSY_NAME
        self.job_inbox_support_root = support_root

    def prepare_generation_session(
        self, *, owner_dir: str | Path, root: str | Path, python: str | Path,
        source_digest: str, config_digest: str, readiness_timeout: float,
        release_timeout: float, capability_id: str = "vibecomfy.run",
    ) -> SessionBinding:
        """Prepare one retained generation child in the host, before admission.

        The seam ``prepare_wan_session`` provides for the Wan path, for a
        generation job: the child starts once here and every later job is one
        control frame to it, so a warm job starts no Python process. ``owner_dir``
        must be the deployment's stable host-local custody directory across host
        restarts (not an attempt directory). No source discovery, orphan
        adoption or native install here; re-preparing the same admitted tuple
        returns the retained child unchanged. ``capability_id`` is the admitted
        capability the session serves, and is part of its identity: a different
        capability replaces the child rather than sharing the slot.
        """
        if not isinstance(capability_id, str) or not capability_id.strip():
            raise ValueError("generation session capability must be a non-empty string")
        if self._shutdown.is_set():
            raise HostError("generation child requires an active host")
        if readiness_timeout <= 0 or release_timeout <= 0:
            raise ValueError("generation lifecycle deadlines must be positive")
        owner = Path(owner_dir).expanduser().resolve()
        source_root = Path(root).expanduser().resolve()
        # Preserve the venv executable path: resolving its symlink would select
        # the base interpreter and lose the independently installed environment.
        interpreter = Path(python).expanduser().absolute()
        if not source_root.is_dir() or not interpreter.is_file():
            raise HostError("generation child requires explicit source and interpreter paths")
        spec = {"owner_dir": str(owner), "root": str(source_root), "python": str(interpreter),
                "source_digest": source_digest, "config_digest": config_digest, "capability_id": capability_id,
                "runtime_instance_id": str(self.runtime_state.get("runtime_instance_id") or self.executor_id)}
        spec = json.loads(json.dumps(spec, sort_keys=True))
        identity = hashlib.sha256(json.dumps(spec, sort_keys=True).encode()).hexdigest()
        manager = self.managed_tool_session
        current = manager.current_adapter
        if (manager.active and isinstance(current, _ManagedGenerationChildAdapter)
                and current.binding.execution_identity == identity):
            manager.observe(current.binding)
            return current.binding
        birth = secrets_module.token_hex(16)
        binding = SessionBinding(
            session_id=str(owner), runtime_instance_id=spec["runtime_instance_id"],
            process_birth_id=birth, endpoint="pipe:" + birth,
            source_digest=source_digest, config_digest=config_digest,
            execution_identity=identity, launch_generation=birth, engine_birth_id=birth,
        )
        # Construction is inert. MTS releases the previous slot before start()
        # can allocate any native state, and retains failed startup custody.
        adapter = _ManagedGenerationChildAdapter(
            spec=spec, binding=binding, readiness_timeout=readiness_timeout,
            release_timeout=release_timeout, track=self._track_process,
            untrack=self._untrack_process,
        )
        manager.open(capability=CapabilityDescriptor(capability_id, warm_reuse_expected=True),
                     binding=binding, adapter=adapter, start=adapter.start)
        manager.observe(binding)
        return binding

    def invoke_generation_session(
        self, token: AdmissionToken, payload: Mapping[str, Any], *, timeout: float,
        cancelled: Callable[[], bool] | None = None,
    ) -> Any:
        """Run one generation job on the retained child; no Python start per job.

        ``payload`` is the request the per-invocation worker is launched with:
        ``capability_kind``, ``capability_id``, ``request``, ``definition``,
        ``admission`` and ``result_path``, plus the job's ``attempt`` directory.
        The retained child executes it in-process and writes ``result_path``, so
        the host reads the same result contract ``invoke_capability`` returns.
        This does not claim, publish, settle or release Runtime work; failure or
        cancellation fences the current session for reconciliation.
        """
        if timeout <= 0:
            raise ValueError("generation invocation deadline must be positive")
        manager = self.managed_tool_session
        adapter = manager.adapter_for(token, begin=True)
        if not isinstance(adapter, _ManagedGenerationChildAdapter):
            raise HostError("invocation does not own a generation child")
        try:
            evidence = adapter.invoke(token, payload, timeout=timeout,
                                      cancelled=cancelled or (lambda: False))
            manager.adapter_for(token)
        except BaseException:
            # A late failure from an old generation cannot poison its successor.
            try:
                manager.fence_admission(token, reason="generation_invocation_failed_or_cancelled")
            except StaleAdmissionError:
                pass
            raise
        result_path = Path(str(payload.get("result_path") or ""))
        if evidence.get("terminal") is not True:
            raise HostError(
                f"generation job {evidence['invocation_id']!r} did not complete: "
                f"{evidence.get('native_error') or 'child reported no result'}"
            )
        try:
            result = json.loads(result_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise HostError(f"generation child returned no result: {result_path}") from exc
        if not isinstance(result, Mapping):
            raise HostError("generation child result is not an object")
        if not result.get("ok", False):
            raise HostError(str(result.get("error") or "generation job failed"))
        returncode = result.get("returncode")
        child_payload = dict(result.get("payload") or {})
        child_payload.setdefault("process_id", evidence["process_id"])
        child_payload.setdefault("returncode", returncode)
        return SimpleNamespace(
            ok=True,
            returncode=returncode,
            outputs=result.get("outputs") or [],
            payload=child_payload,
            process_id=evidence["process_id"],
            session_birth=evidence["birth"],
            jobs=evidence["jobs"],
        )

    def _admitted_generation_session(self, task_data: Mapping[str, Any]) -> Any:
        """The generation-session tuple this job's own admission names, if any."""
        raw = task_data.get("generation_session")
        if raw is None and isinstance(task_data.get("spec"), Mapping):
            raw = task_data["spec"].get("generation_session")
        return raw

    def _generation_session_context(self, task_data: Mapping[str, Any]) -> dict[str, Any]:
        """Read the explicitly admitted retained-generation-session tuple.

        Mirrors :meth:`_wan_session_context`: the job's admission names the
        interpreter, source and custody directory once, and nothing is
        discovered from the host or adopted from an orphan. A tuple that is
        present but incomplete fails closed rather than falling back silently.
        """
        raw = self._admitted_generation_session(task_data)
        required = ("root", "python", "owner_dir", "source_digest", "config_digest")
        missing = [key for key in required if not isinstance(raw.get(key), str) or not str(raw[key]).strip()] \
            if isinstance(raw, Mapping) else [*required, "readiness_timeout", "release_timeout"]
        for key in ("readiness_timeout", "release_timeout"):
            value = raw.get(key) if isinstance(raw, Mapping) else None
            if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
                missing.append(key)
        if missing:
            raise HostError(
                "generation session admission is missing explicit fields: " + ", ".join(missing)
            )
        root = Path(str(raw["root"])).expanduser().resolve()
        python = Path(str(raw["python"])).expanduser().absolute()
        owner = Path(str(raw["owner_dir"])).expanduser().resolve()
        if root.is_symlink() or not root.is_dir():
            raise HostError("generation session root is not an explicit source directory")
        if not python.is_file():
            raise HostError("generation session python is not an explicit interpreter file")
        return {
            "owner_dir": owner,
            "root": root,
            "python": python,
            "source_digest": str(raw["source_digest"]),
            "config_digest": str(raw["config_digest"]),
            "readiness_timeout": float(raw["readiness_timeout"]),
            "release_timeout": float(raw["release_timeout"]),
        }

    def _open_generation_session(
        self, *, task_data: Mapping[str, Any], record: CapabilityRecord,
    ) -> SessionBinding | None:
        """Select and retain the generation child for an admitted job, or ``None``.

        Only a job whose own admission names a generation session is served by
        the retained interpreter; every other job keeps today's verified
        per-task route, so an absent tuple is not an error. A definition that
        declares its own per-job ``command`` is served here too: the retained
        child executes the admitted definition in-process, so the definition's
        argv — not a second interpreter — is the only process the job adds.
        """
        if self._admitted_generation_session(task_data) is None:
            return None
        return self.prepare_generation_session(
            capability_id=record.id, **self._generation_session_context(task_data)
        )

    def _managed_session_for(
        self, task_data: Mapping[str, Any], record: CapabilityRecord, capability_id: str,
        existing: tuple[SessionBinding, Any, CapabilityDescriptor],
    ) -> tuple[SessionBinding, Any, CapabilityDescriptor, bool]:
        """Select and open the owned session this job is served by.

        A job whose own admission names a retained generation child is served by
        that one interpreter; the Wan path keeps its own retained child; every
        other job opens today's verified per-task session. Returns the session
        triple and whether the generation child owns it.
        """
        generation = self._open_generation_session(task_data=task_data, record=record)
        if generation is not None:
            return (generation, self.managed_tool_session.current_adapter,
                    CapabilityDescriptor(capability_id=capability_id, residency_support="unknown",
                                         resources_claimed=tuple(record.resource_keys), warm_reuse_expected=True),
                    True)
        if capability_id == "wan2gp.generate_video":
            binding = self.prepare_wan_session(**self._wan_session_context(task_data))
            return (binding, self.managed_tool_session.current_adapter,
                    CapabilityDescriptor(capability_id=capability_id, residency_support="unknown",
                                         resources_claimed=tuple(record.resource_keys), warm_reuse_expected=True),
                    False)
        managed_binding, managed_adapter, managed_capability = existing
        self._open_managed_task_session(capability=managed_capability, binding=managed_binding,
                                        adapter=managed_adapter)
        return managed_binding, managed_adapter, managed_capability, False

    def _worker_admission(self, network_admission: Mapping[str, Any], private_runtime_context: bool) -> Mapping[str, Any]:
        """The worker admission the claimed job dispatches with (SP-3/private Runtime aware)."""
        if not private_runtime_context:
            return network_admission
        return {key: value for key, value in network_admission.items()
                if key not in {"task_id", "attempt_id", "fence", "network_nonce", "allowed_routes"}}

    def _bind_local_machine(self, terminal: dict[str, Any], inputs: Mapping[str, Any], machine_policy: Any,
                            capability_id: str, engine_preparation: Any) -> None:
        """Record the local managed machine for a local managed-pack job, if any."""
        if machine_policy is not None or capability_id != "vibecomfy.run":
            return
        terminal["machine"] = _host()._local_machine(inputs)
        if engine_preparation is not None:
            terminal["machine"].update(placement="managed", machine="local",
                id=engine_preparation.root, device=engine_preparation.visibility if engine_preparation.visibility is not None else "auto")

    def _run_generation_session(
        self, *, record: CapabilityRecord, task_id: str, task_data: Mapping[str, Any],
        inputs: Mapping[str, Any], output_root: Path, attempt: Path, managed_token: AdmissionToken,
        admission: Mapping[str, Any], execution_deadline: float, cancelled: Callable[[], bool],
    ) -> Any:
        """Run one admitted job on the retained generation child.

        The payload is the one ``invoke_capability`` writes for a per-job worker
        — the same admitted definition, admission and result file — plus the
        job's own log directory. The retained interpreter executes the admitted
        definition in-process and writes that result file, so the host reads one
        result contract whichever route ran and no interpreter is started for
        this job.
        """
        attempt_path = Path(attempt).expanduser().resolve()
        attempt_path.mkdir(parents=True, exist_ok=True)
        return self.invoke_generation_session(
            managed_token,
            _generation_job_frame(
                record=record, task_data=task_data, inputs=inputs, output_root=output_root,
                attempt=attempt_path, admission=admission,
            ),
            timeout=max(0.1, execution_deadline - time.monotonic()),
            cancelled=cancelled,
        )

    def _uses_task_waits(self) -> bool:
        """Whether this Runtime delivers work and results itself (SP-15)."""
        supported = getattr(self.client, "supports_task_waits", None)
        return bool(callable(supported) and supported())

    def _begin_shutdown(self) -> None:
        """Fence admission before waiting for any retained work or cleanup."""
        with self.managed_tool_session._lock:
            self._shutdown.set()
            with self._handoff_condition:
                self._handoff_claim_gate_closed = True
        # Fence every serving slot before any session release can block or
        # report uncertainty. A failed release must not leave a sibling live.
        for slot in self._claim_slots:
            with slot.managed_tool_session._lock:
                slot._shutdown.set()
                with slot._handoff_condition:
                    slot._handoff_claim_gate_closed = True

        # Release only parked work subscriptions, after every slot is fenced.
        # Neither the registration nor an active claim or attempt is cancelled.
        self._claim_loop_wake.set()
        for slot in (self, *self._claim_slots):
            if slot._waiting_for_work:
                cancel = getattr(slot.client, "cancel_waits", None)
                if callable(cancel):
                    try:
                        cancel()
                    except Exception as exc:
                        _host()._LOGGER.warning("work wait cancellation failed: %s", type(exc).__name__)

    def _wait_for_ready_work(self, timeout_seconds: float, *, capability_ids=None):
        """Block on the Runtime for work instead of sleeping between empty claims.

        Eligibility is observed outside claim/attempt custody and rechecked at
        claim; this never claims, so no attempt fence or lease is touched.
        """
        if not self._uses_task_waits():
            return None
        if self._shutdown.is_set():
            return False
        if capability_ids is None:
            if not self.capabilities:
                self.discover()
            capability_ids = sorted(r.id for r in self._preflight(full_remotion=False)
                                    if r.ready and not _host()._is_withdrawn(r))
        # An empty list means all capabilities to Runtime, never no authority.
        if not capability_ids:
            self._shutdown.wait(max(0.0, timeout_seconds))
            return False
        self._waiting_for_work = True
        wake = self._handoff_accounting_owner._claim_loop_wake
        wake.set()
        try:
            # A shutdown during preflight may have seen no subscription yet.
            if self._shutdown.is_set():
                return False
            result = self.client.wait_for_work(executor_id=self.executor_id, capability_ids=capability_ids,
                target=_host()._configured_claim_target(), timeout_seconds=max(0.0, min(25.0, timeout_seconds)))
            if self._shutdown.is_set() or _host()._claim_field(result, "reason") == "shutdown":
                return False
            hints = _host()._claim_field(result, "capability_ids")
            if hints is None:
                hints = capability_ids
            if not isinstance(hints, list) or any(cap not in capability_ids for cap in hints):
                raise HostError("malformed eligible-work capability hint")
            return _host()._claim_field(result, "available") is True
        except Exception:
            if self._shutdown.is_set():
                return False
            raise
        finally:
            self._waiting_for_work = False
            wake.set()

    def _job_inbox(self) -> Any:
        """This host's job inbox, built once the pod publishes its directory (SP-3).

        The protocol and its consumer live with the rented job's transport
        (``astrid/packs/runpod/admitted_job.py``): the frame is what a job that
        cannot start an interpreter hands over, and the host is the process that
        performs the one admission. Hosts without a support root — and every host
        whose inbox directory does not exist — have none.
        """
        consumer = self._job_inbox_consumer
        if consumer is not None:
            return consumer
        support_root = self.job_inbox_support_root
        if support_root is None:
            return None
        self._job_inbox_consumer = consumer = _host()._runpod_job_inbox(support_root)
        return consumer

    def _serve_job_inbox(self) -> None:
        """Admit at most one job frame a caller published to this host (SP-3 claim 1).

        Called at an idle point of the claim loop: the admission is one
        ``admit_task`` call over the prepared connection the frame names, and the
        observation of that task runs on the consumer's own thread, so this loop
        stays free to claim and serve what it just admitted. A frame that cannot be
        read or admitted is reported and dropped, never retried here.
        """
        consumer = self._job_inbox()
        if consumer is None:
            return
        try:
            admitted = consumer.serve_once()
        except Exception as exc:  # noqa: BLE001 - a bad frame never stops the claim loop
            print(f"generic host job inbox: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
            return
        if admitted:
            print("generic host admitted one published job frame", file=sys.stderr, flush=True)

    def _run_claim_slots(self, *, poll_seconds: float, max_tasks: int | None) -> list[Mapping[str, Any]]:
        """Dispatch at most one attempt per isolated, reusable serving slot.

        The coordinator alone renews registration. A slot is unavailable until
        claim_once has returned, including lease pumping, settlement and owned
        cleanup. In-flight claims reserve result allowance before acquisition.
        """
        if self.attempt_root is not None:
            raise HostError("parallel serving requires attempt_base or ephemeral attempt roots")
        if not self._claim_loop_lock.acquire(blocking=False):
            raise HostError("generic host claim loop is already running")
        event_wait = self._uses_task_waits()
        completed: queue.SimpleQueue = queue.SimpleQueue()
        active: dict[int, threading.Thread] = {}
        results: list[Mapping[str, Any]] = []
        failures: dict[int, int] = {}
        retry_at: dict[int, float] = {}
        refresh_retry_at = 0.0
        refresh_failures = 0
        pack_ack_at = 0.0
        slots: tuple[GenericPackHost, ...] = ()
        poll_delay = max(0.01, float(poll_seconds))

        def serve(index: int) -> None:
            try:
                available = slots[index]._wait_for_ready_work(25.0) if event_wait else None
                result = slots[index].claim_once() if available is not False else None
            except BaseException as exc:  # noqa: BLE001 - a serving slot reports failure, never escapes
                completed.put((index, None, exc))
            else:
                completed.put((index, result, None))
            finally:
                self._claim_loop_wake.set()

        def backoff(count: int) -> float:
            return min(30.0, max(0.05, float(poll_seconds)) * (2 ** min(count - 1, 10)))

        def report_failure(exc: BaseException, count: int) -> None:
            if count == 1 or not (count & (count - 1)):
                print(f"generic host claim failed ({count} consecutive): "
                      f"{type(exc).__name__}: {exc}", file=sys.stderr, flush=True)

        try:
            if self._shutdown.is_set() or (max_tasks is not None and max_tasks <= 0):
                return results
            # Do not create more retained sessions than a finite run can use.
            count = min(self.max_concurrency, max_tasks) if max_tasks is not None else self.max_concurrency
            slots = tuple(self._new_claim_slot() for _ in range(count))
            self._claim_slots = slots
            while not self._shutdown.is_set():
                self._claim_loop_wake.clear()
                # A rented job's shell command publishes its one job frame here.
                self._serve_job_inbox()
                now = time.monotonic()
                self._observe_machines(now)
                while not completed.empty():
                    index, result, exc = completed.get()
                    active.pop(index).join()
                    slot = slots[index]
                    if exc is not None:
                        if not isinstance(exc, Exception):
                            raise exc
                        failures[index] = failures.get(index, 0) + 1
                        report_failure(exc, failures[index])
                        retry_at[index] = now + backoff(failures[index])
                    else:
                        failures[index] = 0
                        if result is not None:
                            results.append(result)
                        retry_at[index] = now if event_wait or result is not None else now + poll_delay
                if max_tasks is not None and len(results) >= max_tasks:
                    break
                idle = not any(not slots[i]._waiting_for_work for i in active)
                if now >= pack_ack_at and idle:
                    try:
                        self.acknowledge_pack_refresh()
                    except Exception as exc:  # noqa: BLE001 - the outbox stays pending and is retried
                        self._record_pack_refresh_failure(f"{type(exc).__name__}: {exc}")
                    pack_ack_at = time.monotonic() + self._pack_refresh_delay()
                if now >= max(self._registration_refresh_deadline, refresh_retry_at):
                    try:
                        self._renew_executor_registration(idle=idle)
                    except Exception as exc:  # noqa: BLE001 - a failed refresh is counted and retried
                        refresh_failures += 1
                        report_failure(exc, refresh_failures)
                        refresh_retry_at = now + backoff(refresh_failures)
                    else:
                        refresh_failures = 0
                        refresh_retry_at = 0.0
                # A failed registration refresh blocks new claims while the
                # existing attempts continue their independent lease pumps.
                if refresh_failures == 0:
                    for index, slot in enumerate(slots):
                        if self._shutdown.is_set():
                            break
                        if index in active or now < retry_at.get(index, 0.0):
                            continue
                        if max_tasks is not None and len(results) + len(active) >= max_tasks:
                            break
                        slot.capabilities = dict(self.capabilities)
                        slot.source_epoch = self.source_epoch
                        slot.runtime_state = dict(self.runtime_state)
                        with self._handoff_condition:
                            slot._remotion_full_preflight = copy.deepcopy(self._remotion_full_preflight)
                        try:
                            slot.client.refresh_local_connection()
                        except Exception as exc:  # noqa: BLE001 - counted per slot and retried
                            failures[index] = failures.get(index, 0) + 1
                            report_failure(exc, failures[index])
                            retry_at[index] = now + backoff(failures[index])
                            continue
                        slot._runtime_registration_fence = self._runtime_registration_fence
                        slot._registration_refresh_blocked = self._registration_refresh_blocked
                        worker = threading.Thread(target=serve, args=(index,),
                                                  name=f"astrid-claim-slot-{index}", daemon=True)
                        active[index] = worker
                        worker.start()
                if event_wait:
                    # Park until the earliest maintenance deadline or a slot's
                    # own Runtime wait returns; no fixed poll and no busy spin.
                    deadlines = [max(self._registration_refresh_deadline, refresh_retry_at)]
                    if idle:
                        deadlines.append(pack_ack_at)
                    deadlines.extend(value for index, value in retry_at.items() if index not in active and value > now)
                    # No observer means no machine-maintenance deadline. Its
                    # initial -inf timestamp otherwise turns every idle park
                    # into wait(0), starving unrelated host work.
                    if callable(getattr(self._target_bindings, "observe", None)):
                        deadlines.append(self._machines_observed_at
                                         + float(os.environ.get("ASTRID_MACHINE_LIVENESS_SECONDS") or 60.0))
                    next_wake = min(deadlines)
                    if self._shutdown.is_set():
                        break
                    self._claim_loop_wake.wait(
                        None if next_wake == float("inf") else max(0.0, next_wake - time.monotonic()))
                else:
                    self._shutdown.wait(min(0.05, poll_delay))
            return results
        finally:
            # Shutdown fences each slot's bridge/session/process census, then
            # await one common deadline. Never discard a still-live owner.
            # Fence all admissions first: an earlier session close may block
            # while a sibling's outstanding claim returns with a new lease.
            for slot in slots:
                slot._shutdown.set()
            cleanup_errors = []
            for slot in slots:
                try:
                    slot.shutdown()
                except Exception as exc:  # noqa: BLE001 - every slot shuts down; errors are collected
                    cleanup_errors.append(str(exc))
            deadline = time.monotonic() + 5.0
            for worker in active.values():
                worker.join(timeout=max(0.0, deadline - time.monotonic()))
            if any(worker.is_alive() for worker in active.values()):
                cleanup_errors.append("serving slot did not terminate within five seconds")
            if not cleanup_errors:
                self._claim_slots = ()
            else:
                self._latch_cleanup_uncertainty("; ".join(cleanup_errors))
            self._claim_loop_lock.release()
            if cleanup_errors:
                raise HostError("claim-loop cleanup incomplete: " + "; ".join(cleanup_errors))

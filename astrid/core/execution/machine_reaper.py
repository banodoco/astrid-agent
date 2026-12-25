"""Plan 133 M8. The Runtime host runs the machine reaper without anyone asking.

One host-owned thread runs ``reap`` for every registered ``generation.machine``
provider that contributes a reaper: once when the host starts serving, then
every ``REAP_INTERVAL_S`` seconds. The provider's own ``list_tagged`` still
decides what may be stopped; this module only feeds it. The feed is the host
journal, which holds each provider call the host started with its job and
deadline. A call whose attempt is unfinished is live; one whose attempt ended
is owned by nobody, and one past its declared lifetime (plus the grace) is
overdue. A journal that cannot be read feeds nothing, so nothing is stopped.
"""
from __future__ import annotations

import logging
import os
import re
import sys
import threading
import time
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, Callable, Mapping


#: How often the host reaps while it serves.
REAP_INTERVAL_S = 600.0
_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class CallRecord:
    """One provider call the host started, as the journal holds it.

    ``job_id`` is the identity of the attempt that started the call. A call is
    live while that attempt is unfinished: no publication, no receipt and no
    cancellation. ``reserved_at`` is when the host won the attempt's submit
    slot, the earliest moment its machine can exist.
    """

    #: The ``generation.machine`` provider that runs the call; other providers never see it.
    kind: str
    job_id: str
    call_id: str
    max_lifetime_s: float
    reserved_at: float
    live: bool

    @property
    def deadline(self) -> float:
        """When the machine's declared lifetime ends, on the clock the reaper reads."""
        return self.reserved_at + self.max_lifetime_s

    def machine(self):
        """The journal's view of the call, in the shape every provider's reaper lists."""
        from astrid.packs.generation.extensions.points.machine_protocol import TaggedMachine

        return TaggedMachine(self.call_id, self.job_id, self.max_lifetime_s, self.reserved_at)


def read_call_records() -> list[CallRecord]:
    """Read every call the host journal holds, without writing to it.

    The journal is read the way ``paid_submission_pending`` reads it: through
    the host's private-directory custody, with the file's identity checked
    before and after. No journal, or one written before calls carried a
    lifetime, holds no records.
    """
    import sqlite3

    from astrid.core.execution.generic_host import GenericPackHost
    from astrid.core.execution.machine_attempts import (
        MachineRunError,
        SQLiteMachineAttemptJournal,
        journal_directory,
    )
    from astrid.core.foundation.paths import REPO_ROOT

    directory = journal_directory()
    path = directory / "attempts.sqlite3"
    if directory.resolve().is_relative_to(REPO_ROOT) or not path.exists():
        return []
    check = SQLiteMachineAttemptJournal._check_file
    with GenericPackHost._open_attempt_directory(directory, private_root=directory):
        identity = check(path)
        for suffix in ("-journal", "-wal", "-shm"):
            try:
                check(Path(str(path) + suffix))
            except FileNotFoundError:
                pass
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            if check(path) != identity:
                raise MachineRunError("machine journal identity changed")
            try:
                rows = db.execute("""
                    SELECT c.kind, c.identity, c.call_id, c.max_lifetime_s, c.reserved_at,
                           a.manifest IS NULL AND a.receipt IS NULL AND a.cancellation IS NULL
                    FROM machine_calls c JOIN attempts a USING (identity)
                    WHERE c.call_id IS NOT NULL
                """).fetchall()
            except sqlite3.OperationalError as exc:
                if "no such table" not in str(exc):
                    raise
                return []  # written before calls carried a lifetime
    return [CallRecord(str(kind), str(job_id), str(call_id), float(lifetime), float(reserved_at), bool(live))
            for kind, job_id, call_id, lifetime, reserved_at, live in rows]


def _registered_reapers(host, records: list[CallRecord]) -> list[tuple[str, Any, Any]]:
    """Bind a reaper for each registered provider that contributes one.

    The host binds these providers itself, with no admitted task to vouch for
    them, so the custody ``resolve_target_provider`` applies before a task may
    bind a provider is applied here too: one unambiguous enabled contribution
    under the host's admitted roots, an active pack whose bytes still match the
    registered inventory and committed group admission, and an entry loaded
    under that digest. Change the two together.
    """
    from astrid.core.execution.generic_host import _resolve_credential_value
    from astrid.core.execution.machine_run import POINT
    from astrid.core.extensions.registry import (
        ExtensionRegistry, ExtensionUnavailable, Shadowed, _import_ref, _LoadFailure)
    from astrid.core.pack.imports import _require_digest_covered_path
    from astrid.core.extensions.scopes import contribution_roots
    from astrid.core.pack.discovery import pack_discovery_scope
    from astrid.core.pack.identity import pack_digest
    from astrid.core.pack.loader import load_pack_manifest, packs_root

    owner = host._handoff_accounting_owner
    with owner._target_bindings_lock:
        if owner._shutdown.is_set() or host._shutdown.is_set():
            return []
        roots = tuple(Path(root).resolve() for root in owner.pack_roots
                       if root not in owner._target_link_roots and not Path(root).is_symlink())
        inventory = owner._registered_source_inventory or owner._discovered_source_inventory or None
    bundled = packs_root().resolve()
    extra = tuple(str(root) for root in roots if root != bundled and root.parent != bundled)
    bound = []
    with pack_discovery_scope():
        registry = ExtensionRegistry(roots=contribution_roots(extra_pack_roots=extra)).load()
        all_kinds = registry.contributions(POINT, include_experimental=True)
        for contribution in registry.contributions(POINT):
            kind = contribution.key
            if contribution.entry is None or contribution.entry.kind != "file":
                continue  # only a digest-pinned file entry can be bound without a task's policy
            try:
                if any(problem.id == "[extensions] disable" or (
                        isinstance(problem, Shadowed) and problem.id.endswith("." + kind))
                        for problem in registry.problems()):
                    raise ValueError("the provider does not resolve to one unambiguous enabled contribution")
                root = contribution.path.parents[2]
                if ((root != root.resolve() or (root not in roots and root.parent not in roots))
                        or contribution.path != root / "extensions" / POINT / f"{kind}.yaml"):
                    raise ValueError("the provider escaped its admitted pack root")
                pack = load_pack_manifest(root / "pack.yaml", expected_pack_id=contribution.pack)
                if pack.status != "active" or pack.root != root:
                    raise ValueError("the provider requires an active pack")
                digest = pack_digest(root)
                if inventory is not None and inventory.get(str(root), (None,))[0] != digest:
                    raise ValueError("the provider differs from the admitted host inventory")
                if ((root / "PIN").exists() or (root.parent / ".group.json").exists()
                        or root.parent == (Path.home() / "Astrid/packs").resolve()):
                    from astrid.core.generation.engine_facts import current_extension_facts

                    facts = current_extension_facts(registry).get(contribution.id)
                    if not facts or facts["group_identity"]["sourceDigest"] != digest:
                        raise ValueError("the provider differs from its committed group admission")
                # The reaper factory belongs to the provider entry, not the point-local
                # adapter that ``registry.entry`` returns: the adapter exposes only the
                # bound driver operations and hides everything else. Load the admitted
                # driver file under its verified digest so the factory binds those bytes.
                _require_digest_covered_path(Path(contribution.entry.target), root)
                machine = _import_ref(
                    contribution.entry, machine_source=(digest, Path(contribution.entry.target).read_bytes()))
            except (ExtensionUnavailable, _LoadFailure, OSError, ValueError) as exc:
                _LOGGER.warning("machine reaper not bound for %s (%s)", kind, type(exc).__name__)
                continue
            reaper = getattr(machine, "reaper", None)
            if not callable(reaper):
                continue  # a provider that declares no reaper has nothing to run

            def bind(*, _machine=machine, _kind=kind, _root=root, _ref=contribution.ref, _digest=digest):
                prefix = _kind.upper().replace("-", "_") + "_"
                other_prefixes = tuple(c.key.upper().replace("-", "_") + "_"
                                       for c in all_kinds if c.key != _kind)

                def credentials(name):
                    # Resolve secrets lazily, and only through this provider's unambiguous namespace.
                    if (not isinstance(name, str) or not re.fullmatch(r"[A-Z][A-Z0-9_]*", name)
                            or not name.startswith(prefix) or name.startswith(other_prefixes)):
                        raise ValueError("credential is outside the selected provider namespace")
                    return _resolve_credential_value(owner.credential_source, name,
                                                     explicit=owner._credential_source_is_explicit)

                identity = (_root, _ref, _digest)

                def lease(key, *, stop, lock):
                    return owner.warm_holds.lease((identity, key), stop=stop, lock=lock)

                environ = {key: os.environ[key] for key in ("ASTRID_WARM_IDLE_SECONDS",) if key in os.environ}
                return _machine.binding(
                    pack_roots=(_root,),
                    holds=SimpleNamespace(lease=lease, release=owner.warm_holds.release),
                    credentials=credentials, environ=environ,
                )

            try:
                # No token, no owner: a provider that refuses here is never asked to list or stop.
                bound_owner = bind()
                # A provider is shown only its own calls: one provider's call ID is never another's machine.
                machines = [record.machine() for record in records if record.kind == kind]
                bound.append((kind, reaper(bound_owner, lambda listed=machines: listed), bound_owner))
            except Exception as exc:  # noqa: BLE001 - a provider that refuses to bind is never asked to list or stop
                _LOGGER.warning("machine reaper not bound for %s (%s)", kind, type(exc).__name__)
    return bound


def _release(owner) -> None:
    release = getattr(owner, "release", None)
    if callable(release):
        release()


class _StopRecorded:
    """A reaper whose failed stop is a receipt rather than the end of the pass."""

    def __init__(self, reaper):
        self._reaper = reaper

    def list_tagged(self):
        return self._reaper.list_tagged()

    def stop(self, machine):
        try:
            return self._reaper.stop(machine)
        except Exception as exc:  # noqa: BLE001 - a failed stop is a receipt, never the end of the pass
            _LOGGER.warning("machine %s was not stopped (%s)", machine.id, type(exc).__name__)
            return False


class MachineReapScheduler:
    """The host's reaper thread: one pass now, then one every ``interval_s``, until stopped."""

    #: How long ``stop`` waits for a pass in flight before leaving it to finish as a daemon.
    JOIN_TIMEOUT_S = 5.0

    def __init__(self, host, *, interval_s: float = REAP_INTERVAL_S, now: Callable[[], float] = time.time):
        self._host = host
        self._interval_s = interval_s
        self._now = now
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        #: Every receipt of every pass, oldest first.
        self.receipts: list = []

    def start(self) -> None:
        if self._thread is not None:
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._serve, name="astrid-machine-reaper", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        """Ask the thread to stop once the pass in flight has ended, and wait briefly for it."""
        self._stop.set()
        thread, self._thread = self._thread, None
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=self.JOIN_TIMEOUT_S)

    def _serve(self) -> None:
        while True:
            try:
                self.reap_once()
            except Exception as exc:  # noqa: BLE001 - a serving host keeps its reaper through any provider fault
                _LOGGER.warning("machine reap pass failed (%s)", type(exc).__name__)
            if self._stop.wait(self._interval_s):
                return

    def reap_once(self) -> list:
        """Run every bound provider's reaper over one snapshot of the host journal."""
        from astrid.packs.generation.extensions.points.machine_protocol import reap

        records = read_call_records()
        live = {record.job_id for record in records if record.live}
        receipts = []
        for kind, reaper, owner in _registered_reapers(self._host, records):
            try:
                receipts.extend(reap(_StopRecorded(reaper), live=live, now=self._now()))
            except Exception as exc:  # noqa: BLE001 - one provider's fault never aborts the other providers' reap
                _LOGGER.warning("machine reap failed for %s (%s)", kind, type(exc).__name__)
            finally:
                _release(owner)
        with self._lock:
            self.receipts.extend(receipts)
        for receipt in receipts:
            _LOGGER.log(logging.INFO if receipt.stopped else logging.WARNING,
                        "machine reap: %s %s (%s)%s", receipt.reason, receipt.machine.id,
                        receipt.machine.job_id, "" if receipt.stopped else " not confirmed stopped")
        return receipts


class MachineReapMixin:
    """A serving host reaps machines without anyone asking (Plan 133 M8).

    The host's serve loop is the only thing that runs while the Runtime serves,
    so the reaper is started here and stopped when that loop ends: a host that
    never served has none. The loop itself lives here too, beside the reaper it
    brackets, so ``GenericPackHost`` declares neither as its own method.
    """

    if TYPE_CHECKING:
        # The serving host this mixin composes with (``GenericPackHost``) owns the claim
        # loop and its bookkeeping; declared here so the mixin's own loop type-checks.
        max_concurrency: int
        _shutdown: threading.Event
        _registration_refresh_deadline: float

        def _recover_terminal_requests(self) -> None: ...
        def _run_claim_slots(
            self, *, poll_seconds: float, max_tasks: int | None) -> list[Mapping[str, Any]]: ...
        def acknowledge_pack_refresh(self) -> bool: ...
        def _record_pack_refresh_failure(self, reason: str) -> None: ...
        def _pack_refresh_delay(self) -> float: ...
        # Plan 54 SP-3/SP-15: the sequential loop admits a published job frame
        # and parks on the Runtime's own wait exactly as the slot loop does.
        def _serve_job_inbox(self) -> None: ...
        def _uses_task_waits(self) -> bool: ...
        def _wait_for_ready_work(self, timeout_seconds: float, *, capability_ids=None): ...
        def _renew_executor_registration(
            self, *, idle: bool = True, deliberate: bool = False,
            source_inventory: Mapping[str, tuple[str, str]] | None = None) -> None: ...
        def claim_once(self) -> Mapping[str, Any] | None: ...

    #: The host's machine reaper thread while this host serves.
    _machine_reaper = None

    def run(self, *, once: bool = False, poll_seconds: float = 1.0,
            max_tasks: int | None = None) -> list[Mapping[str, Any]]:
        """Run the bounded worker claim loop; ``once`` is the test-friendly form.

        A serving host also reaps machines, from before its first claim until the loop ends.
        """
        if once:
            return self._run_claim_loop(once=once, poll_seconds=poll_seconds, max_tasks=max_tasks)
        self._start_machine_reaper()
        try:
            return self._run_claim_loop(once=once, poll_seconds=poll_seconds, max_tasks=max_tasks)
        finally:
            self._stop_machine_reaper()

    def _start_machine_reaper(self) -> None:
        """Start the reaper thread: every registered provider's reaper now and every ten minutes."""
        if self._machine_reaper is None:
            self._machine_reaper = MachineReapScheduler(self)
        self._machine_reaper.start()

    def _stop_machine_reaper(self) -> None:
        """Stop the reaper thread this host started; a host that never served has none."""
        reaper, self._machine_reaper = self._machine_reaper, None
        if reaper is not None:
            reaper.stop()

    def _run_claim_loop(self, *, once: bool, poll_seconds: float, max_tasks: int | None) -> list[Mapping[str, Any]]:
        self._recover_terminal_requests()
        if not once and self.max_concurrency > 1:
            return self._run_claim_slots(poll_seconds=poll_seconds, max_tasks=max_tasks)
        results: list[Mapping[str, Any]] = []
        consecutive_claim_failures = 0
        pack_ack_at = 0.0
        while not self._shutdown.is_set() and (max_tasks is None or len(results) < max_tasks):
            # A rented job's shell command publishes its one job frame here.
            self._serve_job_inbox()
            # Idle point: no claim is in flight. Attempt the pack-refresh ack here, before
            # the claim, so a claim that keeps failing (blocked or fenced registration)
            # cannot skip the deliberate re-registration that clears the fence. `once`
            # leaves the outbox untouched.
            now = time.monotonic()
            if not once and now >= pack_ack_at:
                try:
                    self.acknowledge_pack_refresh()
                except Exception as exc:  # noqa: BLE001 - the outbox stays pending and is retried
                    self._record_pack_refresh_failure(f"{type(exc).__name__}: {exc}")
                pack_ack_at = time.monotonic() + self._pack_refresh_delay()
            try:
                if time.monotonic() >= self._registration_refresh_deadline:
                    self._renew_executor_registration()
                if not once and self._uses_task_waits():
                    # Park on the Runtime's own wait between claims instead of
                    # waking every poll_seconds to ask for absent work.
                    maintenance = min(self._registration_refresh_deadline, pack_ack_at)
                    if not self._wait_for_ready_work(min(25.0, max(0.0, maintenance - time.monotonic()))):
                        continue
                result = self.claim_once()
            except Exception as exc:
                # ``--once`` is a diagnostic/test surface and must preserve the
                # exact claim failure for its caller.  The registered daemon,
                # however, is a durable worker: a transient coordinator fault
                # must not tear down readiness and force every launcher-backed
                # read to restart the host.  Back off exponentially, cap the
                # delay, and log only the first and power-of-two failures so a
                # sustained outage cannot fill the disk with traceback spam.
                if once:
                    raise
                consecutive_claim_failures += 1
                if consecutive_claim_failures == 1 or not (
                    consecutive_claim_failures & (consecutive_claim_failures - 1)
                ):
                    print(
                        "generic host claim failed "
                        f"({consecutive_claim_failures} consecutive): "
                        f"{type(exc).__name__}: {exc}",
                        file=sys.stderr,
                        flush=True,
                    )
                base_delay = max(0.05, float(poll_seconds))
                delay = min(30.0, base_delay * (2 ** min(consecutive_claim_failures - 1, 10)))
                self._shutdown.wait(delay)
                continue
            consecutive_claim_failures = 0
            if result is not None:
                results.append(result)
                if once:
                    break
                continue
            if once:
                break
            if self._shutdown.is_set():
                break
            self._shutdown.wait(max(0.0, float(poll_seconds)))
        return results

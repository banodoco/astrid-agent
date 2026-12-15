"""RS1.5 restart/resume contract: verified progress, remaining-only work, publication.

Contract sections 4-7 (astrid-dev ``65b5deba``). The approved snapshot ``P0``
and its digest ``D0`` never change. Each invocation:

1. resolves exactly one trusted operation through the receiver, or admits one
   new request through the issuer (lookup never falls back to "fresh");
2. rechecks source, selected target, interpreter, destinations and the
   expected entry selection before every write (the race boundary);
3. on resume, independently reverifies every completed postcondition, runs
   the unchanged public producer for a fresh ``Pt``/``Dt`` and proves the whole
   ``P0``->``Pt`` difference with closed effect rules (no ignored subtree);
4. honours a restart barrier: nothing else runs until the same target shows a
   new process with the required classes;
5. executes only pending or safely retryable actions, in the frozen schedule;
6. stages the bundle with every receipt member and selects it once, only if
   the selection is still the one bound at admission.

Writers and the restart observer are injected adapters. The WS-3 apply
command binds the existing model fetcher, node installer and selected-target
lock; this module never installs, restarts, or claims readiness by itself.
"""
from __future__ import annotations

import contextlib
import copy
import hashlib
import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, ContextManager, Mapping, Protocol, Sequence

from astrid.core.contracts.errors import redact_credential_data

from .requirements_admission import (
    IssuerIdentity,
    binding_sha256,
    boundary_status,
    build_header,
    capture_entry,
    entry_selection,
    recheck_source,
    verify_admitted_header,
    verify_public_plan,
)
from .requirements_custody import LoadedOperation, OperationHome, _FileLock, request_sha256
from .requirements_record import RecordRefused, canonical, schedule

OUTCOME_SCHEMA = "astrid.requirements-apply-outcome.draft1"
RECEIPT_MEMBER = "requirements-receipt.json"
LOCK_MEMBER = "requirements-lock.json"
ADMISSION_MEMBER = "requirements-admission.json"
_BYTE_GAPS = frozenset({"target_capacity_unknown", "required_disk_unknown", "insufficient_capacity",
                        "disk_budget_incomplete"})


class ApplyRefused(RecordRefused):
    """The one apply refusal: a fixed code and the truthful outcome so far.

    ``outcome`` is this runner's transport record, including prior effects.
    ``requirements_apply.ApplyRefused`` is this same class (WS-3d): its
    ``journal`` and boundary-B ``platform`` label ride on the same instance.
    A refusal raised before admission may carry ``blockers``, and the apply
    handler adds ``plan``; a failed enrollment names its ``paths``.
    """

    def __init__(self, code: str, outcome: dict | None = None, *, journal: Any = None):
        super().__init__(code)
        self.outcome = outcome
        self.journal = journal
        self.platform: dict | None = None
        self.blockers: list[str] | None = None
        self.plan: dict | None = None
        self.paths: dict[str, str] | None = None


class WriterFailed(Exception):
    """An adapter's failed action. Native output is never transported."""


class _StageChecked(Exception):
    """Ends a validation-only import so the importer discards the stage."""


@dataclass(frozen=True)
class WriterOutcome:
    restart_required: bool = False
    required_classes: tuple[str, ...] = ()


class ActionWriter(Protocol):
    writer_ref: str

    def execute(self, action: dict, requirement: dict, *,
                before_write: Callable[[], None]) -> WriterOutcome: ...


@dataclass
class ApplyBindings:
    """The existing seams an apply command supplies. All reads are read-only."""

    producer: Callable[..., dict]
    plan_digest: Callable[[Mapping], str]
    observe_target: Callable[[], dict]
    writers: Mapping[str, ActionWriter]
    import_entry: Callable[..., dict]
    target_lock: Callable[[], ContextManager] = contextlib.nullcontext
    restart_observer: Callable[[], dict] | None = None
    producer_options: dict = field(default_factory=dict)


# -- independent postcondition verification ------------------------------------
def _observe_model(destination: str, expected_sha256: str | None = None,
                   size_bytes: int | None = None) -> dict:
    """The producer's own byte observation: refuses final symlinks, reads bytes."""
    from vibecomfy.requirements._observe import observe_model

    return observe_model(destination, expected_sha256=expected_sha256, size_bytes=size_bytes)


def verify_model(requirement: dict, action: dict) -> dict | None:
    """Read the actual bytes at the approved destination; never trust a flag."""
    observed = _observe_model(action["destination"], expected_sha256=requirement["source"]["sha256"],
                             size_bytes=requirement["size_bytes"])
    if observed["state"] != "present":
        return None
    return {"kind": "model_bytes", "destination": action["destination"],
            "sha256": observed["sha256"], "size_bytes": observed["size_bytes"]}


def verify_node(requirement: dict, action: dict) -> dict | None:
    """Exact approved repository/commit, clean working bytes, no sentinel."""
    from vibecomfy.requirements._observe import observe_node

    observed = observe_node(action["destination"], repo=requirement["node"]["repo"],
                            commit=requirement["node"]["commit"])
    if observed["state"] != "present":
        return None
    return {"kind": "node_checkout", "destination": action["destination"], "observation": observed}


def _verify(row: dict, requirement: dict) -> dict | None:
    action = row["descriptor"]
    return (verify_model if row["kind"] == "download_model" else verify_node)(requirement, action)


# -- effect reconciliation ------------------------------------------------------
def expected_current(original: dict, verified: Mapping[str, dict]) -> dict:
    """Apply only the closed effect rules for independently verified actions.

    ``verified`` maps requirement ids to fresh evidence. A model row becomes
    present with exactly the observed bytes; a node row takes the fresh
    checkout observation. Derived actions, gaps and byte totals are recomputed
    with the producer's own byte rule. Package readiness gaps are untouched.
    """
    from vibecomfy.requirements._plan import _bytes, _json

    expected = copy.deepcopy(original)
    expected.pop("digest", None)
    rows = {row["id"]: row for row in expected["requirements"]}
    for requirement, evidence in verified.items():
        row = rows[requirement]
        if row["kind"] == "model":
            row["observed"] = {"state": "present", "size_bytes": evidence["size_bytes"],
                               "sha256": evidence["sha256"]}
            row["action"]["kind"] = "none"
        else:
            row["observed"] = copy.deepcopy(evidence["observation"])
            if not row["packages"]:
                row["action"]["kind"] = "none"
    gaps = [gap for gap in expected["gaps"] if gap["code"] not in _BYTE_GAPS]
    expected["bytes"] = _bytes(expected["requirements"], expected["target"], gaps)
    expected["gaps"] = sorted(gaps, key=_json)
    expected["actions"] = [row["action"] for row in expected["requirements"] if row["action"]["kind"] != "none"]
    return expected


def structural_difference(before: Any, after: Any, path: str = "") -> list[dict]:
    """Identity-matched leaf differences; arrays of rows match by id, not position."""
    if type(before) is dict and type(after) is dict:
        result = []
        for key in sorted(set(before) | set(after)):
            child = f"{path}/{key}"
            if key not in before or key not in after:
                result.append({"path": child, "before": before.get(key), "after": after.get(key)})
            else:
                result.extend(structural_difference(before[key], after[key], child))
        return result
    if type(before) is list and type(after) is list:
        for identity in ("id", "requirement"):
            if (before + after and all(type(row) is dict and identity in row for row in before + after)
                    and len({row[identity] for row in before}) == len(before)
                    and len({row[identity] for row in after}) == len(after)):
                old = {row[identity]: row for row in before}
                new = {row[identity]: row for row in after}
                if [row[identity] for row in before if row[identity] in new] != [
                        row[identity] for row in after if row[identity] in old]:
                    return [{"path": path, "before": before, "after": after}]
                return structural_difference(old, new, path)
        if canonical(before) != canonical(after):
            return [{"path": path, "before": before, "after": after}]
        return []
    if type(before) is not type(after) or before != after:
        return [{"path": path, "before": before, "after": after}]
    return []


def reconcile(original: dict, current: dict, verified: Mapping[str, dict], *,
              plan_digest: Callable[[Mapping], str]) -> dict:
    """Prove every P0->Pt difference is an exact verified effect of this operation."""
    for plan in (original, current):
        if plan_digest(plan) != plan["digest"]:
            raise RecordRefused("original_plan_integrity_mismatch")
    try:
        expected = expected_current(original, verified)
    except (KeyError, TypeError, ValueError, ImportError):
        raise RecordRefused("effect_reconciliation_unproved") from None
    fresh = {key: value for key, value in current.items() if key != "digest"}
    unaccounted = structural_difference(expected, fresh)
    explained = structural_difference({k: v for k, v in original.items() if k != "digest"}, expected)
    if unaccounted:
        raise RecordRefused("effect_reconciliation_unproved")
    return {"approved_digest": original["digest"], "current_digest": current["digest"],
            "verified_done": sorted(verified),
            "explained_differences": [{**row, "rule": "verified_effect"} for row in explained],
            "unaccounted_differences": []}


# -- outcomes -------------------------------------------------------------------
def _order(header: dict) -> list[dict]:
    rows = {row["action_ref"]: row for row in header["action_mapping"]}
    return [rows[ref] for ref in schedule(header["action_mapping"])]


def _history_effects(header: dict, events: list[dict]) -> list[str]:
    """Every effect the journal recorded, across invocations, in order."""
    names = {row["action_ref"]: row["requirement_id"] for row in header["action_mapping"]}
    result: list[str] = []
    for event in events:
        for effect in event["known_effects"]:
            item = f"{effect}:{names[event['action_ref']]}" if event["action_ref"] else effect
            if item not in result:
                result.append(item)
    return result


def _outcome(status: str, loaded: LoadedOperation, *, reason: str | None = None,
             current_digest: str | None = None, next_step: str | None = None) -> dict:
    """The transport record: exact P0/D0, truthful progress and actual effects."""
    header, progress = loaded.header, loaded.progress
    order = _order(header)
    entry = header["expected_entry_binding"]
    try:
        selected = entry_selection(entry["entries_root"], entry["entry_id"])
    except RecordRefused:
        selected = {"state": "unverified"}

    def ids(*states: str) -> list[str]:
        return [row["requirement_id"] for row in order if progress.states[row["action_ref"]] in states]

    barrier = progress.barrier
    blocked = ids("pending", "failed") if barrier is not None else []
    result = {
        "schema": OUTCOME_SCHEMA, "status": status, "reason": reason,
        "operation_id": header["operation_id"],
        "approved_digest": header["original_digest"], "approved_plan": header["original_plan"],
        "current_digest": current_digest,
        "done": ids("done"), "failed": ids("failed"),
        "pending": [] if barrier is not None else ids("pending"),
        "blocked": blocked, "indeterminate": ids("running", "indeterminate"),
        "attempts": {row["requirement_id"]: progress.attempts[row["action_ref"]] for row in order},
        "counts": {state: len(ids(state)) for state in ("done", "failed", "pending")},
        "known_effects": _history_effects(header, loaded.events),
        "restart": None if barrier is None else {"required": True, "barrier": barrier["barrier"]},
        "selected_entry": selected, "publication": progress.publication,
        "phase": progress.phase, "boundary": boundary_status(), "next_step": next_step,
    }
    if redact_credential_data(result) != result:
        raise RecordRefused("nonpublic_record")
    return result


# -- the runner -----------------------------------------------------------------
class OperationRunner:
    """Drive one admitted operation; every write is behind the race boundary."""

    def __init__(self, home: OperationHome, bindings: ApplyBindings):
        self.home, self.bindings = home, bindings
        self.writer_calls: list[str] = []

    # entry points ---------------------------------------------------------------
    def start(self, plan: dict, *, requested_digest: str, consent: Sequence[str], source,
              entry_id: str, request_id: str, issuer: IssuerIdentity,
              entries_root=None) -> dict:
        """Initial apply: admit the exact fresh plan, then run it."""
        entry = capture_entry(entry_id, entries_root=entries_root)
        header = build_header(plan, plan_digest=self.bindings.plan_digest,
                              requested_digest=requested_digest, consent=consent, source=source,
                              entry_binding=entry, context=self.home.context, issuer=issuer,
                              home_id=self.home.home_id, home_epoch=self.home.home_epoch,
                              request_id=request_id, operation_id=os.urandom(16).hex())
        disposition, operation = self.home.lookup("initial", lookup_binding=header["lookup_binding"],
                                                  request_id=request_id, request_hash=request_sha256(header))
        if disposition == "replay":
            loaded = self.home.load(operation)
            return _outcome("replayed", loaded,
                            next_step="Inspect or resume the existing operation; nothing ran again.")
        with self.bindings.target_lock(), self.home.serialized():
            # Slow checks happened before the locks: re-read everything now.
            self._check_live(header, publication=None, remaining=_order(header))
            # Section 4.1 step 6: the actual unpublished bundle must match the
            # approval before admission and before any target action.
            self._validate_stage(header)
            envelope = self.home.issue(header)
            loaded = self.home.load(envelope["header"]["operation_id"])
            return self._run(loaded)

    def resume(self, *, requested_digest: str, recover: bool = False) -> dict:
        """Resume the unique trusted operation for D0; never start a fresh one."""
        loaded = self._resolve(requested_digest)
        with self.bindings.target_lock(), self.home.serialized():
            loaded = self.home.load(loaded.operation_id)
            if loaded.progress.phase == "terminal":
                return _outcome("complete", loaded,
                                next_step="Historical operation; current readiness is a separate check.")
            return self._run(loaded, resume=True, recover=recover)

    def inspect(self, *, requested_digest: str) -> dict:
        loaded = self._resolve(requested_digest)
        return _outcome("inspected", loaded)

    def _resolve(self, requested_digest: str) -> LoadedOperation:
        candidates = self.home.operations_for_digest(requested_digest)
        if not candidates:
            raise RecordRefused("missing_resume_never_fresh")
        if len(candidates) != 1:
            raise RecordRefused("ambiguous_operation")
        loaded = self.home.load(candidates[0])
        verify_admitted_header(loaded.header, plan_digest=self.bindings.plan_digest)
        disposition, operation = self.home.lookup("resume", lookup_binding=loaded.header["lookup_binding"])
        if disposition != "resume" or operation != loaded.operation_id:
            raise RecordRefused("index_header_mismatch")
        return loaded

    # live bindings ----------------------------------------------------------------
    def _check_live(self, header: dict, *, publication: dict | None, remaining: list[dict]) -> None:
        """The race boundary: repeated before every write and before selection."""
        recheck_source(header["source_capture"])
        bound = header["selected_target_binding"]
        try:
            live = dict(self.bindings.observe_target())
        except Exception:  # noqa: BLE001 - an unavailable target is never a match
            raise RecordRefused("target_binding_mismatch") from None
        target = bound["target"]
        if {k: v for k, v in live.items() if k != "capacity_bytes"} != {
                k: v for k, v in target.items() if k != "capacity_bytes"}:
            raise RecordRefused("target_binding_mismatch")
        rows = {row["id"]: row for row in header["original_plan"]["requirements"]}
        needed = sum(rows[row["requirement_id"]]["size_bytes"] or 0 for row in remaining
                     if row["kind"] == "download_model")
        capacity = live.get("capacity_bytes")
        if type(capacity) is not int or capacity < needed:
            raise RecordRefused("capacity_unverified")
        interpreter = bound["target_observed"]["python"]
        observed = _observe_model(interpreter["executable"], interpreter["sha256"], interpreter["size_bytes"])
        if observed["state"] != "present" or os.path.realpath(target["python"]) != interpreter["executable"]:
            raise RecordRefused("interpreter_binding_mismatch")
        for row in remaining:
            destination = Path(row["descriptor"]["destination"])
            root = Path(target["custom_nodes_root"] if row["kind"] == "restore_node"
                        or destination.is_relative_to(target["custom_nodes_root"])
                        else target["models_root"])
            parent = destination.parent
            while not parent.exists() and parent != root and root in parent.parents:
                parent = parent.parent
            if (not destination.is_relative_to(root) or os.path.realpath(parent) != os.path.normpath(parent)
                    or os.path.islink(destination)):
                raise RecordRefused("destination_binding_mismatch")
        entry = header["expected_entry_binding"]
        selected = entry_selection(entry["entries_root"], entry["entry_id"])
        if publication is None and selected != entry["selected"]:
            raise RecordRefused("entry_binding_mismatch")

    # execution ------------------------------------------------------------------
    def _refuse(self, code: str, loaded: LoadedOperation, **extra) -> ApplyRefused:
        current = self.home.load(loaded.operation_id)
        return ApplyRefused(code, _outcome("refused", current, reason=code, **extra))

    def _run(self, loaded: LoadedOperation, *, resume: bool = False, recover: bool = False) -> dict:
        header, operation = loaded.header, loaded.operation_id
        rows = {row["id"]: row for row in header["original_plan"]["requirements"]}
        order = _order(header)
        progress = loaded.progress
        current_digest = None
        try:
            if progress.phase == "publication_prepared":
                return self._recognize_publication(loaded, recover=recover)
            witness = None
            if progress.barrier is not None:
                # Read-only first; the barrier clears only after everything
                # else below has been revalidated on the same target.
                witness = self._restart_witness(loaded)
                if witness is None:
                    return _outcome("restart_required", loaded, reason="restart_not_verified",
                                    next_step="Restart the same selected engine instance, then resume.")
            for row in order:
                ref = row["action_ref"]
                state = progress.states[ref]
                if state in ("running", "indeterminate"):
                    if not (recover and row["kind"] == "download_model"):
                        raise RecordRefused("indeterminate_manual")
                    self._recover_model(loaded, row, rows[row["requirement_id"]])
                elif state == "failed" and progress.dispositions.get(ref) != "safe_retry":
                    raise RecordRefused("manual_recovery")
            progress = self.home.load(operation).progress
            verified = {}
            for row in order:
                if progress.states[row["action_ref"]] == "done":
                    evidence = _verify(row, rows[row["requirement_id"]])
                    if evidence is None or [evidence] != progress.evidence[row["action_ref"]]:
                        raise RecordRefused("completed_effect_unverified")
                    verified[row["requirement_id"]] = evidence
            if resume:
                current_digest = self._reconcile(header, verified)["current_digest"]
                if any(progress.states[row["action_ref"]] != "done" for row in order):
                    self._validate_stage(header)
            if witness is not None:
                self._check_live(header, publication=None,
                                 remaining=[r for r in order if progress.states[r["action_ref"]] != "done"])
                self._clear_barrier(loaded, witness)
        except ApplyRefused:
            raise
        except RecordRefused as exc:
            raise self._refuse(exc.code, loaded) from None
        for row in order:
            progress = self.home.load(operation).progress
            ref = row["action_ref"]
            if progress.states[ref] == "done":
                continue
            remaining = [r for r in order if progress.states[r["action_ref"]] != "done"]
            requirement = rows[row["requirement_id"]]
            try:
                self._check_live(header, publication=None, remaining=remaining)
            except RecordRefused as exc:
                raise self._refuse(exc.code, loaded, current_digest=current_digest) from None
            writer = self.bindings.writers.get(row["kind"])
            if writer is None:
                raise self._refuse("unsupported_action", loaded)
            attempt = progress.attempts[ref] + 1
            self.home.append(operation, "action_started", action=ref, attempt=attempt,
                             writer=writer.writer_ref, disposition="verify_if_interrupted")

            def guard(remaining=remaining):
                self._check_live(header, publication=None, remaining=remaining)

            self.writer_calls.append(row["requirement_id"])
            try:
                outcome = writer.execute(row["descriptor"], requirement, before_write=guard)
            except RecordRefused as exc:
                self._record_failure(operation, row, requirement, attempt, exc.code)
                raise self._refuse(exc.code, loaded, current_digest=current_digest) from None
            except Exception:  # noqa: BLE001 - fixed public failure, no native output
                status = self._record_failure(operation, row, requirement, attempt, None)
                return _outcome(status, self.home.load(operation), reason="action_failed",
                                current_digest=current_digest,
                                next_step=("Resume with the same digest to retry only the remaining actions."
                                           if status == "partial" else
                                           "This action's effects are unknown; recover manually. Astrid "
                                           "will not clear an incomplete state, replace a file or reinstall."))
            evidence = _verify(row, requirement)
            if evidence is None:
                self.home.append(operation, "action_indeterminate", action=ref, attempt=attempt,
                                 writer=writer.writer_ref, error="postcondition_unverified",
                                 disposition="manual_recovery")
                raise self._refuse("postcondition_unverified", loaded)
            effect = "verified_final_model" if row["kind"] == "download_model" else "verified_node_checkout"
            self.home.append(operation, "action_verified", action=ref, attempt=attempt,
                             writer=writer.writer_ref, evidence=[evidence], effects=[effect],
                             disposition="reverify_then_skip")
            if outcome.restart_required:
                barrier = self._barrier(header, outcome)
                self.home.append(operation, "restart_required", action=ref, attempt=attempt,
                                 writer=writer.writer_ref, evidence=[barrier],
                                 effects=["restart_barrier"], disposition="await_restart")
                return _outcome("restart_required", self.home.load(operation), reason="restart_required",
                                current_digest=current_digest,
                                next_step="Restart the same selected engine instance, then resume with the same digest.")
        return self._publish(self.home.load(operation), current_digest=current_digest)

    def _record_failure(self, operation: str, row: dict, requirement: dict, attempt: int,
                        code: str | None) -> str:
        """Truthful failure: a model with no final file may resume; a node never auto-retries."""
        ref = row["action_ref"]
        writer = self.bindings.writers[row["kind"]].writer_ref
        if row["kind"] == "download_model":
            state = _observe_model(row["descriptor"]["destination"])["state"]
            if state == "missing":
                self.home.append(operation, "action_failed", action=ref, attempt=attempt, writer=writer,
                                 effects=["private_partial_only_no_final_destination"],
                                 error=code or "download_interrupted", disposition="safe_retry")
                return "partial"
        self.home.append(operation, "action_indeterminate", action=ref, attempt=attempt, writer=writer,
                         effects=["installer_effects_unknown"], error=code or "action_failed",
                         disposition="manual_recovery")
        return "manual_recovery"

    def _recover_model(self, loaded: LoadedOperation, row: dict, requirement: dict) -> None:
        """Explicit recovery of an interrupted model action from its actual bytes."""
        attempt = loaded.progress.attempts[row["action_ref"]]
        evidence = verify_model(requirement, row["descriptor"])
        if evidence is not None:
            self.home.append(loaded.operation_id, "recovery_observed", action=row["action_ref"],
                             attempt=attempt, evidence=[evidence],
                             effects=["independently_verified_completion"], disposition="reverify_then_skip")
        elif _observe_model(row["descriptor"]["destination"])["state"] == "missing":
            self.home.append(loaded.operation_id, "recovery_observed", action=row["action_ref"],
                             attempt=attempt, effects=["independently_established_safe_retry"],
                             disposition="safe_retry")
        else:
            raise RecordRefused("indeterminate_manual")

    def _reconcile(self, header: dict, verified: dict) -> dict:
        original = header["original_plan"]
        inputs = original["inputs"]
        try:
            current = self.bindings.producer(
                header["source_capture"]["locator"], target=header["selected_target_binding"]["target"],
                add=inputs["add"], add_models=inputs["add_models"],
                added_node_refs=inputs["added_node_refs"], approvals=inputs["approvals"],
                **self.bindings.producer_options)
        except Exception:  # noqa: BLE001 - producer refusal is not progress
            raise RecordRefused("effect_reconciliation_unproved") from None
        current = verify_public_plan(current, self.bindings.plan_digest)
        return reconcile(original, current, verified, plan_digest=self.bindings.plan_digest)

    # restart --------------------------------------------------------------------
    def _barrier(self, header: dict, outcome: WriterOutcome) -> dict:
        """Always record the barrier. An unknown prior process can never be
        shown to have been replaced, so that barrier stays blocked (manual)."""
        observed = self._observe_restart()
        return {"kind": "restart", "target_binding_sha256": binding_sha256(header["selected_target_binding"]),
                "prior_process": None if observed is None else observed["process"],
                "required_classes": sorted(outcome.required_classes)}

    def _observe_restart(self) -> dict | None:
        if self.bindings.restart_observer is None:
            return None
        try:
            observed = self.bindings.restart_observer()
        except Exception:  # noqa: BLE001 - unknown readiness stays blocked
            return None
        if (type(observed) is not dict or not isinstance(observed.get("process"), str)
                or not isinstance(observed.get("target_binding_sha256"), str)
                or type(observed.get("classes")) is not list):
            return None
        return observed

    def _restart_witness(self, loaded: LoadedOperation) -> dict | None:
        """Only a new process on the same target with the required classes counts."""
        expected = loaded.progress.barrier["barrier"]
        observed = self._observe_restart()
        if (observed is None or expected["prior_process"] is None
                or observed["target_binding_sha256"] != expected["target_binding_sha256"]
                or observed["target_binding_sha256"] != binding_sha256(loaded.header["selected_target_binding"])
                or observed["process"] == expected["prior_process"]
                or not set(expected["required_classes"]) <= set(observed["classes"])):
            return None
        return observed

    def _clear_barrier(self, loaded: LoadedOperation, observed: dict) -> None:
        barrier = loaded.progress.barrier
        expected = barrier["barrier"]
        self.home.append(loaded.operation_id, "restart_observed", action=barrier["action_ref"],
                         attempt=barrier["attempt"],
                         evidence=[{"kind": "restart_witness", "process": observed["process"],
                                    "target_binding_sha256": observed["target_binding_sha256"],
                                    "classes": sorted(expected["required_classes"])}],
                         effects=["restart_observed"], disposition="not_applicable")

    # publication ----------------------------------------------------------------
    @staticmethod
    def _staged_approvals(header: dict, staged: dict) -> list:
        """The actual staged bundle's nodes must be exactly the approved ones."""
        from . import entries
        from .node_approvals import require_approved_nodes

        plan = header["original_plan"]
        basis = header["authority_basis"]
        records = [*basis["p56_records"], *basis["reviewed_records"]]
        expected = sorted((row["node"]["repo"], row["node"]["commit"])
                          for row in plan["requirements"] if row["kind"] == "node")
        nodes = entries.engine_table()["comfyui"].workflow_requirements(
            [entries._load_entry_workflow(staged)])["extra"]["nodes"]
        try:
            approved = require_approved_nodes(nodes, records, placement_class=plan["target"]["placement_class"])
        except ValueError:
            raise RecordRefused("staged_bundle_unapproved") from None
        if sorted((row["identity"]["repo"], row["identity"]["commit"]) for row in approved) != expected:
            raise RecordRefused("staged_bundle_changed")
        return approved

    def _import(self, header: dict, hook: Callable[[dict, Path], None]) -> None:
        from vibecomfy.custom_node_refs import resolve_added_node_refs

        entry = header["expected_entry_binding"]
        nodes = sorted((row["node"]["repo"], row["node"]["commit"])
                       for row in header["original_plan"]["requirements"] if row["kind"] == "node")
        # Exact approved full commits: never re-resolve a moving reference.
        refs = resolve_added_node_refs([f"{repo}@{commit}" for repo, commit in nodes])
        self.bindings.import_entry(header["source_capture"]["locator"], entry["entry_id"],
                                   directory=Path(entry["entries_root"]),
                                   replace=entry["selected"]["state"] == "present",
                                   added_node_refs=refs, before_publish=hook)

    def _validate_stage(self, header: dict) -> None:
        """Build and check the actual unpublished bundle, then discard it."""
        def hook(staged: dict, revision: Path) -> None:
            self._staged_approvals(header, staged)
            raise _StageChecked

        try:
            self._import(header, hook)
        except _StageChecked:
            return
        except RecordRefused:
            raise
        except Exception:  # noqa: BLE001 - staging failure stops before any effect
            raise RecordRefused("staging_failed") from None
        raise RecordRefused("staging_failed")  # pragma: no cover - the hook always ends the import

    def _members(self, loaded: LoadedOperation) -> tuple[dict, dict, list]:
        header = loaded.header
        plan = header["original_plan"]
        rows = {row["id"]: row for row in plan["requirements"]}
        models, nodes = [], []
        for row in _order(header):
            evidence = loaded.progress.evidence[row["action_ref"]][0]
            requirement = rows[row["requirement_id"]]
            if row["kind"] == "download_model":
                models.append({"requirement": requirement["id"], "destination": evidence["destination"],
                               "url": requirement["source"]["url"], "sha256": evidence["sha256"],
                               "size_bytes": evidence["size_bytes"]})
            else:
                nodes.append({"requirement": requirement["id"], "destination": evidence["destination"],
                              "repo": requirement["node"]["repo"], "commit": requirement["node"]["commit"],
                              "recipe_sha256": requirement["recipe_sha256"]})
        lock = {"schema": "astrid.requirements-lock.draft1", "operation_id": header["operation_id"],
                "original_digest": header["original_digest"], "models": models, "nodes": nodes}
        admission = {"schema": "astrid.requirements-admission-ref.draft1",
                     "operation_id": header["operation_id"], "home_id": header["home_id"],
                     "home_epoch": header["home_epoch"], "header_sha256": loaded.header_sha256,
                     "original_digest": header["original_digest"],
                     "custody_receipt_ref": loaded.envelope["custody_receipt_ref"]}
        records = [*header["authority_basis"]["p56_records"], *header["authority_basis"]["reviewed_records"]]
        return lock, admission, records

    def _publish(self, loaded: LoadedOperation, *, current_digest: str | None) -> dict:
        """Stage every receipt member beside the actual bundle; select once."""
        from .node_approvals import write_entry_approvals

        header, operation = loaded.header, loaded.operation_id
        entry = header["expected_entry_binding"]
        root, entry_id = Path(entry["entries_root"]), entry["entry_id"]
        lock, admission, _records = self._members(loaded)
        plan = header["original_plan"]
        requirements = {row["id"]: row for row in plan["requirements"]}
        for row in _order(header):
            # A receipt claims every postcondition; a later action (for example
            # an untracked file inside a pack) can invalidate an earlier one.
            evidence = _verify(row, requirements[row["requirement_id"]])
            if evidence is None or [evidence] != loaded.progress.evidence[row["action_ref"]]:
                raise self._refuse("completed_effect_unverified", loaded, current_digest=current_digest)
        prepared: dict[str, Any] = {}

        def hook(staged: dict, revision: Path) -> None:
            if entry_selection(root, entry_id) != entry["selected"]:
                raise RecordRefused("preserve_concurrent_selection")
            approved = self._staged_approvals(header, staged)
            write_entry_approvals(revision, approved)
            members = {"code-approvals.json": None, LOCK_MEMBER: lock, ADMISSION_MEMBER: admission}
            for name, value in members.items():
                if value is not None:
                    _write_member(revision / name, value)
            hashes = {name: hashlib.sha256((revision / name).read_bytes()).hexdigest() for name in members}
            progress = self.home.load(operation).progress
            receipt = {"schema": "astrid.requirements-action-receipt.draft1",
                       "operation_id": operation, "original_digest": header["original_digest"],
                       "header_sha256": loaded.header_sha256, "bundle_sha256": tree_sha256(revision / "bundle"),
                       "members": hashes,
                       "journal_checkpoint": {"sequence": progress.committed_sequence,
                                              "event_sha256": progress.committed_event_sha256},
                       "actions": [{"requirement": row["requirement_id"], "action_ref": row["action_ref"],
                                    "state": progress.states[row["action_ref"]],
                                    "attempt": progress.attempts[row["action_ref"]],
                                    "evidence": progress.evidence[row["action_ref"]]}
                                   for row in _order(header)],
                       "restart_evidence": progress.restart_evidence}
            _write_member(revision / RECEIPT_MEMBER, receipt)
            self._check_live(header, publication=None, remaining=[])
            reference = {"kind": "publication", "entries_root": str(root), "entry_id": entry_id,
                         "receipt_sha256": hashlib.sha256((revision / RECEIPT_MEMBER).read_bytes()).hexdigest(),
                         "bundle_sha256": receipt["bundle_sha256"]}
            self.home.append(operation, "publication_prepared", evidence=[reference])
            prepared["reference"] = reference

        selection_lock = _FileLock(self.home.home_root /
                                   f"selection-{binding_sha256([str(root), entry_id])[:32]}.lock")
        try:
            with selection_lock:
                self._import(header, hook)
        except RecordRefused as exc:
            raise self._refuse(exc.code, loaded, current_digest=current_digest) from None
        except Exception:  # noqa: BLE001 - an unconfirmed swap is reported, never rolled back
            raise self._refuse("publication_unconfirmed", loaded, current_digest=current_digest) from None
        reference = prepared.get("reference")
        if reference is None or not verify_selected_publication(reference, operation):
            raise self._refuse("publication_unverifiable", loaded, current_digest=current_digest)
        self.home.append(operation, "publication_observed", evidence=[reference])
        return _outcome("complete", self.home.load(operation), current_digest=current_digest,
                        next_step="Check current readiness separately; publication is not readiness.")

    def _recognize_publication(self, loaded: LoadedOperation, *, recover: bool) -> dict:
        """After a crash between selection and acknowledgement, never publish twice."""
        reference = loaded.progress.publication["ref"]
        header = loaded.header
        entry = header["expected_entry_binding"]
        if verify_selected_publication(reference, loaded.operation_id):
            if recover:
                self.home.append(loaded.operation_id, "recovery_observed", evidence=[reference],
                                 effects=["historic_publication"])
                loaded = self.home.load(loaded.operation_id)
            return _outcome("complete" if recover else "published_unacknowledged", loaded,
                            next_step=None if recover else "Publication recognized read-only; "
                                      "acknowledge it with explicit recovery.")
        if entry_selection(entry["entries_root"], entry["entry_id"]) != entry["selected"]:
            # A selected revision claiming this operation but with a missing or
            # different member is unverifiable; anything else is another writer's.
            directory = selected_revision(Path(entry["entries_root"]), entry["entry_id"])
            try:
                claimed = json.loads((directory / RECEIPT_MEMBER).read_bytes())["operation_id"]
            except (OSError, ValueError, KeyError, TypeError):
                claimed = None
            raise self._refuse("publication_unverifiable" if claimed == loaded.operation_id
                               else "preserve_concurrent_selection", loaded)
        # The prepared stage was never selected: revalidate and publish again.
        rows = {row["id"]: row for row in header["original_plan"]["requirements"]}
        try:
            verified = {}
            for row in _order(header):
                evidence = _verify(row, rows[row["requirement_id"]])
                if evidence is None:
                    raise RecordRefused("completed_effect_unverified")
                verified[row["requirement_id"]] = evidence
            current = self._reconcile(header, verified)["current_digest"]
        except RecordRefused as exc:
            raise self._refuse(exc.code, loaded) from None
        return self._publish(loaded, current_digest=current)


def _write_member(path: Path, value: Any) -> None:
    payload = json.dumps(value, sort_keys=True, indent=2).encode("utf-8") + b"\n"
    with open(path, "xb") as stream:
        stream.write(payload)
        stream.flush()
        os.fsync(stream.fileno())


def tree_sha256(directory: Path) -> str:
    """Identity of a staged bundle: sorted relative paths and file bytes."""
    digest = hashlib.sha256(b"astrid.requirements-bundle.draft1\0")
    for path in sorted(p for p in Path(directory).rglob("*")):
        relative = path.relative_to(directory).as_posix().encode("utf-8")
        if path.is_symlink():
            raise RecordRefused("staged_bundle_changed")
        if path.is_file():
            digest.update(relative + b"\0" + hashlib.sha256(path.read_bytes()).digest())
        elif path.is_dir():
            digest.update(relative + b"/\0")
    return digest.hexdigest()


def selected_revision(entries_root: Path, entry_id: str) -> Path | None:
    """The directory holding the selected revision's sidecars, or None."""
    from vibecomfy.entries import entries_dir, load_entry

    from .node_approvals import entry_approval_directory

    directory = Path(entries_root) / entry_id
    try:
        if Path(entries_dir()).expanduser().absolute() != Path(entries_root):
            return None  # The revision authority reads only the configured root.
        saved = load_entry(directory)
        return entry_approval_directory({"id": entry_id, "bundle": saved["bundle"], "source": "user-entry"})
    except (OSError, ValueError, KeyError, TypeError):
        return None


def verify_selected_publication(reference: dict, operation: str) -> bool:
    """Every frozen member of the selected revision matches the prepared receipt."""
    directory = selected_revision(Path(reference["entries_root"]), reference["entry_id"])
    if directory is None:
        return False
    try:
        payload = (directory / RECEIPT_MEMBER).read_bytes()
        if hashlib.sha256(payload).hexdigest() != reference["receipt_sha256"]:
            return False
        receipt = json.loads(payload)
        if receipt["operation_id"] != operation or receipt["bundle_sha256"] != reference["bundle_sha256"]:
            return False
        for name, digest in receipt["members"].items():
            if hashlib.sha256((directory / name).read_bytes()).hexdigest() != digest:
                return False
        return tree_sha256(directory / "bundle") == receipt["bundle_sha256"]
    except (OSError, ValueError, KeyError, TypeError, RecordRefused):
        return False

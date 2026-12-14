"""WS-3 draft: exact-plan apply coordination, with no live I/O implementation.

WS-9 supplies the unchanged RS1.4 public plan and producer ``plan_digest``.
RS1.5 owns ``ApplyIO.reconcile``: it must explain the *whole* fresh public
plan using verified journal effects, without changing the approved v1 digest.
There is deliberately no default comparator, grant policy, installer, entry
writer or CLI hook here. This module is not a new source of consent authority.

The eventual adapter must use P56 admission with persist=False, the selected
target's existing lock/verification, and existing staged fetch/node writers.
It must call before_write immediately before each underlying mutation. A
progress checkpoint is private machine evidence, never entry approval. F5
publication must stage the actual bundle plus approval/lock/action receipts
and compare-and-swap the selected entry once. Calling today's align(apply=True)
is insufficient: it can persist entry approvals before acquiring its lock.

Only fake adapters are qualified by this draft. RS1.4/RS1.5, P32/P35, real
producer/CLI and staged-entry joins remain explicit landing prerequisites.
Rechecked against RS1.5 13a107b9: these dataclasses are a logical draft, not
its durable A0/journal wire format. Trusted operation lookup, admission origins,
policy version, lock serialization and complete effect evidence stay with the
required adapters. Action references bind the full original intent in P0;
tuple order supplies event sequence and repeated starts preserve attempts.

Boundary B (owner, 13 Dec 2026): the protected issuer/receiver is proven on
Linux hosted CI first. Apply is never switched off by platform. On macOS,
Windows and any other platform every outcome is labelled beta and carries a
notice that the approval protection is not yet proven there, with the
report link; nothing here claims the protected-boundary proof for them.
``requirements_apply_io`` composes the existing writers and P56 admission
behind ``ApplyIO`` and names the RS1.5 seams still to reconcile.
"""

from __future__ import annotations

import json
import re
import sys
from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager
from dataclasses import dataclass, replace
from typing import Any, Protocol

from astrid.core.contracts.errors import redact_credential_data

_SHA = re.compile(r"[0-9a-f]{64}")
_CODE = re.compile(r"code=[0-9a-f]{12}")
_PLAN_SCHEMA = "vibecomfy.requirements-plan.v1"
_PUBLIC_SCHEMA = "vibecomfy.public-workflow-counts.v1"
_EVENTS = {"started", "done", "failed", "restart_needed", "restart_observed"}
BETA_REPORT_URL = "https://github.com/banodoco/astrid-dev/issues/4680"
_PLATFORMS = (("linux", "linux", "Linux"), ("darwin", "macos", "macOS"),
              ("win32", "windows", "Windows"), ("cygwin", "windows", "Windows"))


class ApplyRefused(ValueError):
    """A fixed public reason and, if effects occurred, their in-memory journal."""

    def __init__(self, code: str, *, journal: Journal | None = None):
        super().__init__(code)
        self.code = code
        self.journal = journal
        self.platform: ApplyPlatform | None = None


@dataclass(frozen=True)
class ApplyPlatform:
    """Boundary B label for one apply outcome; it never disables apply.

    ``approval_protection`` is ``linux_hosted_ci`` only on Linux, the platform
    whose hosted CI carries the protected issuer/receiver proof. Everywhere
    else it is ``not_proven_on_this_platform`` and the outcome is beta.
    """

    platform: str
    beta: bool
    approval_protection: str
    notice: str | None
    report_url: str | None

    def as_dict(self) -> dict:
        return {"platform": self.platform, "beta": self.beta,
                "approval_protection": self.approval_protection,
                "notice": self.notice, "report_url": self.report_url}


def apply_platform(system: str | None = None) -> ApplyPlatform:
    """Label the platform apply runs on. There is no platform switch-off."""
    system = sys.platform if system is None else str(system)
    key, name = next(((key, name) for prefix, key, name in _PLATFORMS if system.startswith(prefix)),
                     ("other", "this platform"))
    if key == "linux":
        return ApplyPlatform("linux", False, "linux_hosted_ci", None, None)
    notice = (f"Apply on {name} is a beta. Astrid's approval protection is not yet proven "
              f"on {name}. Apply still runs. Please report problems at {BETA_REPORT_URL}")
    return ApplyPlatform(key, True, "not_proven_on_this_platform", notice, BETA_REPORT_URL)


class ActionFailed(Exception):
    """An adapter's failed action; arbitrary native output is never transported."""


def _json(value: Any) -> str:
    # Refuse non-JSON values and lossy key coercion before taking any identity.
    def check(item: Any) -> None:
        if type(item) is dict:
            if any(type(key) is not str for key in item):
                raise ApplyRefused("invalid_record")
            for child in item.values():
                check(child)
        elif type(item) is list:
            for child in item:
                check(child)
        elif item is not None and type(item) not in (str, bool, int, float):
            raise ApplyRefused("invalid_record")

    check(value)
    try:
        result = json.dumps(value, sort_keys=True, separators=(",", ":"),
                            ensure_ascii=True, allow_nan=False)
    except (TypeError, ValueError):
        raise ApplyRefused("invalid_record") from None
    if redact_credential_data(value) != value:
        raise ApplyRefused("nonpublic_record")
    return result


def _load(value: str) -> Any:
    try:
        result = json.loads(value)
    except (TypeError, ValueError):
        raise ApplyRefused("invalid_record") from None
    if _json(result) != value:
        raise ApplyRefused("invalid_record")
    return result


@dataclass(frozen=True)
class ApprovedSnapshot:
    """Immutable JSON, not a capability. Capturing it grants no permission."""

    plan_json: str
    binding_json: str

    @classmethod
    def capture(cls, plan: dict, *, source: str, selected_entry: dict,
                grant: dict | None, plan_digest: Callable[[Mapping], str]) -> ApprovedSnapshot:
        result = cls(_json(plan), _json({"source": source, "selected_entry": selected_entry,
                                      "grant": grant}))
        result.validate(plan_digest)
        return result

    @property
    def plan(self) -> dict:
        return _load(self.plan_json)

    @property
    def binding(self) -> dict:
        return _load(self.binding_json)

    @property
    def digest(self) -> str:
        return self.plan["digest"]

    def validate(self, plan_digest: Callable[[Mapping], str]) -> None:
        _validate_plan(self.plan, plan_digest)
        binding = self.binding
        if (type(binding) is not dict or set(binding) != {"source", "selected_entry", "grant"}
                or not isinstance(binding["source"], str) or not binding["source"]
                or type(binding["selected_entry"]) is not dict
                or not binding["selected_entry"]
                or binding["grant"] is not None and type(binding["grant"]) is not dict):
            raise ApplyRefused("invalid_binding")


@dataclass(frozen=True)
class Action:
    id: str
    requirement_json: str
    index: int
    approved_digest: str

    @property
    def requirement(self) -> dict:
        return _load(self.requirement_json)

    @property
    def reference_json(self) -> str:
        return _json({"approved_digest": self.approved_digest, "index": self.index,
                      "requirement": self.id, "kind": self.requirement["action"]["kind"]})


@dataclass(frozen=True)
class Event:
    action_id: str
    status: str
    receipt_json: str | None = None
    restart_json: str | None = None
    action_ref_json: str | None = None


@dataclass(frozen=True)
class Publication:
    """Exact staged revision and receipts selected by a single atomic publish."""

    selection_json: str
    bundle_sha256: str
    receipts_json: str


@dataclass(frozen=True)
class Journal:
    snapshot: ApprovedSnapshot
    events: tuple[Event, ...] = ()
    publication: Publication | None = None


@dataclass(frozen=True)
class Observation:
    plan_json: str
    binding_json: str
    blockers: tuple[str, ...] = ()


@dataclass(frozen=True)
class Authority:
    """Result of current P56/grant admission, supplied by a trusted adapter.

    records_json is the exact current P56 record list. Neither a plan's
    record_matches label nor a source-authored record may produce this result.
    A reusable grant requires current status, not an idempotency response.
    """

    records_json: str
    grant_json: str
    allowed: bool


@dataclass(frozen=True)
class ActionResult:
    receipt_json: str
    restart_json: str | None = None


@dataclass(frozen=True)
class StagedEntry:
    """Unpublished revision; the adapter owns its custody and actual bytes."""

    selection_json: str
    bundle_sha256: str
    lock_json: str


@dataclass(frozen=True)
class ApplyResult:
    status: str
    journal: Journal
    completed: tuple[str, ...]
    remaining: tuple[str, ...]
    reason: str | None = None
    platform: ApplyPlatform | None = None


Guard = Callable[[], Authority]


class ApplyIO(Protocol):
    """Required integration seams. All reads and checks must be read-only.

    The lock borrows the exact selected target's existing lock and must not
    create a target or claim a machine. load_journal accepts only trusted
    target/entry-owned custody, never workflow/source-authored progress.

    reconcile must accept only changes explained by independently verified
    effects, including failed-attempt cleanup. Unknown/partial effects refuse.
    It must compare every fresh plan field; excluding observations from the
    v1 digest, rehashing a redacted plan, or treating done as proof is invalid.

    observe reports protected changes, conflicting pins, path/capacity/compute
    failures and unsupported modes in blockers. authorize implements existing
    P56 exact-code/saved/reviewed admission and current-grant checks; it never
    persists sidecars or upgrades per-entry consent to reusable trust.
    It must independently admit the complete snapshot's source, selected entry
    and grant binding. Re-capturing today's binding against an old public digest
    is not approval; RS1.5 owns that approval/custody adapter, not capture().

    execute stages/verifies before making bytes loadable, never runs install.py
    and preserves human files/packages. Each mutator calls before_write before
    its underlying writes. checkpoint is append-only, crash-safe private state.
    publish installs the complete receipt set beside the actual staged bundle
    and atomically selects it iff the prior entry is still selected; failure
    leaves prior selection/receipts intact. Published receipts let load_journal
    recover publication even if a separate machine checkpoint was interrupted.
    verify_readiness is a current target/dependency/live-schema check, separate
    from having authority or a complete action receipt.
    """

    def observe(self, snapshot: ApprovedSnapshot) -> Observation: ...
    def authorize(self, snapshot: ApprovedSnapshot, observation: Observation,
                  consent: tuple[str, ...]) -> Authority: ...
    def lock(self, snapshot: ApprovedSnapshot) -> AbstractContextManager: ...
    def load_journal(self, snapshot: ApprovedSnapshot) -> Journal | None: ...
    def reconcile(self, snapshot: ApprovedSnapshot, current: Observation,
                  journal: Journal) -> bool: ...
    def verify(self, snapshot: ApprovedSnapshot, action: Action, receipt: dict) -> bool: ...
    def retryable(self, snapshot: ApprovedSnapshot, action: Action, failed: Event) -> bool: ...
    def restart_ready(self, snapshot: ApprovedSnapshot, boundary: dict) -> bool: ...
    def checkpoint(self, journal: Journal, *, before_write: Guard) -> None: ...
    def execute(self, snapshot: ApprovedSnapshot, action: Action, *,
                before_write: Guard) -> ActionResult: ...
    def stage(self, snapshot: ApprovedSnapshot, *, before_write: Guard) -> StagedEntry: ...
    def finalize_stage(self, snapshot: ApprovedSnapshot, stage: StagedEntry, journal: Journal,
                       *, before_write: Guard) -> StagedEntry: ...
    def verify_stage(self, snapshot: ApprovedSnapshot, stage: StagedEntry) -> bool: ...
    def verify_readiness(self, snapshot: ApprovedSnapshot) -> bool: ...
    def publish(self, stage: StagedEntry, journal: Journal, *,
                expected_selection: dict, before_write: Guard) -> None: ...
    def verify_publication(self, snapshot: ApprovedSnapshot, publication: Publication) -> bool: ...


def _validate_plan(plan: dict, digest: Callable[[Mapping], str]) -> None:
    try:
        if (type(plan) is not dict or plan["schema"] != _PLAN_SCHEMA
                or not _SHA.fullmatch(plan["digest"]) or digest(plan) != plan["digest"]
                or plan["workflow"]["kind"] != "file"
                or plan["workflow"]["semantic"]["schema"] != _PUBLIC_SCHEMA
                or type(plan["target"]) is not dict
                or type(plan["inputs"]) is not dict
                or type(plan["requirements"]) is not list
                or type(plan["actions"]) is not list
                or type(plan["gaps"]) is not list):
            raise ApplyRefused("invalid_plan")
        _json(plan)
    except (KeyError, TypeError, ValueError) as exc:
        if isinstance(exc, ApplyRefused):
            raise
        raise ApplyRefused("invalid_plan") from None


def _actions(plan: dict) -> tuple[Action, ...]:
    result = []
    declarations = []
    ids, destinations, pins = set(), set(), {}
    try:
        for item in plan["requirements"]:
            identity, kind, action = item["id"], item["kind"], item["action"]
            if not isinstance(identity, str) or not identity or identity in ids:
                raise ApplyRefused("conflicting_requirements")
            ids.add(identity)
            if kind not in {"node", "model"} or action["requirement"] != identity:
                raise ApplyRefused("unsupported_action")
            destination = item["destination"]
            if not isinstance(destination, str) or not destination or destination in destinations:
                raise ApplyRefused("conflicting_destination")
            destinations.add(destination)
            if action["destination"] != destination:
                raise ApplyRefused("conflicting_destination")
            if kind == "node":
                node = item["node"]
                old = pins.setdefault(node["repo"], node["commit"])
                if old != node["commit"]:
                    raise ApplyRefused("conflicting_pins")
                if action.get("install_py") != "never":
                    raise ApplyRefused("install_script_refused")
                if action.get("python") != plan["target"].get("python"):
                    raise ApplyRefused("target_changed")
            if action["kind"] == "none":
                continue
            expected = "restore_node" if kind == "node" else "download_model"
            if action["kind"] != expected or action["who"] != "agent":
                raise ApplyRefused("unsupported_action")
            declarations.append(action)
            result.append(Action(identity, _json(item), len(result), plan["digest"]))
        if declarations != plan["actions"]:
            raise ApplyRefused("conflicting_actions")
        for gap in plan["gaps"]:
            code = gap["code"]
            if "conflict" in code or code in {"human_environment_change",
                                             "remote_apply_out_of_scope"}:
                raise ApplyRefused("plan_blocked")
    except (KeyError, TypeError, ValueError) as exc:
        if isinstance(exc, ApplyRefused):
            raise
        raise ApplyRefused("invalid_plan") from None
    return tuple(result)


def _states(journal: Journal, actions: tuple[Action, ...]) -> dict[str, Event]:
    if not isinstance(journal, Journal) or type(journal.events) is not tuple:
        raise ApplyRefused("invalid_journal")
    states = {action.id: Event(action.id, "pending") for action in actions}
    refs = {action.id: action.reference_json for action in actions}
    for event in journal.events:
        if not isinstance(event, Event):
            raise ApplyRefused("invalid_journal")
        if event.action_id not in states or event.status not in _EVENTS:
            raise ApplyRefused("invalid_journal")
        if event.action_ref_json != refs[event.action_id]:
            raise ApplyRefused("invalid_journal")
        next_id = next((key for key, row in states.items()
                        if row.status not in {"done", "restart_observed"}), None)
        if event.action_id != next_id:
            raise ApplyRefused("invalid_journal")
        previous = states[event.action_id].status
        valid = (event.status == "started" and previous in {"pending", "failed"}
                 or event.status in {"done", "failed", "restart_needed"} and previous == "started"
                 or event.status == "restart_observed" and previous == "restart_needed")
        if not valid:
            raise ApplyRefused("invalid_journal")
        if event.status in {"done", "restart_needed", "restart_observed"}:
            if event.receipt_json is None or type(_load(event.receipt_json)) is not dict:
                raise ApplyRefused("invalid_journal")
        elif event.receipt_json is not None or event.restart_json is not None:
            raise ApplyRefused("invalid_journal")
        if event.status in {"restart_needed", "restart_observed"}:
            if event.restart_json is None or type(_load(event.restart_json)) is not dict:
                raise ApplyRefused("invalid_journal")
            if event.status == "restart_observed" and (
                    event.receipt_json != states[event.action_id].receipt_json
                    or event.restart_json != states[event.action_id].restart_json):
                raise ApplyRefused("invalid_journal")
        elif event.restart_json is not None:
            raise ApplyRefused("invalid_journal")
        states[event.action_id] = event
    return states


def _result(status: str, journal: Journal, actions: tuple[Action, ...],
            reason: str | None = None) -> ApplyResult:
    states = _states(journal, actions)
    done = tuple(key for key, row in states.items()
                 if row.status in {"done", "restart_observed"})
    return ApplyResult(status, journal, done, tuple(a.id for a in actions if a.id not in done),
                       reason)


def apply_requirements(snapshot: ApprovedSnapshot, *, requested_digest: str,
                       plan_digest: Callable[[Mapping], str], io: ApplyIO,
                       consent: tuple[str, ...] = (), platform: str | None = None) -> ApplyResult:
    """Apply one frozen plan, or fail before another mutation is authorized.

    Refusal after partial effects carries the newest in-memory journal. It
    never claims that arbitrary pip effects were rolled back. An interrupted
    started action is refused pending explicit target-side reconciliation.
    Every result and refusal carries the boundary B platform label.
    """
    label = apply_platform(platform)
    try:
        result = _apply(snapshot, requested_digest=requested_digest, plan_digest=plan_digest,
                        io=io, consent=consent)
    except ApplyRefused as exc:
        exc.platform = label
        raise
    return replace(result, platform=label)


def _apply(snapshot: ApprovedSnapshot, *, requested_digest: str,
           plan_digest: Callable[[Mapping], str], io: ApplyIO,
           consent: tuple[str, ...]) -> ApplyResult:
    snapshot.validate(plan_digest)
    if requested_digest != snapshot.digest:
        raise ApplyRefused("plan_changed")
    if any(not isinstance(c, str) or c != "user_env" and not _CODE.fullmatch(c)
           for c in consent):
        raise ApplyRefused("needs_code_consent")
    actions = _actions(snapshot.plan)
    original_binding = snapshot.binding
    journal = Journal(snapshot)

    def guard() -> Authority:
        current = io.observe(snapshot)
        fresh = _load(current.plan_json)
        _validate_plan(fresh, plan_digest)
        binding = _load(current.binding_json)
        expected = dict(original_binding)
        if journal.publication is not None:
            if io.verify_publication(snapshot, journal.publication) is not True:
                raise ApplyRefused("publication_changed", journal=journal)
            expected["selected_entry"] = _load(journal.publication.selection_json)
        if binding != expected:
            raise ApplyRefused("binding_changed", journal=journal)
        # These identities never become progress. RS1.5 must additionally
        # explain every changed observation, action, gap and byte total.
        for name in ("workflow", "inputs"):
            if fresh[name] != snapshot.plan[name]:
                raise ApplyRefused("plan_changed", journal=journal)
        if current.blockers:
            raise ApplyRefused("not_applicable", journal=journal)
        _actions(fresh)  # Reject conflicts even if an adapter omits a blocker.
        if snapshot.plan["target"].get("owner") == "human" and "user_env" not in consent:
            raise ApplyRefused("needs_user_env_consent", journal=journal)
        states = _states(journal, actions)
        for action in actions:
            row = states[action.id]
            if row.status in {"done", "restart_needed", "restart_observed"}:
                if io.verify(snapshot, action, _load(row.receipt_json)) is not True:
                    raise ApplyRefused("completed_bytes_changed", journal=journal)
        if not journal.events:
            if current.plan_json != snapshot.plan_json:
                raise ApplyRefused("plan_changed", journal=journal)
        elif io.reconcile(snapshot, current, journal) is not True:
            raise ApplyRefused("unexplained_progress", journal=journal)
        # Verification/reconciliation can be slow. Re-read their inputs, then
        # obtain current authority last, immediately before the caller writes.
        final = io.observe(snapshot)
        if final != current:
            raise ApplyRefused("applicability_changed", journal=journal)
        authority = io.authorize(snapshot, final, consent)
        records = [row["approval"]["record"] for row in snapshot.plan["requirements"]
                   if row["kind"] == "node"]
        if (authority.allowed is not True or _load(authority.grant_json) != expected["grant"]
                or _load(authority.records_json) != records):
            raise ApplyRefused("not_authorized", journal=journal)
        return authority

    def save(event: Event) -> None:
        nonlocal journal
        action = next(a for a in actions if a.id == event.action_id)
        event = replace(event, action_ref_json=action.reference_json)
        journal = replace(journal, events=(*journal.events, event))
        guard()
        try:
            io.checkpoint(journal, before_write=guard)
        except ApplyRefused:
            raise
        except Exception:  # noqa: BLE001 - preserve effects without native output
            raise ApplyRefused("progress_write_failed", journal=journal) from None

    def require_ready() -> None:
        if io.verify_readiness(snapshot) is not True:
            raise ApplyRefused("target_not_ready", journal=journal)
        guard()

    def load_progress() -> Journal:
        saved = io.load_journal(snapshot)
        current = saved if saved is not None else Journal(snapshot)
        if not isinstance(current, Journal) or current.snapshot != snapshot:
            raise ApplyRefused("journal_binding_changed")
        if any(row.status == "started" for row in _states(current, actions).values()):
            raise ApplyRefused("interrupted_action", journal=current)
        return current

    def check_retries() -> None:
        for action in actions:
            row = _states(journal, actions)[action.id]
            if row.status == "failed" and io.retryable(snapshot, action, row) is not True:
                raise ApplyRefused("manual_recovery", journal=journal)

    # Trusted progress can explain our own effects, but never bypass current
    # authority. Reload under the lock: another invocation could have finished
    # while we waited; a stale pre-lock journal must not duplicate its actions.
    journal = load_progress()
    guard()
    check_retries()
    with io.lock(snapshot):
        journal = load_progress()
        # Slow compute/space checks and lock acquisition cannot freeze authority.
        guard()
        check_retries()
        if journal.publication is not None:
            if any(row.status not in {"done", "restart_observed"}
                   for row in _states(journal, actions).values()):
                raise ApplyRefused("invalid_journal")
            require_ready()
            return _result("ready", journal, actions)
        # A waiting restart causes no new stage/checkpoint writes. Release the
        # target lock on return; only a same-target live witness clears it.
        for action in actions:
            row = _states(journal, actions)[action.id]
            if row.status == "restart_needed":
                guard()
                if io.restart_ready(snapshot, _load(row.restart_json)) is not True:
                    return _result("restart_needed", journal, actions)
                save(replace(row, status="restart_observed"))
        if not actions:
            # A plan with nothing left to do (for example the second plan
            # after an apply) is ready once current authority and readiness
            # hold. It writes no journal, stage or new entry revision.
            require_ready()
            return _result("ready", journal, actions, "nothing_to_apply")
        # Persist admission before staging or target effects. Storage must
        # establish A0 custody; a source-authored snapshot is never sufficient.
        if not journal.events:
            try:
                io.checkpoint(journal, before_write=guard)
            except ApplyRefused:
                raise
            except Exception:  # noqa: BLE001 - an incomplete admission cannot authorize effects
                raise ApplyRefused("progress_write_failed", journal=journal) from None
        try:
            stage = io.stage(snapshot, before_write=guard)
        except ApplyRefused:
            raise
        except Exception:  # noqa: BLE001 - no target action precedes valid staging
            raise ApplyRefused("staging_failed", journal=journal) from None
        if (not _SHA.fullmatch(stage.bundle_sha256)
                or type(_load(stage.selection_json)) is not dict
                or type(_load(stage.lock_json)) is not dict
                or io.verify_stage(snapshot, stage) is not True):
            raise ApplyRefused("staged_bundle_changed", journal=journal)
        guard()
        for action in actions:
            row = _states(journal, actions)[action.id]
            if row.status in {"done", "restart_observed"}:
                continue
            if row.status == "failed" and io.retryable(snapshot, action, row) is not True:
                raise ApplyRefused("manual_recovery", journal=journal)
            save(Event(action.id, "started"))
            try:
                guard()
                outcome = io.execute(snapshot, action, before_write=guard)
                receipt = _load(outcome.receipt_json)
                if type(receipt) is not dict or io.verify(snapshot, action, receipt) is not True:
                    raise ActionFailed
            except ActionFailed:
                save(Event(action.id, "failed"))
                return _result("failed", journal, actions, "action_failed")
            except ApplyRefused as exc:
                exc.journal = journal
                raise
            except Exception:  # noqa: BLE001 - fixed public failure, no native output
                save(Event(action.id, "failed"))
                return _result("failed", journal, actions, "action_failed")
            status = "restart_needed" if outcome.restart_json is not None else "done"
            save(Event(action.id, status, outcome.receipt_json, outcome.restart_json))
            if status == "restart_needed":
                return _result("restart_needed", journal, actions)
        require_ready()
        if io.verify_stage(snapshot, stage) is not True:
            raise ApplyRefused("staged_bundle_changed", journal=journal)
        # The resulting lock must describe observed effects, not expected future
        # work captured when the bundle was first staged. Do not select it yet.
        try:
            final_stage = io.finalize_stage(snapshot, stage, journal, before_write=guard)
        except ApplyRefused:
            raise
        except Exception:  # noqa: BLE001 - final lock/receipt failure stays unpublished
            raise ApplyRefused("staging_failed", journal=journal) from None
        if (final_stage.selection_json != stage.selection_json
                or final_stage.bundle_sha256 != stage.bundle_sha256
                or type(_load(final_stage.lock_json)) is not dict
                or io.verify_stage(snapshot, final_stage) is not True):
            raise ApplyRefused("staged_bundle_changed", journal=journal)
        stage = final_stage
        # Re-read admission after staging, then again at the actual atomic write.
        authority = guard()
        receipts = _json({"schema": "astrid.requirements-apply-receipt.v1",
                          "approved_plan": snapshot.plan,
                          "approved_digest": snapshot.digest,
                          "binding": original_binding,
                          "bundle_sha256": stage.bundle_sha256,
                          "selection": _load(stage.selection_json),
                          "code_approvals": _load(authority.records_json),
                          "lock": _load(stage.lock_json),
                          "actions": [dict(action_id=e.action_id, status=e.status,
                                           action_ref=_load(e.action_ref_json),
                                           receipt=_load(e.receipt_json) if e.receipt_json else None,
                                           restart=_load(e.restart_json) if e.restart_json else None)
                                      for e in journal.events]})
        publication = Publication(stage.selection_json, stage.bundle_sha256, receipts)
        published = replace(journal, publication=publication)
        try:
            io.publish(stage, published, expected_selection=original_binding["selected_entry"],
                       before_write=guard)
        except ApplyRefused:
            raise
        except Exception:  # noqa: BLE001 - an interrupted swap is unknown, never rolled back
            raise ApplyRefused("publication_unconfirmed", journal=journal) from None
        journal = published
        if io.verify_publication(snapshot, publication) is not True:
            raise ApplyRefused("publication_unverified", journal=journal)
        return _result("ready", journal, actions)


_NEXT_STEPS = {
    "ready": "The approved plan is applied, verified and recorded in the selected entry.",
    "nothing_to_apply": "Nothing to apply: every approved requirement is already present and verified.",
    "failed": ("Run the same --apply DIGEST again to retry only the remaining actions. "
               "A failed node install is never retried automatically; it needs manual recovery."),
    "restart_needed": ("Restart the selected ComfyUI yourself, then run the same --apply DIGEST "
                       "again. Astrid never restarts it."),
    "refused": ("Nothing further was written. Preview the plan again and approve its current "
                "digest; actions listed as done remain on the target."),
}


def _progress(journal: Journal | None, snapshot: ApprovedSnapshot | None) -> dict | None:
    if journal is None or snapshot is None:
        return None
    try:
        actions = _actions(snapshot.plan)
        states = _states(journal, actions)
    except ApplyRefused:
        return None
    groups = {"done": [], "restart_needed": [], "failed": [], "interrupted": [], "pending": []}
    names = {"done": "done", "restart_observed": "done", "restart_needed": "restart_needed",
             "failed": "failed", "started": "interrupted", "pending": "pending"}
    for action in actions:
        groups[names[states[action.id].status]].append(action.id)
    return groups


def apply_envelope(outcome: ApplyResult | ApplyRefused, *,
                   snapshot: ApprovedSnapshot | None = None) -> dict:
    """User-visible transport for one outcome, with the exact approved plan.

    The original P0/D0 travel unchanged; the platform label and, off Linux,
    the beta notice and report link are always present.
    """
    if isinstance(outcome, ApplyResult):
        journal, status, reason = outcome.journal, outcome.status, outcome.reason
    elif isinstance(outcome, ApplyRefused):
        journal, status, reason = outcome.journal, "refused", outcome.code
    else:
        raise TypeError("apply_envelope needs an ApplyResult or ApplyRefused")
    label = outcome.platform or apply_platform()
    approved = journal.snapshot if journal is not None else snapshot
    try:
        plan = approved.plan if approved is not None else None
    except ApplyRefused:  # an undecodable snapshot is reported, never repaired
        approved, plan = None, None
    step = _NEXT_STEPS["nothing_to_apply" if reason == "nothing_to_apply" else status]
    return {"schema": "astrid.requirements-apply-outcome.draft1", "status": status,
            "reason": reason,
            "approved_digest": plan.get("digest") if isinstance(plan, dict) else None,
            "plan": plan,
            "actions": _progress(journal, approved),
            "published": bool(journal is not None and journal.publication is not None),
            "platform": label.as_dict(), "notice": label.notice, "next_step": step}

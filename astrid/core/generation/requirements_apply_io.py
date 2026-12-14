"""WS-3 apply as a thin layer over RS1.5's ``OperationRunner`` (WS-3d).

There is one coordinator: ``requirements_resume.OperationRunner`` drives
``generate requirements FILE --entry NAME --apply DIGEST``. This module only
binds it (Lead ruling #2449 7685482696):

- custody is the RS1.5 ``OperationHome`` the owner enrolled explicitly with
  ``astrid generate requirements-enroll`` (``requirements_enrollment``),
  opened for the realm and actor of a verified Runtime handshake. Without an
  enrollment apply refuses ``custody_unavailable`` and writes nothing;
- ``ApplyBindings`` maps onto the existing WS-3 seams: the producer and digest
  are ``requirements.select_public_producer`` (the same reviewed producer the
  preview and ``apply_snapshot`` use; for RS1.5's reread of the approved
  target it is the raw producer, because that target already carries WS-3c's
  measured ``required_disk_bytes`` and a fresh plan must not re-measure it),
  the target observer is ``LiveTarget`` over
  ``requirements.selected_target(placement)``, reporting the measured disk
  need as the preview displays it, the entry publisher is VibeComfy
  ``import_as_entry`` and the target lock is the selected managed target's
  install lock;
- RS1.5's ``ActionWriter`` contract is met by thin adapters over
  ``ExactActionWriters``: a ``download_model`` action uses the writer under
  ``asset_gaps.apply_attached_model_download`` (``_fetch_into_folder``:
  staged in the destination folder, size and SHA-256 verified, published
  without replacing any file, interrupted bytes kept as a private resume
  part); a ``restore_node`` action uses the installer under
  ``asset_alignment._align_selected`` (``_install_pack``: VibeComfy
  ``restore_pack`` in the selected target's own interpreter; ``install.py``
  never runs), only on Astrid's managed target, and always requires a
  restart. The node writer's approval records come from the admission
  record's requirement row, because RS1.5's pre-write check returns nothing;
- there is no production restart observer, so a node install stays at
  ``restart_required`` (the barrier is recorded and cannot clear);
- every initial apply gets a fresh ``request_id``; a retry after a failure,
  restart or crash is ``--resume`` by digest and is never a new start.

Before custody, an initial apply recomputes the public plan exactly as the
preview does and refuses a stale digest (``plan_changed``) or code outside the
catalog and baked pins without ``--consent code=CODE`` (``not_authorized``),
read-only. A reusable-grant route stays fail-closed until the P35/TR-1 grant
seam exists. Boundary B is the one RS1.5 label (``boundary_status``): Linux is
qualified by hosted CI; macOS and Windows run the same apply as a beta with
the #4680 notice. Nothing here claims protection from same-user code.

``ComposedApplyIO`` and ``P56Authority.authorize`` remain the WS-3 reference
binding of ``requirements_apply.ApplyIO`` that its fake-qualified proofs use;
no command reaches them.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import shutil
import time
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from .requirements_apply import (
    _SHA,
    Action,
    ActionFailed,
    ActionResult,
    ApplyRefused,
    ApprovedSnapshot,
    Authority,
    Event,
    Journal,
    Observation,
    Publication,
    StagedEntry,
    _json,
    _load,
    apply_platform,
)
from .requirements_record import RecordRefused
from .requirements_resume import (
    OUTCOME_SCHEMA,
    ApplyBindings,
    OperationRunner,
    WriterFailed,
    WriterOutcome,
)

# Disclosed producer gaps that do not block apply on their own: node code
# approval is decided by P56 admission, and install-time dependency
# resolution is the accepted D12 disclosure. Every other gap blocks.
NONBLOCKING_GAPS = frozenset({"node_code_unapproved", "package_observation_unknown",
                              "package_resolution_unknown", "dependency_tree_incomplete"})
_ENTRY_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
_INTENTS = ("initial", "resume", "inspect")

RS15_SEAMS = (
    {"seam": "OperationCustody", "contract": "RS1.5 65b5deba §3, §3.3, §11.2-§11.6",
     "used_for": "the immutable admission and append-only journal in the issuer's trusted home",
     "bound_to": "requirements_custody.OperationHome, enrolled by requirements_enrollment and "
                 "opened for the verified Runtime realm and actor"},
    {"seam": "EffectProjection", "contract": "RS1.5 65b5deba §3.3, §4.2 transition table",
     "used_for": "explain every difference between P0 and a fresh Pt from independently verified "
                 "effects", "bound_to": "requirements_resume.reconcile, inside OperationRunner"},
    {"seam": "EntryPublisher", "contract": "RS1.5 65b5deba §7, §11.7-§11.8; F5",
     "used_for": "the action record, P56 sidecar and lock staged with the bundle and selected once",
     "bound_to": "OperationRunner._publish over VibeComfy import_as_entry"},
    {"seam": "RestartWitness", "contract": "RS1.5 65b5deba §5 restart gate, §9 F4 row",
     "used_for": "the prior live process in a restart barrier and its replacement",
     "bound_to": "ApplyBindings.restart_observer; no production witness exists, so a node "
                 "install stays restart_required"},
    {"seam": "PlanObserver", "contract": "RS1.5 65b5deba §2, §4.1 step 1, §4.2 step 4",
     "used_for": "the same public producer and options as the WS-9 preview and the selected target",
     "bound_to": "ApplyBindings.producer/plan_digest/observe_target: requirements."
                 "select_public_producer and requirements.selected_target"},
)

# Fixed next steps for the command transport. None names a refusal's input
# values; every refusal says nothing further was written.
_STEPS = {
    "complete": ("The approved plan is applied, verified and recorded in the entry. Publication "
                 "is not readiness: check readiness separately."),
    "inspected": "This is a read-only view of the recorded operation; nothing ran.",
    "replayed": "This request was already admitted; nothing ran again. Use --resume or --inspect.",
    "partial": ("Run the same command with --resume to retry only the remaining actions. A failed "
                "node install is never retried automatically."),
    "restart_required": ("Restart the selected ComfyUI yourself, then run the same command with "
                         "--resume. Astrid never restarts it."),
    "manual_recovery": ("This action's effects are unknown; recover them by hand. Astrid will not "
                        "clear an incomplete state, replace a file or reinstall."),
    "restart_unwitnessed": ("The node pack is installed and verified; the remaining actions did not run "
                            "and the entry was not published. Astrid never restarts ComfyUI, and it cannot "
                            "yet verify a restart (there is no restart witness), so --resume stays stopped "
                            "here until one exists."),
    "published_unacknowledged": ("The entry was published but the publication is not yet "
                                 "acknowledged; run the same command with --resume --recover."),
}
_REFUSAL_STEPS = {
    "confirmation_required": "Use --apply with the exact 64-character plan digest. Nothing was read or written.",
    "invalid_intent": "Use --recover only with --resume. Nothing was read or written.",
    "entry_required": ("Name the destination entry with --entry NAME (letters, digits, '.', '_' and "
                       "'-'); apply imports FILE into that entry. The ENTRY-only form is not "
                       "supported. Nothing was written."),
    "fresh_reset_forbidden": ("An operation for this approved digest already exists. Continue it with "
                              "--resume or look at it with --inspect; a retry is never a new start. "
                              "Nothing was written."),
    "completed_operation_not_new": ("This approved digest was already applied. Preview again; a new "
                                    "plan has a new digest. Nothing was written."),
    "missing_resume_never_fresh": ("No recorded operation matches this digest in the enrolled custody "
                                   "home, so there is nothing to resume or inspect. Operations from a "
                                   "custody home replaced by re-enrollment are not carried forward. "
                                   "Nothing was written."),
    "plan_changed": ("The plan changed since this digest was approved. Preview again and approve its "
                     "current digest. If an earlier apply of this digest stopped part way, continue it "
                     "with --resume instead; a retry is never a new start. Nothing was written."),
    "not_applicable": ("The selected target cannot take this plan with the writers Astrid has (for "
                       "example a node pack on a ComfyUI you manage yourself). Nothing was written."),
}


class OperationCustody(Protocol):
    """RS1.5 issuer/receiver custody. A missing record is never fresh absence."""

    def load_journal(self, snapshot: ApprovedSnapshot) -> Journal | None: ...
    def checkpoint(self, journal: Journal, *, before_write: Callable[[], Authority]) -> None: ...


class EffectProjection(Protocol):
    def reconcile(self, snapshot: ApprovedSnapshot, current: Observation, journal: Journal) -> bool: ...


class EntryPublisher(Protocol):
    def stage(self, snapshot: ApprovedSnapshot, *, before_write) -> StagedEntry: ...
    def finalize_stage(self, snapshot: ApprovedSnapshot, stage: StagedEntry, journal: Journal,
                       *, before_write) -> StagedEntry: ...
    def verify_stage(self, snapshot: ApprovedSnapshot, stage: StagedEntry) -> bool: ...
    def publish(self, stage: StagedEntry, journal: Journal, *, expected_selection: dict,
                before_write) -> None: ...
    def verify_publication(self, snapshot: ApprovedSnapshot, publication: Publication) -> bool: ...


class RestartWitness(Protocol):
    def instance(self, target: dict) -> dict | None: ...
    def ready(self, boundary: dict) -> bool: ...


class UnprovenRestartWitness:
    """No same-target process/schema witness exists yet (RS1.5 §9, F4).

    Without one a restart can never be observed, so a node install stays at
    ``restart_needed``; elapsed time, an open port or an unchanged schema
    response are not evidence. ``observe`` has the shape of RS1.5's
    ``ApplyBindings.restart_observer`` and likewise observes nothing.
    """

    def instance(self, target: dict) -> dict | None:
        return None

    def ready(self, boundary: dict) -> bool:
        return False

    def observe(self) -> dict | None:
        """RS1.5 shape ``{process, target_binding_sha256, classes}``; ``None``: unknown."""
        return None


def _sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _local(target: dict) -> bool:
    return target.get("location") == "local" and target.get("placement_class") != "runpod"


def _managed(target: dict) -> bool:
    return _local(target) and target.get("placement_class") == "local" and target.get("owner") == "astrid"


def _within(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return True


class ExactActionWriters:
    """One admitted action through an existing writer, then a byte-level receipt."""

    def __init__(self, *, managed_target=None, http_client=None, installer=None, pack_state=None,
                 restart_witness: RestartWitness | None = None, deadline_seconds: float = 3600.0):
        self.managed_target = managed_target
        self.http_client = http_client
        self.installer = installer
        self.pack_state = pack_state
        self.restart_witness = restart_witness or UnprovenRestartWitness()
        self.deadline_seconds = deadline_seconds

    # -- read-only applicability -------------------------------------------------

    def blockers(self, plan: dict) -> tuple[str, ...]:
        """Refusals known before any write, from the fresh public plan."""
        found = set()
        target = plan.get("target") or {}
        for gap in plan.get("gaps", ()):
            if gap.get("code") not in NONBLOCKING_GAPS:
                found.add("gap:" + str(gap.get("code")))
        if plan.get("actions") and not _local(target):
            found.add("remote_apply_out_of_scope")
        for item in plan.get("requirements", ()):
            kind = (item.get("action") or {}).get("kind")
            if kind == "download_model":
                try:
                    self._model_item(plan, item)
                except ApplyRefused as exc:
                    found.add(exc.code)
            elif kind == "restore_node":
                if not _managed(target) or self.managed_target is None:
                    found.add("node_writer_unavailable")
                elif not self._managed_binding_matches(target):
                    found.add("target_changed")
        return tuple(sorted(found))

    def _managed_binding_matches(self, target: dict) -> bool:
        managed = self.managed_target
        return (managed is not None
                and target.get("root") == str(managed.root)
                and target.get("python") == managed.python
                and target.get("models_root") == str(managed.models_root)
                and target.get("custom_nodes_root") == str(managed.custom_nodes_root))

    def target_lock(self, snapshot: ApprovedSnapshot) -> AbstractContextManager:
        return self.lock_for(snapshot.plan["target"])

    def lock_for(self, target: dict) -> AbstractContextManager:
        """The selected managed target's existing install lock.

        The attached fetch-models route has no Astrid target lock today; the
        same no-lock behaviour is kept for a model-only plan on a person's
        ComfyUI, where no node writer is offered.
        """
        if _managed(target) and self.managed_target is not None:
            return self.managed_target.install_lock(deadline=time.monotonic() + self.deadline_seconds)
        return contextlib.nullcontext()

    # -- models ----------------------------------------------------------------

    @staticmethod
    def _model_item(plan: dict, item: dict) -> dict:
        target = plan["target"]
        model, source = item.get("model") or {}, item.get("source") or {}
        url, sha, size = source.get("url"), source.get("sha256"), item.get("size_bytes")
        if (not isinstance(url, str) or not url or not isinstance(sha, str) or not _SHA.fullmatch(sha)
                or type(size) is not int or size < 0):
            raise ApplyRefused("model_identity_unknown")
        if (model.get("url") != url or model.get("sha256") != sha
                or model.get("size_bytes") not in (None, size)):
            raise ApplyRefused("invalid_plan")
        if "target_path" in model:
            # A model inside a node pack (RS1.5 A5) has no approved writer.
            raise ApplyRefused("model_writer_unavailable")
        root, destination = target.get("models_root"), item.get("destination")
        if not _local(target) or root is None or not isinstance(destination, str):
            raise ApplyRefused("model_destination_unverified")
        path = Path(destination)
        if not path.is_absolute() or not _within(path.parent, Path(root)) or path.name in ("", ".", ".."):
            raise ApplyRefused("model_destination_unverified")
        return {"folder": str(path.parent), "file": path.name, "url": url, "sha256": sha, "bytes": size}

    def _download(self, snapshot: ApprovedSnapshot, action: Action, before_write) -> ActionResult:
        observed = self.fetch_model(snapshot.plan["target"], action.requirement, before_write)
        return ActionResult(_json(self._receipt(action, observed["sha256"], observed["bytes"])))

    def fetch_model(self, target: dict, requirement: dict, before_write) -> dict:
        """Fetch one approved model through the fetch-models writer; never replace a file."""
        from .asset_gaps import (
            DOWNLOAD_MARGIN_BYTES,
            _fetch_into_folder,
            _hard_links_supported,
            _verify_confirmed_present,
            download_peak_bytes,
        )

        item = self._model_item({"target": target}, requirement)
        folder, final = Path(item["folder"]), Path(item["folder"]) / item["file"]
        root = Path(target["models_root"])
        before_write()
        try:
            if os.path.lexists(final):
                raise ActionFailed  # never replaced; the person's file stays as it is
            if not folder.is_dir():
                if not _managed(target):
                    raise ActionFailed  # a person's model folder is never created for them
                folder.mkdir(parents=True, exist_ok=True)
            if not _within(folder.resolve(strict=True), root.resolve(strict=True)):
                raise ActionFailed
            # The fetch-models space rule: the file, its staging copy and the
            # retained partial at their peak, plus the fixed margin.
            part = folder / f".{item['file']}.astrid-resume"
            partial = part.stat().st_size if part.is_file() and not part.is_symlink() else 0
            peak = download_peak_bytes([item], {(item["folder"], item["file"]): partial})
            if shutil.disk_usage(folder).free < peak + DOWNLOAD_MARGIN_BYTES:
                raise ActionFailed
            item["hard_links"] = _hard_links_supported(folder)
            _fetch_into_folder(item, self.http_client)
            return _verify_confirmed_present(item)
        except ApplyRefused:
            raise
        except Exception:  # noqa: BLE001 - the coordinator records a fixed failure code
            raise ActionFailed from None

    @staticmethod
    def _receipt(action: Action, sha256: str, size: int) -> dict:
        return {"action": _load(action.reference_json), "kind": "download_model",
                "destination": action.requirement["destination"],
                "requirement_sha256": _sha256_text(action.requirement_json),
                "sha256": sha256, "size_bytes": size}

    # -- node packs ------------------------------------------------------------

    def _pack(self, requirement: dict, records: list) -> dict:
        from .node_approvals import approval_record, reviewed_approvals

        node = requirement["node"]
        destination = Path(requirement["destination"])
        pack = {"name": destination.name, "repository": node["repo"], "revision": node["commit"],
                "requirements_txt": node.get("requirements_txt"),
                "pip_no_deps": list(node.get("pip_no_deps") or [])}
        identity = {"repo": node["repo"], "commit": node["commit"],
                    "requirements_txt": pack["requirements_txt"], "pip_no_deps": pack["pip_no_deps"]}
        current = approval_record(identity, placement_class="local")
        if current in reviewed_approvals([identity], placement_class="local"):
            return pack  # a shipped review covers it; no entry-owned record is attached
        approved = [row for row in records if row == current]
        if not approved:
            raise ApplyRefused("not_authorized")
        return {**pack, "code_approvals": approved}

    def _restore(self, snapshot: ApprovedSnapshot, action: Action, before_write) -> ActionResult:
        target = snapshot.plan["target"]
        prior, pack = self.install_node(target, action.requirement, before_write)
        receipt = {"action": _load(action.reference_json), "kind": "restore_node",
                   "destination": str(Path(action.requirement["destination"])),
                   "requirement_sha256": _sha256_text(action.requirement_json),
                   "repo": pack["repository"], "commit": pack["revision"],
                   "recipe_sha256": action.requirement.get("recipe_sha256"), "state": "verified"}
        boundary = {"target": target, "prior_instance": prior, "action": _load(action.reference_json)}
        return ActionResult(_json(receipt), _json(boundary))

    def install_node(self, target: dict, requirement: dict, before_write, *,
                     records: list | None = None) -> tuple[dict | None, dict]:
        """Install one approved pack on the managed target; never replace a checkout.

        ``records`` are the admitted P56 records. When omitted (the WS-3
        reference coordinator), they come from ``before_write()``'s current
        authority instead.
        """
        from . import asset_alignment

        managed = self.managed_target
        if not _managed(target) or managed is None or not self._managed_binding_matches(target):
            raise ApplyRefused("node_writer_unavailable")
        destination = Path(requirement["destination"])
        if destination != Path(managed.custom_nodes_root) / destination.name:
            raise ApplyRefused("target_changed")
        state = self.pack_state or asset_alignment._pack_state
        prior = self.restart_witness.instance(target)
        authority = before_write()
        if records is None:
            records = _load(authority.records_json)
        pack = self._pack(requirement, records)
        try:
            if destination.exists() and state(managed, pack) != "verified":
                raise ActionFailed  # D1: an existing different checkout is never replaced
            if self.installer is None:
                asset_alignment._install_pack(managed, pack,
                                              deadline=time.monotonic() + self.deadline_seconds)
            else:
                self.installer(managed, pack)
            if state(managed, pack) != "verified":
                raise ActionFailed
        except ApplyRefused:
            raise
        except Exception:  # noqa: BLE001 - uncertain pip effects stay a recorded failure
            raise ActionFailed from None
        return prior, pack

    # -- ApplyIO action methods (the WS-3 reference coordinator) ----------------

    def execute(self, snapshot: ApprovedSnapshot, action: Action, *, before_write) -> ActionResult:
        kind = action.requirement["action"]["kind"]
        if kind == "download_model":
            return self._download(snapshot, action, before_write)
        if kind == "restore_node":
            return self._restore(snapshot, action, before_write)
        raise ApplyRefused("unsupported_action")

    def verify(self, snapshot: ApprovedSnapshot, action: Action, receipt: dict) -> bool:
        """Re-read the actual effect now; a stored receipt alone proves nothing."""
        try:
            kind = action.requirement["action"]["kind"]
            if kind == "download_model":
                from .asset_gaps import _verify_confirmed_present

                item = self._model_item(snapshot.plan, action.requirement)
                observed = _verify_confirmed_present(item)
                return receipt == self._receipt(action, observed["sha256"], observed["bytes"])
            if kind == "restore_node":
                from . import asset_alignment

                managed = self.managed_target
                if managed is None or not self._managed_binding_matches(snapshot.plan["target"]):
                    return False
                node = action.requirement["node"]
                pack = {"name": Path(action.requirement["destination"]).name,
                        "repository": node["repo"], "revision": node["commit"],
                        "requirements_txt": node.get("requirements_txt"),
                        "pip_no_deps": list(node.get("pip_no_deps") or [])}
                state = self.pack_state or asset_alignment._pack_state
                expected = {"action": _load(action.reference_json), "kind": "restore_node",
                            "destination": action.requirement["destination"],
                            "requirement_sha256": _sha256_text(action.requirement_json),
                            "repo": node["repo"], "commit": node["commit"],
                            "recipe_sha256": action.requirement.get("recipe_sha256"),
                            "state": "verified"}
                return receipt == expected and state(managed, pack) == "verified"
        except Exception:  # noqa: BLE001 - anything unverifiable is not done
            return False
        return False

    def retryable(self, snapshot: ApprovedSnapshot, action: Action, failed: Event) -> bool:
        """Only a model failure that left no final file and a plain partial."""
        if action.requirement["action"]["kind"] != "download_model":
            return False  # failed node/pip effects need manual recovery (RS1.5 §5)
        try:
            item = self._model_item(snapshot.plan, action.requirement)
        except ApplyRefused:
            return False
        folder = Path(item["folder"])
        final, part = folder / item["file"], folder / f".{item['file']}.astrid-resume"
        if os.path.lexists(final):
            return False
        if part.is_symlink():
            return False
        return not part.exists() or (part.is_file() and part.stat().st_nlink == 1)

    def restart_ready(self, snapshot: ApprovedSnapshot, boundary: dict) -> bool:
        if boundary.get("target") != snapshot.plan["target"]:
            return False
        return self.restart_witness.ready(boundary) is True


# -- RS1.5 ActionWriter adapters --------------------------------------------------

class _RunnerWriter:
    """Shared shape: RS1.5 hands the frozen descriptor and the admitted row."""

    kind = ""
    writer_ref = ""

    def __init__(self, writers: ExactActionWriters, observe_target: Callable[[], dict]):
        self.writers = writers
        self.observe_target = observe_target

    def _check(self, action: dict, requirement: dict) -> None:
        if action.get("kind") != self.kind or requirement.get("action") != action:
            raise ApplyRefused("unsupported_action")


class ModelFetchWriter(_RunnerWriter):
    """RS1.5 ``ActionWriter`` for ``download_model`` over the fetch-models writer.

    The runner's guard (its live-binding recheck) runs immediately before the
    transfer; RS1.5 then verifies the published bytes independently.
    """

    kind = "download_model"
    writer_ref = "astrid.fetch-models"

    def execute(self, action: dict, requirement: dict, *, before_write) -> WriterOutcome:
        self._check(action, requirement)
        try:
            self.writers.fetch_model(self.observe_target(), requirement, before_write)
        except ActionFailed:
            raise WriterFailed() from None
        return WriterOutcome()


class NodeRestoreWriter(_RunnerWriter):
    """RS1.5 ``ActionWriter`` for ``restore_node`` over the managed installer.

    RS1.5's pre-write check returns nothing, so the exact P56 record comes
    from the admission record: the admitted requirement row's approval, which
    the issuer matched against current exact consent or a shipped review. A
    new node always needs a restart before anything after it runs.
    """

    kind = "restore_node"
    writer_ref = "astrid.restore-node"

    def execute(self, action: dict, requirement: dict, *, before_write) -> WriterOutcome:
        self._check(action, requirement)
        record = (requirement.get("approval") or {}).get("record")
        try:
            self.writers.install_node(self.observe_target(), requirement, before_write,
                                      records=[record] if isinstance(record, dict) else [])
        except ActionFailed:
            raise WriterFailed() from None
        return WriterOutcome(restart_required=True, required_classes=())


def action_writers(writers: ExactActionWriters, observe_target: Callable[[], dict]) -> dict:
    return {"download_model": ModelFetchWriter(writers, observe_target),
            "restore_node": NodeRestoreWriter(writers, observe_target)}


def restart_observer(witness: Any) -> Callable[[], dict | None] | None:
    """RS1.5 ``restart_observer`` from a witness with that shape, else none."""
    observe = getattr(witness, "observe", None)
    return observe if callable(observe) else None


class LiveTarget:
    """RS1.5's live target observer: the selected target as the plan displays it.

    WS-3c binds the transfer owner's measured disk need into the displayed
    target (``required_disk_bytes``); ``selected_target`` itself reports
    ``None`` for it. RS1.5 rechecks the displayed target bytes before every
    write, so once the approved plan is known this observer measures that
    plan's need on the live target with WS-3c's own rule. It never copies the
    approved value and never loosens RS1.5's comparison: a changed target
    measures differently (or unknown) and refuses.
    """

    def __init__(self, placement: str):
        self.placement = placement
        self.approved: dict | None = None

    def __call__(self) -> dict:
        from . import requirements

        live = dict(requirements.selected_target(self.placement))
        if self.approved is not None:
            live["required_disk_bytes"] = requirements._required_disk_bytes({**self.approved, "target": live})
        return live


def _managed_target(target: dict):
    """The selected managed target for the node writer, read-only, or ``None``."""
    if not _managed(target):
        return None
    from . import asset_alignment

    try:
        return asset_alignment.selected_target()
    except Exception:  # noqa: BLE001 - an unavailable writer is a named pre-admission refusal
        return None


def production_bindings(args, *, writers: ExactActionWriters | None = None) -> tuple[ApplyBindings,
                                                                                    ExactActionWriters]:
    """``ApplyBindings`` from the seams Agent has; every read is read-only."""
    from vibecomfy.entries import import_as_entry

    from . import requirements

    public_plan, plan_digest, _ = requirements.select_public_producer()
    # RS1.5 rereads the plan for the approved target, which already carries
    # the measured need; re-measuring would change the target, so the reread
    # uses the raw producer under WS-3c's wrapper.
    producer = getattr(public_plan, "__wrapped__", public_plan)
    observe_target = LiveTarget(getattr(args, "placement", "auto"))
    if writers is None:
        writers = ExactActionWriters(managed_target=_managed_target(observe_target()))
    bindings = ApplyBindings(
        producer=producer, plan_digest=plan_digest, observe_target=observe_target,
        writers=action_writers(writers, observe_target), import_entry=import_as_entry,
        target_lock=lambda: writers.lock_for(observe_target()),
        restart_observer=restart_observer(writers.restart_witness))
    return bindings, writers


class P56Authority:
    """Current P56 admission for one plan; it never persists approval."""

    def __init__(self, *, entry: dict | None = None, retry_argv=("astrid", "generate", "requirements")):
        self.entry = entry
        self.retry_argv = list(retry_argv)

    def authorize(self, snapshot: ApprovedSnapshot, observation: Observation,
                  consent: tuple[str, ...]) -> Authority:
        return self.authorize_plan(snapshot.plan, consent, grant=snapshot.binding["grant"])

    def authorize_plan(self, plan: dict, consent: tuple[str, ...], *, grant: dict | None = None) -> Authority:
        from .node_approvals import authorize_nodes
        from .preflight import GenerationReadinessError

        denied = Authority(_json([]), _json(grant), False)
        if grant is not None:
            return denied  # reusable trust (P35/TR-1) is not available: fail closed
        nodes = [row["node"] for row in plan["requirements"] if row["kind"] == "node"]
        if not nodes:
            return Authority(_json([]), _json(None), True)
        try:
            records = authorize_nodes(nodes, placement_class=plan["target"]["placement_class"],
                                      consent=tuple(consent), entry=self.entry,
                                      retry_argv=self.retry_argv, persist=False)
        except (GenerationReadinessError, ValueError, OSError, KeyError, TypeError):
            return denied
        return Authority(_json(records), _json(None), True)


class ComposedApplyIO:
    """WS-3 reference implementation of ``requirements_apply.ApplyIO``.

    Its fake-qualified proofs keep using it. No command reaches it: the apply
    command is bound to ``OperationRunner`` by ``production_bindings``.
    """

    def __init__(self, *, observer: Callable[[ApprovedSnapshot], Observation], authority: P56Authority,
                 writers: ExactActionWriters, custody: OperationCustody, projection: EffectProjection,
                 publisher: EntryPublisher, readiness: Callable[[ApprovedSnapshot], bool]):
        self.observer = observer
        self.authority = authority
        self.writers = writers
        self.custody = custody
        self.projection = projection
        self.publisher = publisher
        self.readiness = readiness

    def observe(self, snapshot):
        observation = self.observer(snapshot)
        extra = self.writers.blockers(_load(observation.plan_json))
        return Observation(observation.plan_json, observation.binding_json,
                           tuple(sorted({*observation.blockers, *extra})))

    def authorize(self, snapshot, observation, consent):
        return self.authority.authorize(snapshot, observation, consent)

    def lock(self, snapshot):
        return self.writers.target_lock(snapshot)

    def load_journal(self, snapshot):
        return self.custody.load_journal(snapshot)

    def checkpoint(self, journal, *, before_write):
        self.custody.checkpoint(journal, before_write=before_write)

    def reconcile(self, snapshot, current, journal):
        return self.projection.reconcile(snapshot, current, journal)

    def verify(self, snapshot, action, receipt):
        return self.writers.verify(snapshot, action, receipt)

    def retryable(self, snapshot, action, failed):
        return self.writers.retryable(snapshot, action, failed)

    def restart_ready(self, snapshot, boundary):
        return self.writers.restart_ready(snapshot, boundary)

    def execute(self, snapshot, action, *, before_write):
        return self.writers.execute(snapshot, action, before_write=before_write)

    def stage(self, snapshot, *, before_write):
        return self.publisher.stage(snapshot, before_write=before_write)

    def finalize_stage(self, snapshot, stage, journal, *, before_write):
        return self.publisher.finalize_stage(snapshot, stage, journal, before_write=before_write)

    def verify_stage(self, snapshot, stage):
        return self.publisher.verify_stage(snapshot, stage)

    def verify_readiness(self, snapshot):
        return self.readiness(snapshot) is True

    def publish(self, stage, journal, *, expected_selection, before_write):
        self.publisher.publish(stage, journal, expected_selection=expected_selection,
                               before_write=before_write)

    def verify_publication(self, snapshot, publication):
        return self.publisher.verify_publication(snapshot, publication)


def rs15_custody(context=None, *, environ=None):
    """The RS1.5 custody apply binds: the owner-enrolled ``OperationHome``.

    Until the owner runs ``astrid generate requirements-enroll`` there is no
    trusted operation home, so this refuses ``custody_unavailable`` before
    any Runtime contact, read of progress or write, on every platform alike
    (never a platform switch-off). A JSON file or app-state key is not a
    substitute, and apply never enrolls on its own.
    """
    from .requirements_enrollment import live_context, load_binding, open_home

    if load_binding(environ) is None:
        raise ApplyRefused("custody_unavailable")
    return open_home(context if context is not None else live_context(), environ=environ)


def describe_seams() -> str:
    return json.dumps(RS15_SEAMS, indent=2, sort_keys=True)


# -- the apply command --------------------------------------------------------------

def _intent(args) -> str:
    resume, inspect = bool(getattr(args, "resume", False)), bool(getattr(args, "inspect", False))
    if resume and inspect:
        raise ApplyRefused("invalid_intent")
    if getattr(args, "recover", False) and not resume:
        raise ApplyRefused("invalid_intent")
    return "resume" if resume else "inspect" if inspect else "initial"


@dataclass
class BoundApply:
    """One apply invocation bound to the one coordinator, ready to run."""

    runner: OperationRunner
    intent: str
    requested_digest: str
    plan: dict | None = None
    consent: tuple[str, ...] = ()
    source: str | None = None
    entry_id: str | None = None
    request_id: str | None = None
    issuer: Any = None
    recover: bool = False

    def run(self) -> dict:
        if self.intent == "initial":
            return self.runner.start(self.plan, requested_digest=self.requested_digest,
                                     consent=list(self.consent), source=self.source,
                                     entry_id=self.entry_id, request_id=self.request_id,
                                     issuer=self.issuer)
        if self.intent == "resume":
            return self.runner.resume(requested_digest=self.requested_digest, recover=self.recover)
        if self.intent == "inspect":
            return self.runner.inspect(requested_digest=self.requested_digest)
        raise ApplyRefused("invalid_intent")


def _production_build(args, *, live: Callable[[], Any] | None = None, environ=None, bindings=None,
                      writers: ExactActionWriters | None = None) -> BoundApply:
    """Read-only admission for one invocation, then the RS1.5 binding.

    Initial intent, in order and with no write: recompute the public plan
    exactly as the preview does and require the requested digest; refuse a
    bare or stale code; admit node code through P56 (code outside the catalog
    or baked pins needs ``--consent code=CODE``). Every intent then requires
    the owner's enrollment (``custody_unavailable`` without one, before any
    Runtime contact), a destination entry for a new apply, the verified
    Runtime context and the enrolled home, and refuses a plan the available
    writers cannot apply. ``live`` (the verified-context provider),
    ``environ``, ``bindings`` and ``writers`` are test seams; production reads
    the live handshake and binds the real seams.
    """
    from . import requirements
    from .requirements_admission import current_issuer
    from .requirements_enrollment import live_context, load_binding, open_home

    intent = _intent(args)
    requested = args.apply
    plan, source, consent = None, None, tuple(getattr(args, "consent", ()) or ())
    try:
        if intent == "initial":
            source, plan, valid, _digest = requirements.apply_snapshot(args)
            if plan["digest"] != requested:
                plan = None  # a stale digest transports no plan
                raise ApplyRefused("plan_changed")
            if not valid:
                raise ApplyRefused("needs_code_consent")
            authority = P56Authority(retry_argv=("astrid", "generate", "requirements", str(source)))
            if authority.authorize_plan(plan, consent).allowed is not True:
                raise ApplyRefused("not_authorized")
        if load_binding(environ) is None:
            raise ApplyRefused("custody_unavailable")
        entry_id = getattr(args, "entry", None)
        if intent == "initial" and (not isinstance(entry_id, str) or not _ENTRY_ID.fullmatch(entry_id)):
            raise ApplyRefused("entry_required")
        issuer = current_issuer()
        home = open_home((live or live_context)(), issuer=issuer, environ=environ)
        if bindings is None:
            bindings, writers = production_bindings(args, writers=writers)
        runner = OperationRunner(home, bindings)
        # Writers that cannot apply this plan refuse before admission (or,
        # on resume, before another action starts). Inspect only reads.
        approved = plan
        if intent == "resume":
            approved = runner.inspect(requested_digest=requested)["approved_plan"]
        if isinstance(bindings.observe_target, LiveTarget):
            bindings.observe_target.approved = approved
        blockers = writers.blockers(approved) if writers is not None and approved is not None else ()
        if intent != "inspect" and blockers:
            refusal = ApplyRefused("not_applicable")
            refusal.blockers = list(blockers)
            raise refusal
    except ApplyRefused as exc:
        exc.plan = plan
        raise
    return BoundApply(runner, intent, requested, plan=plan, consent=consent,
                      source=None if source is None else str(source), entry_id=entry_id,
                      request_id=os.urandom(16).hex() if intent == "initial" else None,
                      issuer=issuer, recover=bool(getattr(args, "recover", False)))


def command_envelope(*, status: str, reason: str | None, label: dict, outcome: dict | None = None,
                     plan: dict | None = None, request_id: str | None = None,
                     blockers: list | None = None) -> dict:
    """The command transport: RS1.5's outcome plus the one boundary B label.

    The approved P0 and its digest travel unchanged. Off Linux the beta
    notice and report link are always present; on Linux there is no notice.
    ``blockers`` names, for ``not_applicable``, the plan-derived reasons.
    """
    envelope = dict(outcome) if outcome is not None else {}
    if blockers:
        envelope["blockers"] = list(blockers)
    if outcome is not None:
        plan = outcome.get("approved_plan")
        envelope["boundary"] = label
    publication = (outcome or {}).get("publication") or {}
    barrier = ((outcome or {}).get("restart") or {}).get("barrier") or {}
    if status == "refused":
        step = _REFUSAL_STEPS.get(reason) or _enrollment_step(reason)
    elif status == "restart_required" and barrier.get("prior_process") is None:
        step = _STEPS["restart_unwitnessed"]  # an unknown prior process can never be shown replaced
    else:
        step = _STEPS.get(status) or (outcome or {}).get("next_step")
    envelope.update({
        "schema": OUTCOME_SCHEMA, "status": status, "reason": reason,
        "approved_digest": plan.get("digest") if isinstance(plan, dict) else None,
        "plan": plan, "published": publication.get("state") == "observed",
        "platform": label, "notice": label["notice"], "request_id": request_id, "next_step": step})
    return envelope


def _enrollment_step(reason: str | None) -> str:
    from .requirements_enrollment import REFUSAL_STEPS

    return REFUSAL_STEPS.get(reason) or (
        "Nothing further was written. Preview the plan again and approve its current digest; "
        "effects listed as done remain on the target.")


def apply_main(args, *, build=None, output=None, errors=None, platform: str | None = None) -> int:
    """Handler for ``generate requirements FILE --entry NAME --apply DIGEST``.

    ``--resume`` and ``--inspect`` route the same digest to the runner's
    resume and inspect. The beta notice goes to stderr before any work, and
    the outcome envelope (with the same notice) to stdout, on every outcome.
    Exit 0 only for ``complete`` and ``inspected``.
    """
    import sys

    output = sys.stdout if output is None else output
    errors = sys.stderr if errors is None else errors
    label = dict(apply_platform(platform))
    if label["notice"]:
        print(label["notice"], file=errors, flush=True)
    bound = None
    try:
        requested = getattr(args, "apply", None)
        if not isinstance(requested, str) or not _SHA.fullmatch(requested):
            raise ApplyRefused("confirmation_required")
        bound = (build or _production_build)(args)
        outcome = bound.run()
        envelope = command_envelope(status=outcome["status"], reason=outcome.get("reason"), label=label,
                                    outcome=outcome, request_id=bound.request_id)
    except RecordRefused as exc:
        envelope = command_envelope(status="refused", reason=exc.code, label=label,
                                    outcome=getattr(exc, "outcome", None),
                                    plan=getattr(exc, "plan", None) if bound is None else bound.plan,
                                    request_id=None if bound is None else bound.request_id,
                                    blockers=getattr(exc, "blockers", None))
    print(json.dumps(envelope, indent=2, sort_keys=True), file=output)
    return 0 if envelope["status"] in ("complete", "inspected") else 2


__all__ = ["BoundApply", "ComposedApplyIO", "EffectProjection", "EntryPublisher", "ExactActionWriters",
           "LiveTarget",
           "ModelFetchWriter", "NONBLOCKING_GAPS", "NodeRestoreWriter", "OperationCustody",
           "P56Authority", "RS15_SEAMS", "RestartWitness", "UnprovenRestartWitness", "action_writers",
           "apply_main", "command_envelope", "describe_seams", "production_bindings", "restart_observer",
           "rs15_custody"]

"""WS-3: bind exact-plan apply to the writers and P56 admission Agent has.

``requirements_apply.apply_requirements`` owns ordering, the journal shape,
rechecks and refusals. This module implements its ``ApplyIO`` protocol from
code that already exists, without a second policy loop:

- a ``download_model`` action uses the writer under
  ``asset_gaps.apply_attached_model_download`` (``_fetch_into_folder``: staged
  in the destination folder, size and SHA-256 verified, published without
  replacing any file, interrupted bytes kept as a private resume part), and is
  verified by reading the published bytes (``_verify_confirmed_present``);
- a ``restore_node`` action uses the installer under
  ``asset_alignment._align_selected`` (``_install_pack``: VibeComfy
  ``restore_pack`` in the selected target's own interpreter; ``install.py``
  never runs), only on Astrid's managed target, and is verified with
  ``_pack_state``. A newly installed node pack stops at ``restart_needed``;
- node code admission is P56 ``authorize_nodes(..., persist=False)``: an exact
  displayed ``code=``, the selected saved entry's sidecar or a shipped review.
  ``user_env`` never authorizes code. A reusable-grant route stays fail-closed
  until the P35/TR-1 grant seam exists.

The RS1.5 seams listed in ``RS15_SEAMS`` are injected: operation custody (the
admission record and journal), the effect projection that explains a fresh
plan after verified effects, the entry publisher that writes the action
record and lock into the selected entry, and the same-target restart witness.
RS1.5 is implemented in parallel; this module supplies no production
implementation for them and refuses rather than inventing one.

Paths go through ``pathlib`` only; nothing here depends on POSIX permissions,
symlink creation or a platform-specific lock. Boundary B labelling is applied
by ``apply_requirements`` on every platform; nothing here switches apply off.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import shutil
import time
from collections.abc import Callable
from contextlib import AbstractContextManager
from pathlib import Path
from typing import Protocol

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
    apply_envelope,
    apply_platform,
    apply_requirements,
)

# Disclosed producer gaps that do not block apply on their own: node code
# approval is decided by P56 admission, and install-time dependency
# resolution is the accepted D12 disclosure. Every other gap blocks.
NONBLOCKING_GAPS = frozenset({"node_code_unapproved", "package_observation_unknown",
                              "package_resolution_unknown", "dependency_tree_incomplete"})

RS15_SEAMS = (
    {"seam": "OperationCustody", "contract": "RS1.5 65b5deba §3, §3.3, §11.2-§11.6",
     "used_for": "ApplyIO.load_journal and ApplyIO.checkpoint: immutable admission A0 and the "
                 "append-only journal J in the issuer's trusted home"},
    {"seam": "EffectProjection", "contract": "RS1.5 65b5deba §3.3, §4.2 transition table",
     "used_for": "ApplyIO.reconcile: explain every difference between P0 and a fresh Pt from "
                 "independently verified receipts"},
    {"seam": "EntryPublisher", "contract": "RS1.5 65b5deba §7, §11.7-§11.8; F5",
     "used_for": "ApplyIO.stage, finalize_stage, verify_stage, publish and verify_publication: "
                 "the action record, P56 sidecar and lock staged with the bundle and selected once"},
    {"seam": "RestartWitness", "contract": "RS1.5 65b5deba §5 restart gate, §9 F4 row",
     "used_for": "the prior live instance in a restart boundary and ApplyIO.restart_ready"},
    {"seam": "PlanObserver", "contract": "RS1.5 65b5deba §2, §4.1 step 1, §4.2 step 4",
     "used_for": "ApplyIO.observe: the same public producer and options as the WS-9 preview, "
                 "the selected entry and the required grant bindings"},
)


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
    response are not evidence.
    """

    def instance(self, target: dict) -> dict | None:
        return None

    def ready(self, boundary: dict) -> bool:
        return False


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
        """The selected managed target's existing install lock.

        The attached fetch-models route has no Astrid target lock today; the
        same no-lock behaviour is kept for a model-only plan on a person's
        ComfyUI, where no node writer is offered.
        """
        if _managed(snapshot.plan["target"]) and self.managed_target is not None:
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
        from .asset_gaps import (
            DOWNLOAD_MARGIN_BYTES,
            _fetch_into_folder,
            _hard_links_supported,
            _verify_confirmed_present,
            download_peak_bytes,
        )

        item = self._model_item(snapshot.plan, action.requirement)
        folder, final = Path(item["folder"]), Path(item["folder"]) / item["file"]
        root = Path(snapshot.plan["target"]["models_root"])
        before_write()
        try:
            if os.path.lexists(final):
                raise ActionFailed  # never replaced; the person's file stays as it is
            if not folder.is_dir():
                if not _managed(snapshot.plan["target"]):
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
            observed = _verify_confirmed_present(item)
        except ApplyRefused:
            raise
        except Exception:  # noqa: BLE001 - the coordinator records a fixed failure code
            raise ActionFailed from None
        return ActionResult(_json(self._receipt(action, observed["sha256"], observed["bytes"])))

    @staticmethod
    def _receipt(action: Action, sha256: str, size: int) -> dict:
        return {"action": _load(action.reference_json), "kind": "download_model",
                "destination": action.requirement["destination"],
                "requirement_sha256": _sha256_text(action.requirement_json),
                "sha256": sha256, "size_bytes": size}

    # -- node packs ------------------------------------------------------------

    def _pack(self, action: Action, records: list) -> dict:
        from .node_approvals import approval_record, reviewed_approvals

        requirement = action.requirement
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
        from . import asset_alignment

        target = snapshot.plan["target"]
        managed = self.managed_target
        if not _managed(target) or managed is None or not self._managed_binding_matches(target):
            raise ApplyRefused("node_writer_unavailable")
        destination = Path(action.requirement["destination"])
        if destination != Path(managed.custom_nodes_root) / destination.name:
            raise ApplyRefused("target_changed")
        state = self.pack_state or asset_alignment._pack_state
        prior = self.restart_witness.instance(target)
        authority = before_write()
        pack = self._pack(action, _load(authority.records_json))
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
        receipt = {"action": _load(action.reference_json), "kind": "restore_node",
                   "destination": str(destination),
                   "requirement_sha256": _sha256_text(action.requirement_json),
                   "repo": pack["repository"], "commit": pack["revision"],
                   "recipe_sha256": action.requirement.get("recipe_sha256"), "state": "verified"}
        boundary = {"target": target, "prior_instance": prior, "action": _load(action.reference_json)}
        return ActionResult(_json(receipt), _json(boundary))

    # -- ApplyIO action methods -------------------------------------------------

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


class P56Authority:
    """Current P56 admission for one snapshot; it never persists approval."""

    def __init__(self, *, entry: dict | None = None, retry_argv=("astrid", "generate", "requirements")):
        self.entry = entry
        self.retry_argv = list(retry_argv)

    def authorize(self, snapshot: ApprovedSnapshot, observation: Observation,
                  consent: tuple[str, ...]) -> Authority:
        from .node_approvals import authorize_nodes
        from .preflight import GenerationReadinessError

        plan, grant = snapshot.plan, snapshot.binding["grant"]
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
    """``ApplyIO`` from the composed writers, P56 admission and RS1.5 seams."""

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


def rs15_custody() -> OperationCustody:
    """The RS1.5 issuer/receiver binding point; unbound until RS1.5 merges.

    Until then there is no trusted operation home, so apply refuses before any
    read of progress or any write, on every platform alike (never a platform
    switch-off). A JSON file or app-state key is not a substitute.
    """
    raise ApplyRefused("custody_unavailable")


def describe_seams() -> str:
    return json.dumps(RS15_SEAMS, indent=2, sort_keys=True)


def _production_build(args):
    """Read-only admission for one CLI invocation, then the RS1.5 binding.

    In order, with no write: recompute the public plan exactly as the preview
    does (same producer, options and consent retry) and require the requested
    digest; refuse a bare or stale code; admit node code through P56 (code
    outside the catalog or baked pins needs ``--consent code=CODE``). Only
    then bind RS1.5 custody, which refuses ``custody_unavailable`` until RS1.5
    merges. Plan applicability, pins and target checks run under custody in
    ``apply_requirements``.
    """
    from . import requirements

    source, value, valid, plan_digest = requirements.apply_snapshot(args)
    if value["digest"] != args.apply:
        raise ApplyRefused("plan_changed")
    snapshot = ApprovedSnapshot.capture(
        value, source=str(source), plan_digest=plan_digest, grant=None,
        # Which saved entry receives the action record is the RS1.5
        # publisher's binding; a FILE apply names none yet.
        selected_entry={"entry": None, "binding": "rs1.5_publisher"})
    try:
        if not valid:
            raise ApplyRefused("needs_code_consent")
        consent = tuple(getattr(args, "consent", ()) or ())
        authority = P56Authority(retry_argv=("astrid", "generate", "requirements", str(source)))
        if authority.authorize(snapshot, None, consent).allowed is not True:
            raise ApplyRefused("not_authorized")
        rs15_custody()
        raise ApplyRefused("custody_unavailable")  # pragma: no cover - rs15_custody raises
    except ApplyRefused as exc:
        exc.snapshot = snapshot
        raise


def apply_main(args, *, build=None, output=None, errors=None, platform: str | None = None) -> int:
    """Handler for ``generate requirements FILE --apply DIGEST [--consent code=...]``.

    The beta notice goes to stderr before any work, and the outcome envelope
    (with the same notice) to stdout, on every outcome. Exit 0 only when the
    outcome is ``ready``.
    """
    import sys

    output = sys.stdout if output is None else output
    errors = sys.stderr if errors is None else errors
    label = apply_platform(platform)
    if label.notice:
        print(label.notice, file=errors, flush=True)
    snapshot = None
    try:
        requested = getattr(args, "apply", None)
        if not isinstance(requested, str) or not _SHA.fullmatch(requested):
            raise ApplyRefused("confirmation_required")
        snapshot, io, plan_digest = (build or _production_build)(args)
        result = apply_requirements(snapshot, requested_digest=requested, plan_digest=plan_digest,
                                    io=io, consent=tuple(getattr(args, "consent", ()) or ()),
                                    platform=platform)
        envelope = apply_envelope(result)
    except ApplyRefused as exc:
        exc.platform = exc.platform or label
        envelope = apply_envelope(exc, snapshot=snapshot or getattr(exc, "snapshot", None))
    print(json.dumps(envelope, indent=2, sort_keys=True), file=output)
    return 0 if envelope["status"] == "ready" else 2


__all__ = ["ComposedApplyIO", "EffectProjection", "EntryPublisher", "ExactActionWriters",
           "NONBLOCKING_GAPS", "OperationCustody", "P56Authority", "RS15_SEAMS", "RestartWitness",
           "UnprovenRestartWitness", "apply_main", "describe_seams", "rs15_custody"]

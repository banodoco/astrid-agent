"""F4 selected-model identity and read-only observation shared by align ingress.

Both alignment entry points use the target selected by the existing authority.
The managed worker revalidates the action against its admitted workflow.
The exact-plan coordinator must revalidate the selected binding at mutation.
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

from .engine_contracts import IntegrityError, ModelLockValidationError, ModelSpec
from .model_downloader import _digest, _root_and_destination, _safe_relative, _validate_model


@dataclass(frozen=True)
class SelectedTarget:
    root: str
    models_root: str
    custom_nodes_root: str
    interpreter: str
    endpoint: str
    models_lock_sha256: str
    receipt_sha256: str | None
    placement_class: str = "local"

    @classmethod
    def from_managed(cls, target: Any, *, placement_class: str = "local") -> SelectedTarget:
        return cls(str(target.root), str(target.models_root), str(target.custom_nodes_root),
                   target.python, target.url, target.models_lock_sha256, target.receipt_sha256,
                   placement_class)


@dataclass(frozen=True)
class ModelAction:
    target: SelectedTarget
    destination: str
    source_url: str | None
    bytes: int | None
    sha256: str | None
    policy: str = "locked_sha256"


@dataclass(frozen=True)
class ModelObservation:
    action: ModelAction
    path: Path
    status: str


def locked_action(target: SelectedTarget, model: ModelSpec) -> ModelAction:
    from vibecomfy.model_assets import _strip_download_true

    relative, source = _validate_model(model)
    return ModelAction(target, relative.as_posix(), _strip_download_true(source), model.bytes, model.sha256)


def engine_action(target: SelectedTarget, row: dict[str, Any], *, allow_observed=False) -> ModelAction:
    if "target_path" in row:
        raise IntegrityError("Selected custom-node destination is not bound to the model target")
    # Preserve the selected manifest's exact destination; do not derive it
    # from the URL or let a configured default override the selected root.
    name, folder = row["name"], row.get("subdir") or ""
    if not isinstance(name, str) or not name or not isinstance(folder, str):
        raise ModelLockValidationError("model destination must be a nonempty relative path")
    destination = (folder + "/" + name) if folder else name
    relative = _safe_relative(destination)
    digest = row.get("sha256")
    size = row.get("size")
    if allow_observed and digest in (None, ""):
        from urllib.parse import urlsplit

        from vibecomfy.model_assets import _strip_download_true

        source = row.get("url")
        if not isinstance(source, str):
            raise ModelLockValidationError("Selected URL-only model has no bound source")
        parsed = urlsplit(source)
        if (parsed.scheme != "https" or not parsed.hostname or parsed.username is not None
                or parsed.password is not None or parsed.fragment):
            raise ModelLockValidationError("model URL must be credential-free HTTPS")
        if size is not None and (type(size) is not int or size <= 0):
            raise ModelLockValidationError("model byte count must be a positive integer")
        return ModelAction(target, relative.as_posix(), _strip_download_true(source), size, None, "observed_url")
    if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest.removeprefix("sha256:")):
        raise ModelLockValidationError("model SHA-256 must be 64 lowercase hexadecimal characters")
    digest = digest.removeprefix("sha256:")
    if type(size) is not int or size <= 0:
        raise ModelLockValidationError("model byte count must be a positive integer")
    source = row.get("url")
    if source is None or source == "":
        # A digest-only declaration can establish existing bytes, but gives
        # no authority to infer a fetch source. Keep absence in the binding.
        return ModelAction(target, relative.as_posix(), None, size, digest)
    return locked_action(target, ModelSpec(name=name, repository=None, revision=None,
        path=None, url=source, destination=relative.as_posix(), bytes=size, sha256=digest))


def canonical_actions(actions: Iterable[ModelAction]) -> tuple[ModelAction, ...]:
    by_destination: dict[str, ModelAction] = {}
    for action in actions:
        previous = by_destination.setdefault(action.destination, action)
        if previous != action:
            raise IntegrityError("Conflicting selected model actions for " + action.destination)
    return tuple(by_destination[key] for key in sorted(by_destination))


def cli_actions(target: SelectedTarget, manifests: Iterable[dict[str, Any]]) -> tuple[ModelAction, ...]:
    return canonical_actions(locked_action(target, model)
        for manifest in manifests for mode in manifest["modes"] for model in mode["models"])


def workflow_sources(workflow):
    """Retain the fetcher's effective revision without changing the portable manifest."""
    from vibecomfy.fetch import _effective_fetch_url
    from vibecomfy.model_assets import _strip_download_true

    sources = {}
    for entry in workflow.metadata.get("model_assets", ()):
        key = (entry.get("subdir") or "", entry["name"])
        raw = entry.get("url")
        revision = entry.get("hf_revision") or entry.get("revision")
        effective = _effective_fetch_url(_strip_download_true(raw), revision) if raw else None
        # The portable manifest has no custom-node destination authority.
        # Retain this fact until selected-action validation, rather than
        # silently translating a custom-node path to subdir/name.
        identity = (raw, effective, "target_path" in entry)
        if sources.setdefault(key, identity) != identity:
            raise IntegrityError("Conflicting selected model declarations")
    return sources


def engine_actions(target: SelectedTarget, manifest: dict[str, Any], sources=None, *, allow_observed=False) -> tuple[ModelAction, ...]:
    if manifest.get("models_root") != target.models_root:
        raise IntegrityError("Selected target model destination root changed")
    actions = []
    for row in manifest.get("models", []):
        if sources is not None:
            identity = sources.get((row.get("subdir") or "", row["name"]))
            if identity is None or identity[0] != row.get("url"):
                raise IntegrityError("Selected target, model source or destination changed")
            if len(identity) > 2 and identity[2]:
                raise IntegrityError("Selected custom-node destination is not bound to the model target")
            row = {**row, "url": identity[1]}
        actions.append(engine_action(target, row, allow_observed=allow_observed))
    return canonical_actions(actions)


def require_same_actions(expected: tuple[ModelAction, ...], current: tuple[ModelAction, ...]) -> None:
    if expected != current:
        raise IntegrityError("Selected target, model source or destination changed")


def require_current_target(target: SelectedTarget) -> None:
    # The existing managed receipt is the target authority, not a workflow-
    # supplied field. Receiptless targets are supported by explicit injected
    # callers only; the installed-target selector always supplies the hash.
    if target.receipt_sha256 is not None:
        from .asset_alignment import _safe_path

        root = Path(target.root)
        receipt = _safe_path(root, root / ".astrid-engine/install.json")
        if not receipt.is_file() or hashlib.sha256(receipt.read_bytes()).hexdigest() != target.receipt_sha256:
            raise IntegrityError("Selected target receipt changed")


def observed_receipt(action: ModelAction):
    """Report a current resolution receipt, not a publisher-supplied digest."""
    import json

    from vibecomfy import fetch

    from .asset_alignment import _safe_path

    root, path = _root_and_destination(action.target.models_root, _safe_relative(action.destination))
    _safe_path(root, path)
    if not path.is_file():
        return None
    receipt_path = _safe_path(root, fetch._verification_receipt_path(path, root=root))
    try:
        witness = json.loads(receipt_path.read_text(encoding="utf-8"))
        if (not isinstance(witness, dict) or witness.get("fetch_url") != action.source_url
                or witness.get("stat") != fetch._model_stat_fingerprint(path)
                or not re.fullmatch(r"[0-9a-f]{64}", witness.get("observed_sha256") or "")
                or action.bytes not in (None, witness.get("size_bytes"))):
            return None
        entry = {"name": path.name, "subdir": path.parent.relative_to(root).as_posix(),
                 "url": witness["requested_url"], "hf_revision": witness.get("hf_revision")}
        return fetch.read_resolution_receipt(entry, root=root)
    except (OSError, ValueError, TypeError, KeyError):
        return None


def observe_action(action: ModelAction, *, deadline: float, observer=None) -> ModelObservation:
    from .asset_alignment import _safe_path

    root, path = _root_and_destination(action.target.models_root, _safe_relative(action.destination))
    _safe_path(root, path)
    if action.policy == "observed_url":
        if not path.exists():
            return ModelObservation(action, path, "missing")
        return ModelObservation(action, path, "observed" if observed_receipt(action) else "mismatch")
    if observer is not None:
        # Managed preparation owns its deadline, cancellation and configured
        # model-verification policy (including any verified unchanged receipt).
        fact = observer(str(path), str(root), action.sha256)
        if not fact.exists:
            return ModelObservation(action, path, "missing")
        if not fact.regular or fact.symlink:
            return ModelObservation(action, path, "mismatch")
        size, digest = fact.bytes, fact.sha256
    else:
        if not path.exists():
            return ModelObservation(action, path, "missing")
        size, digest = _digest(path, deadline=deadline)
    return ModelObservation(action, path,
        "verified" if (size, digest) == (action.bytes, action.sha256) else "mismatch")

@dataclass(frozen=True)
class SelectedModels:
    target: SelectedTarget
    actions: tuple[ModelAction, ...]
    missing: frozenset[str]
    allow_observed: bool = False

    @classmethod
    def inspect(cls, target, manifest, mode, sources, deadline, observer, *, allow_observed=False):
        import time

        require_current_target(target)
        if manifest.get("models_root") != target.models_root:
            raise IntegrityError("Selected target model destination root changed")
        if mode == "trust":
            return cls(target, (), frozenset())
        actions = engine_actions(target, manifest, sources, allow_observed=allow_observed)
        missing = set()
        if deadline is None:
            deadline = time.monotonic() + 3600
        for action in actions:
            status = observe_action(action, deadline=deadline, observer=observer).status
            if status == "mismatch":
                if action.policy == "observed_url":
                    raise IntegrityError("Existing URL-only model has no matching observed receipt: " + action.destination)
                raise IntegrityError("managed model bytes differ from the declared digest: "
                                     + Path(action.destination).name)
            if status == "missing":
                missing.add(action.destination)
        return cls(target, actions, frozenset(missing), allow_observed)

    def revalidate(self, target, placement, manifest, sources):
        current = SelectedTarget.from_managed(target, placement_class=placement)
        require_current_target(self.target)
        if current != self.target:
            raise IntegrityError("Selected target, model source or destination changed")
        require_same_actions(self.actions, engine_actions(current, manifest, sources, allow_observed=self.allow_observed))

    def fetch_missing(self, transport):
        if not callable(transport):
            raise IntegrityError("Selected model fetch has no bound target transport")
        transport(tuple(action for action in self.actions if action.destination in self.missing))


    def report_observed(self, result, *, require_all=False):
        rows = [action for action in self.actions if action.policy == "observed_url"]
        if not rows:
            return
        result["verified"] = False
        receipts = {}
        for action in rows:
            receipt = observed_receipt(action)
            if receipt is None:
                if require_all:
                    raise IntegrityError("Selected URL-only model has no matching observed receipt: " + action.destination)
                continue
            receipts[action.destination] = {"observed_sha256": receipt["observed_sha256"],
                                            "size_bytes": receipt["size_bytes"]}
        result["observed_receipts"] = receipts

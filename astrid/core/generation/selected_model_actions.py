"""F4 selected-model identity and read-only observation shared by align ingress.

The descriptor is supplied by the existing target authority. This module does
not choose a placement, grant consent, compute a public P90 digest, or write.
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
    bytes: int
    sha256: str
    policy: str = "locked_sha256"


@dataclass(frozen=True)
class ModelObservation:
    action: ModelAction
    path: Path
    status: str


def locked_action(target: SelectedTarget, model: ModelSpec) -> ModelAction:
    relative, source = _validate_model(model)
    return ModelAction(target, relative.as_posix(), source, model.bytes, model.sha256)


def engine_action(target: SelectedTarget, row: dict[str, Any]) -> ModelAction:
    # Preserve the selected manifest's exact destination; do not derive it
    # from the URL or let a configured default override the selected root.
    name, folder = row["name"], row.get("subdir") or ""
    if not isinstance(name, str) or not name or not isinstance(folder, str):
        raise ModelLockValidationError("model destination must be a nonempty relative path")
    destination = (folder + "/" + name) if folder else name
    relative = _safe_relative(destination)
    digest = row.get("sha256")
    size = row.get("size")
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


def engine_actions(target: SelectedTarget, manifest: dict[str, Any]) -> tuple[ModelAction, ...]:
    if manifest.get("models_root") != target.models_root:
        raise IntegrityError("Selected target model destination root changed")
    return canonical_actions(engine_action(target, row) for row in manifest.get("models", []))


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


def observe_action(action: ModelAction, *, deadline: float, observer=None) -> ModelObservation:
    from .asset_alignment import _safe_path

    root, path = _root_and_destination(action.target.models_root, _safe_relative(action.destination))
    _safe_path(root, path)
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

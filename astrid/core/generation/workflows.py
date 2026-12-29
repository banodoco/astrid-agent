"""The ``vibecomfy.workflows`` contribution contract.

A contribution declares a ready root, a list of VibeComfy thin entries, and optionally
``build: file.py:fn`` and ``after_outputs: file.py:fn``. This module only reads that data and
hands the hooks to the engine; it never calls them. The comfyui engine's run site is the
one place that does (``comfyui_engine.ComfyUIEngine.prepare`` and ``.finish``). The optional
``inspect_inputs`` hook is called by the controller before preparing a job. An optional
``capabilities`` hook returns a mapping for entry description using injected engine facts.

``after_outputs`` is not VibeComfy's template finalize (templates.py:1381). It runs once, on
the machine that executed the job, after execute and before copy-back.
"""
from __future__ import annotations

import hashlib
import json
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

POINT = "vibecomfy.workflows"
HOOKS = ("build", "after_outputs")
CONTROLLER_HOOKS = ("inspect_inputs", "capabilities")
ASTRID_ENTRY_FIELDS = frozenset({"default_for", "inputs", "default_mode"})


@dataclass(frozen=True)
class InputRequirements:
    """Ordered project media handles, their destination file map, and receipt port."""

    handle_ids: tuple[str, ...] = ()
    file_map_port: str | None = None
    lineage_port: str | None = None


@dataclass(frozen=True)
class RemoteBuildTransport:
    """Entry inputs, a managed source, and idempotency fields for a worker.

    The descriptor must match one returned by the current build's successful
    controller publication callback.
    """

    inputs: Mapping[str, Any]
    descriptor: Mapping[str, Any]
    idempotency: Mapping[str, Any]


@dataclass(frozen=True)
class BuildTransport:
    """Preparation metadata consumed by the controller after building the workflow."""

    lineage: Mapping[str, Any] | None = None
    preflight_source_video: bool = True
    remote: RemoteBuildTransport | None = None
    build_commitment: Mapping[str, Any] | None = None


@dataclass(frozen=True)
class HookResult:
    """An after_outputs result with optional, explicitly opted-in producer evidence.

    ``build_commitments`` carries the per-output build commitments an admitted build
    produced; the host binds them to the settled outputs.
    """

    outputs: tuple[Any, ...]
    evidence: Mapping[str, Any] | None = None
    build_commitments: Mapping[str, Any] | None = None


def settle_hook_result(raw: Any) -> HookResult:
    """Normalize an engine ``finish`` return into one ``HookResult``, once.

    The public ``HookResult`` passes through validated. A v1 result — an iterable of paths,
    optionally carrying ``producer_evidence`` and ``build_commitments`` attributes — is
    converted. Anything else fails closed so the host never reads attributes by guess.
    """
    if isinstance(raw, HookResult):
        outputs, evidence, commitments = raw.outputs, raw.evidence, raw.build_commitments
    elif isinstance(raw, (list, tuple)):
        outputs = raw
        evidence = getattr(raw, "producer_evidence", None)
        commitments = getattr(raw, "build_commitments", None)
    else:
        raise ValueError("after_outputs must return a HookResult or a list of output paths")
    if not isinstance(outputs, (list, tuple)) or not all(
            isinstance(item, (str, Path)) for item in outputs):
        raise ValueError("after_outputs outputs must be a sequence of file paths")
    if evidence is not None and not isinstance(evidence, Mapping):
        raise ValueError("after_outputs evidence must be a mapping")
    if commitments is not None and not isinstance(commitments, Mapping):
        raise ValueError("after_outputs build commitments must be a mapping")
    return HookResult(outputs=tuple(outputs), evidence=evidence, build_commitments=commitments)


def seal_hook_evidence(value: Mapping[str, Any], *, capability: str, max_bytes: int,
                       authority: Mapping[str, Any]) -> dict[str, Any]:
    """Canonicalize bounded JSON evidence; its enclosing managed result authenticates custody."""
    if (not isinstance(value, Mapping) or not isinstance(authority, Mapping)
            or not isinstance(capability, str) or not capability
            or type(max_bytes) is not int or not 1 <= max_bytes <= 262144):
        raise ValueError("workflow producer evidence contract is invalid")
    try:
        data = json.dumps({"authority": authority, "value": value}, sort_keys=True,
                          separators=(",", ":"), ensure_ascii=False,
                          allow_nan=False).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise ValueError("workflow producer evidence must be finite JSON") from exc
    if len(data) > max_bytes:
        raise ValueError(f"workflow producer evidence exceeds its {max_bytes}-byte limit")
    return {"schema": "astrid.workflow-hook-evidence.v1", "capability": capability,
            "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest(),
            "authority": dict(authority), "value": json.loads(data)["value"]}


def validate_hook_evidence(value: Any, *, capability: str, max_bytes: int,
                           authority: Mapping[str, Any]) -> dict[str, Any]:
    """Fail closed on altered, oversized, or wrongly opted-in producer evidence."""
    if not isinstance(value, Mapping) or value.get("schema") != "astrid.workflow-hook-evidence.v1":
        raise ValueError("workflow producer evidence is missing or has an unsupported schema")
    if value.get("capability") != capability:
        raise ValueError("workflow producer evidence capability differs from the entry opt-in")
    if value.get("authority") != dict(authority):
        raise ValueError("workflow producer evidence authority differs from the settled result")
    sealed = seal_hook_evidence(value.get("value"), capability=capability, max_bytes=max_bytes,
                                authority=authority)
    if (value.get("bytes") != sealed["bytes"] or value.get("sha256") != sealed["sha256"]):
        raise ValueError("workflow producer evidence digest or byte count is invalid")
    return sealed


def build_transport(result: Mapping[str, Any]) -> BuildTransport:
    """Read optional transport metadata and reject invalid hook results."""
    transport = result.get("transport")
    if transport is None:
        return BuildTransport()
    if (not isinstance(transport, BuildTransport)
            or type(transport.preflight_source_video) is not bool
            or transport.lineage is not None and not _string_keyed(transport.lineage)):
        raise ValueError("workflow build returned invalid transport metadata")
    remote = transport.remote
    if remote is not None and (
        not isinstance(remote, RemoteBuildTransport)
        or not all(_string_keyed(value) for value in (remote.inputs, remote.descriptor, remote.idempotency))
    ):
        raise ValueError("workflow build returned invalid remote transport metadata")
    if remote is not None:
        from astrid.core.execution.managed_inputs import managed_file_digest

        try:
            digest = managed_file_digest(remote.descriptor, "source_video")
        except ValueError as exc:
            raise ValueError("workflow build returned invalid remote transport source descriptor") from exc
        if "sha256" in remote.descriptor and remote.descriptor["sha256"] != digest.removeprefix("sha256:"):
            raise ValueError("workflow build returned inconsistent remote transport source digests")
    if transport.build_commitment is not None:
        from astrid.core.execution.build_commitment import validate_proposal
        from astrid.core.execution.host_errors import HostError

        try:
            validate_proposal(transport.build_commitment)
        except HostError as exc:
            raise ValueError("workflow build returned invalid build commitment") from exc
    return transport


def _string_keyed(value: Any) -> bool:
    return isinstance(value, Mapping) and all(isinstance(key, str) and key for key in value)


def contributions(registry: Any) -> list[Any]:
    return list(registry.contributions(POINT))


def ready_root(contribution: Any) -> Path:
    """The contribution's ready root, resolved against its manifest folder and kept inside its pack."""
    from astrid.core.extensions.refs import resolve_in_pack
    pack_root = _pack_root(contribution)
    return resolve_in_pack(contribution.fields["ready_root"], base_dir=contribution.path.parent,
                           pack_root=pack_root, what="ready_root")


def entries(contribution: Any, *, with_inputs: bool = False) -> list[dict[str, Any]]:
    """The thin entries, in VibeComfy's shape, with ``bundle`` made absolute against the ready root.

    ``with_inputs`` keeps the entry's declared ``inputs``, which are Astrid's and not VibeComfy's.
    """
    root = ready_root(contribution)
    rows = []
    for raw in contribution.fields.get("entries", []):
        # default_for (slot defaults) and inputs (the entry's declared interface) are Astrid's, not
        # part of VibeComfy's thin entry, whose validator (vibecomfy/entries.py) takes exactly
        # id, kind, modes, bundle, needs, binds and defaults.
        row = {"needs": [], "binds": {}, "defaults": {},
               **{k: v for k, v in raw.items() if k not in ASTRID_ENTRY_FIELDS},
               **{k: raw[k] for k in ("inputs", "default_mode") if with_inputs and k in raw}}
        bundle = Path(row["bundle"])
        row["bundle"] = str(bundle if bundle.is_absolute() else (root / bundle).resolve())
        rows.append(row)
    return rows


# Content hashes of hook files already imported through ``hook`` (by resolved
# path). ``_import_ref`` caches modules in ``sys.modules`` under a name derived
# from the path alone, so a dependency rewritten at the same path would keep
# serving the stale module. Evicting on a hash change makes the next import
# reload the current revision; admission (``_require_current``) still runs first.
_HOOK_FILE_HASHES: dict[str, str] = {}


def _hook_file_digest(target: str) -> str | None:
    try:
        return hashlib.sha256(Path(target).read_bytes()).hexdigest()
    except OSError:
        return None


def _evict_stale_hook_module(ref: Any) -> None:
    if ref.kind != "file":
        return
    digest = _hook_file_digest(ref.target)
    if digest is None or _HOOK_FILE_HASHES.get(ref.target) == digest:
        return
    name = "_astrid_ext_" + hashlib.sha256(ref.target.encode("utf-8")).hexdigest()[:16]
    sys.modules.pop(name, None)


class _LazyHook:
    """A declared hook presented without importing it.

    Listing projects these; the real file is imported only when the hook is
    called (or its signature/attributes are inspected at call time), through
    ``hook`` — which re-admits the exact contribution revision first. So an
    unrelated pack whose import throws cannot break listing, and only
    selecting that pack fails.
    """

    def __init__(self, registry: Any, contribution: Any, name: str) -> None:
        self._registry = registry
        self._contribution = contribution
        self._name = name
        self.__name__ = name
        self.__qualname__ = name

    def _real(self) -> Callable[..., Any]:
        fn = hook(self._registry, self._contribution, self._name)
        assert fn is not None  # declared when this proxy was projected
        return fn

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        return self._real()(*args, **kwargs)

    def __getattr__(self, item: str) -> Any:
        if item in ("_registry", "_contribution", "_name"):
            raise AttributeError(item)
        return getattr(self._real(), item)

    @property
    def __signature__(self) -> Any:  # type: ignore[override]
        import inspect

        return inspect.signature(self._real())

    def __repr__(self) -> str:
        return f"<lazy workflow hook {self._name} of {self._contribution.id}>"


def hook(registry: Any, contribution: Any, name: str) -> Callable[..., Any] | None:
    """Import the named hook lazily, or None when the contribution declares none."""
    if name not in HOOKS + CONTROLLER_HOOKS:
        raise ValueError(f"unknown workflow hook {name!r}; expected one of {HOOKS + CONTROLLER_HOOKS}")
    from astrid.core.extensions.registry import ExtensionRegistry, _import_ref

    if registry is None:
        registry = ExtensionRegistry().load()
    contribution = registry._require_current(contribution)
    text = contribution.fields.get(name)
    if text is None:
        return None
    from astrid.core.extensions.refs import parse_ref
    ref = parse_ref(text, base_dir=contribution.path.parent, pack_root=_pack_root(contribution),
                    allow_module=False)
    _evict_stale_hook_module(ref)
    fn = _import_ref(ref)
    if ref.kind == "file":
        digest = _hook_file_digest(ref.target)
        if digest is not None:
            _HOOK_FILE_HASHES[ref.target] = digest
    return fn


def hooks(registry: Any, contribution: Any) -> dict[str, Callable[..., Any]]:
    return {name: fn for name in HOOKS if (fn := hook(registry, contribution, name)) is not None}


def register_ready_roots(registry: Any, plugin_api: Callable[[], Any]) -> list[Path]:
    """Register each contribution's ready root with VibeComfy's plugin API (extras.py:48)."""
    roots = []
    for contribution in contributions(registry):
        root = ready_root(contribution)
        plugin_api().register_ready_root(root)
        roots.append(root)
    return roots


def workflow_entries(registry: Any) -> list[dict[str, Any]]:
    """Every admitted contributed entry, projected without importing any hook.

    Rows carry lazy hook placeholders for the declared engine hooks; calling
    one imports that contribution's hook only (see ``_LazyHook``). This is the
    listing shape shared with the pack-relationship and public-capability
    projections: discoverable records, never admitted calls.
    """
    rows = []
    for contribution in contributions(registry):
        declared = {name: _LazyHook(registry, contribution, name)
                    for name in HOOKS if contribution.fields.get(name)}
        for row in entries(contribution, with_inputs=True):
            evidence = contribution.fields.get("producer_evidence")
            if evidence is not None and (
                not isinstance(evidence, Mapping)
                or set(evidence) != {"capability", "max_bytes"}
                or not isinstance(evidence.get("capability"), str)
                or not evidence.get("capability")
                or type(evidence.get("max_bytes")) is not int
                or not 1 <= evidence["max_bytes"] <= 262144
            ):
                raise ValueError("workflow producer_evidence opt-in is invalid")
            rows.append({**row, "source": "workflow-contribution", "contribution": contribution.id,
                         **({"hooks": declared} if declared else {}),
                         **({"producer_evidence": dict(evidence)} if evidence is not None else {})})
    return rows


def _pack_root(contribution: Any) -> Path:
    # <pack>/extensions/<point>/<key>.yaml
    return contribution.path.parent.parent.parent


def default_declarations(registry: Any) -> list[dict[str, Any]]:
    """Each entry's ``default_for`` slots as ``{pack, entry, kind, mode, priority}`` rows."""
    rows = []
    for contribution in contributions(registry):
        for raw in contribution.fields.get("entries", []):
            for slot in raw.get("default_for", []):
                rows.append({"pack": contribution.pack, "entry": raw["id"], "kind": slot["kind"],
                             "mode": slot["mode"], "priority": slot["priority"]})
    return rows

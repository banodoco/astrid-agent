"""Engine facts handed to a ``vibecomfy.workflows`` hook that asks for them.

A contribution's modules must not import Astrid (an AST test pins this for the audiovisual pack). What
they need from the engine side (the pinned ComfyUI commit, the model lock, model-root
binding, the managed-assets manifest, atomic JSON writes, the pre-run source checks)
arrives as one ``EngineFacts`` object: the engine passes it to a hook that declares an
``engine`` parameter, and the legacy ``actions/*/run.py`` shells install the same object.
"""
from __future__ import annotations

import os
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType, ModuleType
from typing import Any, Callable, Mapping

PLATFORM = "linux-x86_64-cu130"

# build_entry binds its registry only for the synchronous engine preparation call.
_BUILD_REGISTRY: ContextVar[Any] = ContextVar("engine_facts_build_registry", default=None)


@dataclass(frozen=True)
class EngineFacts:
    comfy_commit: Callable[[], str]
    locked_models: Callable[[], Mapping[str, Any]]
    bind_model_root: Callable[[Mapping[str, Any]], Any]
    build_asset_manifest: Callable[..., dict[str, Any]]
    read_archive: Callable[[Any], Any]
    write_json_atomic: Callable[[Any, Any], None]
    assert_no_unresolved_placeholders: Callable[[Any], None]
    measure_source_av: Callable[[Any], Mapping[str, Any]]
    astrid_error: Callable[[Exception], Any]
    run_logs: ModuleType
    custom_node_sources: Callable[[], Mapping[str, Any]] | None = None
    probe_media: Callable[[Any], Any] | None = None
    clip_media: Callable[..., Mapping[str, Any]] | None = None
    probe_streams: Callable[..., Any] | None = None
    fill_filter: Callable[..., Any] | None = None
    invocation_error: Callable[..., Exception] | None = None
    build_transport: Callable[..., Any] | None = None
    remote_build_transport: Callable[..., Any] | None = None
    extension_facts: Mapping[str, Mapping[str, Any]] = field(
        default_factory=lambda: MappingProxyType({}))
    extension_metadata: Mapping[str, Mapping[str, Any]] = field(
        default_factory=lambda: MappingProxyType({}))
    read_extension_member: Callable[..., bytes] | None = None


def _freeze_extension_metadata(value: Any) -> Any:
    """Detach nested manifest containers from the registry's parsed YAML."""
    if isinstance(value, Mapping):
        return MappingProxyType({key: _freeze_extension_metadata(item)
                                 for key, item in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(_freeze_extension_metadata(item) for item in value)
    return value


# Once-per-process cache of the admitted extension facts. ``registry.load()`` re-validates every
# extension manifest (~0.65 s per call), which the autouse engine-facts test fixture paid per test.
# The admission result only changes when a file under a registry root (or the group receipt beside
# it) changes, so it is keyed on a cheap stat marker of exactly those inputs.
_FACTS_CACHE: dict[Any, tuple[Any, Any]] = {}
_SKIP_WALK = frozenset({"__pycache__", ".git", "node_modules"})


def clear_extension_facts_cache() -> None:
    """Drop the cached admission result; the next call re-reads the registry and group receipts."""
    _FACTS_CACHE.clear()


def _stat_marker(path: Path, *, recursive: bool) -> tuple:
    out: list[Any] = []

    def walk(directory: str, deep: bool) -> None:
        try:
            entries = sorted(os.scandir(directory), key=lambda e: e.name)
        except OSError:
            out.append((directory, None))
            return
        for entry in entries:
            if entry.name in _SKIP_WALK:
                continue
            try:
                st = entry.stat(follow_symlinks=False)
                is_dir = entry.is_dir(follow_symlinks=False)
            except OSError:
                out.append((entry.path, None))
                continue
            out.append((entry.path, st.st_mtime_ns, st.st_size, st.st_ino))
            if deep and is_dir:
                walk(entry.path, True)

    walk(str(path), recursive)
    return tuple(out)


def _discovery_scope(registry: Any) -> tuple:
    """Name the pack inventory a registry reads, not only the roots it was handed.

    A root list only *scopes* discovery: two registries can be given the same roots and still
    read different packs, because the default walk above them also reads the user's personal
    collection, managed sources, the project root and ``ASTRID_PACKS_PATH``, while a
    deployment-scoped registry reads the built-in tree its worker image baked
    (:func:`astrid.core.extensions.registry.built_in_pack_registry`). Cache identity therefore
    has to name the discovery as well, or one admission result could be served for the other's
    inventory in the same process.
    """
    discover = getattr(registry, "_discover", None)
    roots = getattr(registry, "_roots_arg", None)
    return (f"{getattr(discover, '__module__', type(discover).__module__)}."
            f"{getattr(discover, '__qualname__', type(discover).__qualname__)}",
            None if roots is None
            else tuple((root.scope, str(root.path), root.origin) for root in roots))


def _facts_cache_key(registry: Any) -> Any:
    """A key naming the registry's inputs, or None when they cannot be named cheaply."""
    try:
        from astrid.core.extensions.scopes import find_project
        packs_path = os.environ.get("ASTRID_PACKS_PATH", "")
        from astrid.core.pack.personal import resolve_personal_packs_root
        disabled, problems = registry._disabled_now()
        parts: list[Any] = [str(registry._sdk_root), _discovery_scope(registry),
                            tuple(id(v) for _, v in sorted(vars(registry).items()) if callable(v)),
                            tuple(sorted(registry._runtime_failed)), str(Path.cwd()),
                            packs_path, os.environ.get("ASTRID_USER_PACKS", ""),
                            tuple(sorted(disabled)), tuple(repr(p) for p in problems)]
        personal = resolve_personal_packs_root()  # the personal collection discovery also scans
        if personal is not None:
            parts.append(_stat_marker(Path(personal), recursive=True))
            parts.append(_stat_marker(Path(personal).parent, recursive=False))
        for root in registry._current_roots():
            parts.append((root.scope, str(root.path), root.origin))
            parts.append(_stat_marker(root.path, recursive=True))
            if root.scope != "built-in":
                parts.append(_stat_marker(root.path.parent, recursive=False))  # group receipt, locks
        for extra in packs_path.split(os.pathsep):
            if extra:
                parts.append(_stat_marker(Path(extra), recursive=True))
                parts.append(_stat_marker(Path(extra).parent, recursive=False))
        project = find_project()
        if project is not None:
            parts.append(_stat_marker(project / ".astrid", recursive=False))
        return tuple(parts)
    except Exception:  # noqa: BLE001 - an unnameable state is simply not cached
        return None


def current_extension_facts(registry: Any, *, with_metadata: bool = False) -> (
        Mapping[str, Mapping[str, Any]]
        | tuple[Mapping[str, Mapping[str, Any]], Mapping[str, Mapping[str, Any]]]):
    """The admitted extension facts (see ``_compute_extension_facts``), loaded once per process state."""
    key = _facts_cache_key(registry)
    if key is not None and key in _FACTS_CACHE:
        facts, metadata = _FACTS_CACHE[key]
    else:
        facts, metadata = _compute_extension_facts(registry)
        if key is not None and _facts_cache_key(registry) == key:
            _FACTS_CACHE.clear()  # one live state per process
            _FACTS_CACHE[key] = (facts, metadata)
    return (facts, metadata) if with_metadata else facts


def _admitted_group_identity(root: Path, pack_id: str) -> dict[str, Any] | None:
    """Verify group custody under the caller's collection read lock."""
    import hashlib
    import re

    from astrid.core.pack.identity import pack_digest, read_pin
    from astrid.core.pack.transaction import read_group

    group = read_group(root.parent)
    path = group.paths.get(pack_id)
    admission = group.admissions.get(pack_id)
    if (not group.transaction_id or path is None or path.resolve() != root.resolve()
            or not isinstance(admission, Mapping) or admission.get("packId") != pack_id):
        return None
    revision = admission.get("committedRevision")
    transaction = admission.get("transactionId")
    if (type(revision) is not int or not 1 <= revision <= group.revision
            or not isinstance(transaction, str) or not re.fullmatch(r"[0-9a-f]{32}", transaction)
            or (revision == group.revision and transaction != group.transaction_id)):
        return None
    source_digest = pack_digest(root)
    if (source_digest != admission.get("sourceDigest")
            or read_pin(root / "PIN")["digest"] != source_digest):
        return None
    definitions = root / ".build" / "definitions.json"
    if (definitions.parent.is_symlink() or definitions.is_symlink()
            or not definitions.is_file()):
        return None
    definitions_digest = hashlib.sha256(definitions.read_bytes()).hexdigest()
    if definitions_digest != admission.get("definitionsDigest"):
        return None
    return {"sourceDigest": source_digest, "definitionsDigest": definitions_digest,
            "committedRevision": revision}


def _read_extension_member(registry: Any, point: str, identifier: str, identity: Mapping[str, Any],
                           digest: str, declaration_keys: tuple[str, ...]) -> bytes:
    """Read from the same registered contribution and committed group as the captured facts."""
    import stat

    from astrid.core.extensions.registry import ExtensionUnavailable, Shadowed
    from astrid.core.pack.transaction import group_read_lock

    try:
        contribution = registry.resolve(point, identifier)
        root = contribution.path.parents[2]
        with group_read_lock(root.parent):
            current = registry._require_current(contribution)
            if any(isinstance(problem, Shadowed) and problem.id == identifier and problem.point == point
                   for problem in registry.problems()):
                raise ValueError(f"{identifier}: ambiguous installed contribution")
            admitted = _admitted_group_identity(root, current.pack)
            if (admitted is None or admitted != identity or current.digest != digest
                    or current.scope == "built-in" or current.id != identifier):
                raise ValueError(f"{identifier}: selected contribution admission changed")
            member = current.fields
            for key in declaration_keys:
                if not isinstance(member, Mapping) or key not in member:
                    raise ValueError(f"{identifier}: selected member declaration is absent")
                member = member[key]
            if (not isinstance(member, str) or not member or "\\" in member or ":" in member
                    or "\x00" in member or any(part in ("", ".", "..") for part in member.split("/"))):
                raise ValueError(f"{identifier}: invalid admitted member name")
            path = root.joinpath(*member.split("/"))
            if path.resolve(strict=True) != root.resolve(strict=True).joinpath(*member.split("/")):
                raise ValueError(f"{identifier}: selected member is not a contained regular file")
            before = path.lstat()
            if not stat.S_ISREG(before.st_mode):
                raise ValueError(f"{identifier}: selected member is not a regular file")
            with path.open("rb") as stream:
                if not os.path.samestat(before, os.fstat(stream.fileno())):
                    raise ValueError(f"{identifier}: selected member changed")
                return stream.read()
    except (OSError, ExtensionUnavailable) as exc:
        raise ValueError(f"{identifier}: selected contribution member is unavailable") from exc


def _compute_extension_facts(registry: Any) -> tuple[Mapping[str, Mapping[str, Any]],
                                                    Mapping[str, Mapping[str, Any]]]:
    """Project only current registry contributions with matching committed group bytes.

    Listing, a sidecar digest and a PIN alone confer no admission. The existing
    group transaction is the authority for source and definition identity.
    Nothing here imports or runs contribution code. Facts label active rows
    stable and preserve experimental/deprecated status for consumer filtering.
    The optional paired metadata comes from the same admission pass.
    """
    from astrid.core.extensions.registry import ExtensionUnavailable
    from astrid.core.pack.canonical import validate_canonical_pack
    from astrid.core.pack.transaction import group_read_lock

    candidates: dict[Path, list[Any]] = {}
    registry.load()
    for point in registry.points():
        for contribution in registry.contributions(point.id, include_experimental=True):
            if contribution.scope != "built-in":
                candidates.setdefault(contribution.path.parents[2], []).append(contribution)

    result: dict[str, Mapping[str, Any]] = {}
    metadata: dict[str, Mapping[str, Any]] = {}
    for root, contributions in candidates.items():
        pack_id = contributions[0].pack
        try:
            with group_read_lock(root.parent):
                identity = _admitted_group_identity(root, pack_id)
                if identity is None:
                    continue

                current = []
                for contribution in contributions:
                    try:
                        current.append(registry._require_current(contribution))
                    except ExtensionUnavailable:
                        continue
                if not current:
                    continue

                pack = validate_canonical_pack(root, expected_pack_id=pack_id).definition
                # These are the pack's own admitted action ids; interpreting a
                # contribution's point-specific fields is its point owner's job.
                actions = tuple(sorted(f"{pack_id}.{key}" for key in pack.actions))
                action_outputs = {}
                for action_name, definition in pack.actions.items():
                    outputs = definition.get("outputs", ()) if isinstance(definition, Mapping) else ()
                    names = tuple(sorted(
                        name for output in outputs
                        if isinstance(output, Mapping)
                        and isinstance((name := output.get("name")), str) and name
                    ))
                    action_outputs[f"{pack_id}.{action_name}"] = names
                row = MappingProxyType({
                    "pack_id": pack_id,
                    "group_identity": MappingProxyType(identity),
                    "action_ids": actions,
                    "action_outputs": MappingProxyType(action_outputs),
                })
                for contribution in current:
                    status = "stable" if contribution.status == "active" else contribution.status
                    result[contribution.id] = MappingProxyType({**row, "status": status})
                    metadata[contribution.id] = _freeze_extension_metadata({
                        "point": contribution.point,
                        "api": contribution.api,
                        "version": contribution.version,
                        "digest": contribution.digest,
                        "fields": contribution.fields,
                    })
        except (OSError, ValueError, KeyError, TypeError):
            # Missing or changed group receipts never become admitted facts.
            continue
    return (MappingProxyType(dict(sorted(result.items()))),
            MappingProxyType(dict(sorted(metadata.items()))))


def comfyui_facts(registry: Any = None) -> EngineFacts:
    """The facts of the comfyui engine on the RunPod platform."""
    from astrid.core._shared import run_logs
    from astrid.core.extensions.registry import ExtensionRegistry

    if registry is None:
        registry = _BUILD_REGISTRY.get()
    if registry is None:
        registry = ExtensionRegistry()
    extension_facts, extension_metadata = current_extension_facts(registry, with_metadata=True)

    def comfy_commit() -> str:
        from astrid.core.generation.engine_recipe import engine_source_revision
        return engine_source_revision("comfyui", PLATFORM, "comfyui")

    def locked_models() -> Mapping[str, Any]:
        from astrid.core.generation.engine_recipe import load_recipe_model_lock
        return {model.destination: model for model in load_recipe_model_lock("comfyui", PLATFORM).models}

    def custom_node_sources() -> Mapping[str, Any]:
        from pathlib import PurePosixPath

        from astrid.core.generation.engine_recipe import load_recipe
        return {PurePosixPath(source.relative_path).name: source.pin
                for source in load_recipe("comfyui", PLATFORM).sources
                if PurePosixPath(source.relative_path).parent.name == "custom_nodes"}

    def bind_model_root(model_root: Mapping[str, Any]) -> Any:
        from astrid.core.generation.model_root import (
            ModelRootBindingError,
            validate_model_root_binding,
        )
        try:
            return validate_model_root_binding(model_root, verify_files=True)
        except ModelRootBindingError as exc:
            raise ValueError(str(exc)) from exc

    def build_asset_manifest(*args: Any, **kwargs: Any) -> dict[str, Any]:
        from astrid.packs.vibecomfy.asset_manifest import build_asset_manifest as build
        return build(*args, **kwargs)

    def read_archive(path: Any) -> Any:
        from astrid.packs.vibecomfy.asset_manifest import read_archive as read
        return read(path)

    def write_json_atomic(path: Any, value: Any) -> None:
        from astrid.core._shared.result_manifest import write_json_atomic as write
        write(path, value)

    def assert_no_unresolved_placeholders(bindings: Any) -> None:
        from astrid.packs.vibecomfy.invocation_preflight import (
            _assert_no_unresolved_placeholders as check,
        )
        check(bindings)

    def measure_source_av(path: Any) -> Mapping[str, Any]:
        from astrid.packs.vibecomfy.invocation_preflight import measure_source_av as measure
        return measure(path).to_dict()

    def astrid_error(error: Exception) -> Any:
        from astrid.core.contracts.errors import coerce_astrid_error
        return coerce_astrid_error(error)

    def probe_media(path: Any) -> Any:
        from astrid.core.media import ffprobe_metadata_strict
        return ffprobe_metadata_strict(path)

    def clip_media(src: Any, dst: Any, *, start: float, end: float, probe: Any) -> Mapping[str, Any]:
        """Frame-exact clip of ``[start, end)``; the same code as ``astrid media trim``."""
        from astrid.core.media_trim import clip_file, trim_plan
        plan = trim_plan(probe, start, end)
        clip_file(Path(src), Path(dst), start=start, end=end, fps=plan["fps"],
                  sample_rate=probe.audio_sample_rate, has_audio=probe.audio_codec is not None)
        return plan["bounds"]

    from functools import partial

    from astrid.core.generation.workflows import BuildTransport, RemoteBuildTransport
    from astrid.core.media_framing import fill_filter, probe_streams
    from astrid.sdk.exceptions import CapabilityInvocationError

    return EngineFacts(comfy_commit, locked_models, bind_model_root, build_asset_manifest, read_archive,
                       write_json_atomic, assert_no_unresolved_placeholders, measure_source_av, astrid_error,
                       run_logs, custom_node_sources=custom_node_sources,
                       probe_media=probe_media, clip_media=clip_media,
                       probe_streams=probe_streams, fill_filter=fill_filter,
                       invocation_error=CapabilityInvocationError, build_transport=BuildTransport,
                       remote_build_transport=RemoteBuildTransport, extension_facts=extension_facts,
                       extension_metadata=extension_metadata,
                       read_extension_member=partial(_read_extension_member, registry))

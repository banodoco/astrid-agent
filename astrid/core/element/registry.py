"""Element registry and canonical pack-source discovery."""

import logging
import os
import sys
from copy import deepcopy
from contextvars import ContextVar
from dataclasses import dataclass, replace
from pathlib import Path
from threading import Lock
from typing import Iterable

from astrid.core.env_vars import ASTRID_PACKS_PATH
from astrid.core.foundation.paths import REPO_ROOT
from astrid.core.pack import (
    ELEMENT_KIND_REGISTRY,
    ElementKindRegistry,
    PackDefinition,
    PackValidationError,
    discover_packs,
    pack_element_kind_descriptors,
    validate_element_pack_id,
)
from astrid.core.pack.alias_resolver import (
    AliasResolver,
    _register_pack_aliases,
    create_shared_alias_resolver,
)
from astrid.core.pack.discovery import discover_pack_metadata
from astrid.core.pack.gitignore import _ALWAYS_SKIP
from astrid.core.pack.install import _OMIT
from astrid.core.pack.walkers import iter_element_manifest_paths
from astrid.core.registry import CapabilityRegistry

from .schema import (
    ElementDefinition,
    ElementKind,
    ElementValidationError,
    load_element_definition,
)

class ElementRegistryError(ElementValidationError):
    """Raised when element registry state is inconsistent."""


def _snapshot_kind_registry(
    registry: ElementKindRegistry,
) -> ElementKindRegistry:
    """Return a private copy of a kind catalog.

    A published snapshot must never retain the process-global catalog:
    registering a kind through any other registry would otherwise mutate
    the snapshot without the publication lock (#1588).
    """
    return deepcopy(registry)


_LOGGER = logging.getLogger(__name__)
@dataclass(frozen=True)
class ElementSource:
    name: str
    root: Path
    priority: int
    editable: bool


@dataclass(frozen=True)
class ElementConflict:
    kind: ElementKind
    id: str
    winner: ElementDefinition
    shadowed: tuple[ElementDefinition, ...]


@dataclass(frozen=True)
class SkippedElement:
    """One invalid optional element omitted while its siblings remain usable."""

    pack_id: str
    kind: str
    path: Path
    error: str

    def __str__(self) -> str:
        return f"{self.path}: {self.error}"

    def to_dict(self) -> dict[str, str]:
        return {
            "pack_id": self.pack_id,
            "kind": self.kind,
            "element_id": self.path.parent.name,
            "path": str(self.path),
            "error": self.error,
            "fix": "fix the element manifest, then run: python3 -m astrid.core.pack.cli validate <pack root>",
        }


def element_skip_section() -> dict[str, object]:
    """Return a doctor-ready report for optional invalid pack elements."""
    try:
        records = load_default_registry(project_root=REPO_ROOT).diagnostics
    except Exception as exc:  # noqa: BLE001 - diagnostics must not break doctor
        return {"count": 0, "skipped": [], "error": str(exc)}
    rows = [record.to_dict() for record in records]
    return {"count": len(rows), "skipped": rows, "error": None}


class ElementRegistry(CapabilityRegistry[tuple[str, str], ElementDefinition]):
    """Resolved element registry keyed by kind and element id.

    Inherits generic storage and conflict detection from
    :class:`CapabilityRegistry`.
    """

    def __init__(
        self,
        elements: Iterable[ElementDefinition] = (),
        *,
        alias_resolver: AliasResolver | None = None,
        element_kind_registry: ElementKindRegistry | None = None,
        diagnostics: Iterable[SkippedElement] = (),
    ) -> None:
        super().__init__(alias_resolver=alias_resolver)
        self.element_kind_registry = _snapshot_kind_registry(
            element_kind_registry or ELEMENT_KIND_REGISTRY
        )
        self.diagnostics: tuple[SkippedElement, ...] = tuple(diagnostics)
        for element in elements:
            self.register(element)

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def register(self, element: ElementDefinition) -> ElementDefinition:
        key = (element.kind, element.id)
        self._register_impl(
            key,
            element,
            # The first discovered source owns a duplicate id.  A local
            # Editable packs are ordinary source content, never a special
            # precedence layer.
            priority_key=lambda item: item.priority,
        )
        return element

    def get(
        self, kind: ElementKind, element_id: str, *, pack_id: str | None = None,
        revision: str | None = None,
    ) -> ElementDefinition:
        normalized_kind = self.element_kind_registry.normalize(kind, error_cls=ElementRegistryError)
        key = (normalized_kind, element_id)
        try:
            candidates = self._entries[key]
            if pack_id is not None:
                candidates = [item for item in candidates if self._pack_id(item) == pack_id]
            if revision is not None:
                from .catalog import _element_revision

                if any(item.metadata.get("render_revision") for item in candidates):
                    candidates = [item for item in candidates if item.metadata.get("render_revision")]
                candidates = [item for item in candidates if (
                    item.metadata.get("render_revision") or _element_revision(item)
                ) == revision]
            if not candidates:
                raise KeyError(key)
            definition = self._resolve_entry(candidates)
        except KeyError as exc:
            owner = f" in pack {pack_id!r}" if pack_id is not None else ""
            pin = f" at revision {revision!r}" if revision is not None else ""
            raise KeyError(f"unknown {normalized_kind} element {element_id!r}{owner}{pin}") from exc
        return definition

    @staticmethod
    def _pack_id(element: ElementDefinition) -> str:
        return element.metadata.get("pack_id") or element.source.removeprefix("pack:")

    def list(
        self, kind: ElementKind | None = None, *, pack_id: str | None = None,
        include_shadowed: bool = False,
    ) -> tuple[ElementDefinition, ...]:
        normalized_kind = None
        if kind is not None:
            normalized_kind = self.element_kind_registry.normalize(kind, error_cls=ElementRegistryError)
        winners = []
        for (item_kind, _), definitions in self._entries.items():
            if normalized_kind is not None and item_kind != normalized_kind:
                continue
            candidates = [item for item in definitions if pack_id is None or self._pack_id(item) == pack_id]
            if candidates:
                winners.extend(candidates if include_shadowed else [self._resolve_entry(candidates)])
        return tuple(sorted(winners, key=lambda item: (item.kind, item.id)))

    def conflicts(self) -> tuple[ElementConflict, ...]:
        conflicts: list[ElementConflict] = []
        for (kind, element_id), definitions in self._entries.items():
            if len(definitions) > 1:
                conflicts.append(
                    ElementConflict(
                        kind=kind,
                        id=element_id,
                        winner=definitions[0],
                        shadowed=tuple(definitions[1:]),
                    )
                )
        return tuple(sorted(conflicts, key=lambda item: (item.kind, item.id)))

    def as_mapping(self) -> dict[tuple[str, str], ElementDefinition]:
        """Return winners-only mapping (return type narrowed for element callers).

        Inherited ``as_mapping()`` returns ``MappingProxyType``; element
        callers may rely on mutable dict access, so we preserve the dict
        return type here.
        """
        return {key: definitions[0] for key, definitions in self._entries.items()}

_default_registry_lock = Lock()
# Non-blocking single-flight gate for the lock-free fast path in
# load_default_registry: only the thread that takes it refreshes a stale
# snapshot inline; other threads serve the snapshot while a peer publishes.
_default_registry_refresh_lock = Lock()
_default_registry_cache = {}
# Pass the resolved root through the public loader without changing its arguments.
_resolved_lookup_root = ContextVar("resolved_lookup_root", default=None)
# Set by load_default_registry when it serves a snapshot a peer refresh has
# already passed: a resolution hit against that snapshot must revalidate
# through the serialized publication instead of trusting the removal (#1542).
_served_stale_snapshot = ContextVar("served_stale_snapshot", default=False)


def _project_root_key(project_root):
    return str(Path(project_root).resolve())


def _pack_roots(project_root, extra_pack_roots):
    from astrid.core.pack import loader
    from astrid.core.pack.source_setup import active_sources

    roots = [loader.packs_root(), Path.home() / "Astrid" / "packs",
             Path(project_root) / "astrid" / "packs"]
    roots.extend(source.pack_root for source in active_sources(verify=False))
    roots.extend(extra_pack_roots)
    roots.extend(filter(None, os.environ.get(ASTRID_PACKS_PATH, "").split(os.pathsep)))
    paths = []
    for raw in roots:
        path = Path(raw).expanduser()
        if not path.is_absolute():
            path = Path(project_root) / path
        path = Path(os.path.abspath(path))
        if path not in paths:
            paths.append(path)
    return tuple(paths)


# Generated/vendored trees the loader never reads; pruning them bounds the
# fingerprint walk (#1497). Reuse the install omit list and the gitignore
# hard-coded skips so a linked source pack's .venv/.cache/etc. neither cost
# a stat per file nor trigger rediscovery on write.
_FINGERPRINT_EXCLUDED_DIRS = frozenset(
    {entry.rstrip("/") for entry in _ALWAYS_SKIP if entry.endswith("/")} | set(_OMIT)
)


def _root_state(roots):
    """Fingerprint each pack root for cache validation.

    The root directory's own mtime cannot see in-place edits, so each entry
    also carries ``(path, size, mtime_ns)`` for every file under the root:
    manifests alone miss edits to nested files the loader depends on, such
    as an element's component, assets, or Python entry (#1497).  Stat-only
    (no file reads), so an unchanged root still serves the cached corpus
    without rediscovery.  Computed only when the registry is asked.
    """
    state = []
    for root in roots:
        try:
            root_mtime_ns = root.stat().st_mtime_ns
        except FileNotFoundError:
            state.append((None, ()))
            continue
        files = []
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [name for name in dirnames if name not in _FINGERPRINT_EXCLUDED_DIRS]
            for filename in filenames:
                path = Path(dirpath) / filename
                try:
                    stamp = path.stat()
                except OSError:
                    files.append((str(path), -1, -1))
                    continue
                files.append((str(path), stamp.st_size, stamp.st_mtime_ns))
        state.append((root_mtime_ns, tuple(sorted(files))))
    return tuple(state)


def _assemble_registry(data):
    elements, kinds, diagnostics = data
    resolver = create_shared_alias_resolver()
    _register_pack_aliases(resolver, {})
    return ElementRegistry(elements, alias_resolver=resolver,
                           element_kind_registry=kinds, diagnostics=diagnostics)


def _refresh_locked(key, roots, state):
    """Reload the corpus for ``key``; caller holds ``_default_registry_lock``."""
    global _default_registry_cache
    entry = _default_registry_cache.get(key)
    if entry is not None and (roots, state) == entry[:2]:
        return deepcopy(entry[2])
    entry = (roots, state, _assemble_registry(_load_default_registry_data(*key)))
    _default_registry_cache = {**_default_registry_cache, key: entry}
    return deepcopy(entry[2])


def _publish(key=None, lookup=None, *, clear=False):
    """Serialize every publication, including invalidation and first load."""
    global _default_registry_cache
    with _default_registry_lock:
        if clear:
            _default_registry_cache = {}
            return
        entry = _default_registry_cache.get(key)
        roots = _pack_roots(key[0], key[2])
        state = _root_state(roots)
        if entry is not None and (roots, state) == entry[:2]:
            registry = deepcopy(entry[2])
        else:
            registry = _refresh_locked(key, roots, state)
        return (lookup(registry), registry) if lookup is not None else registry


def _load_default_registry_data(
    project_root_key: str,
    include_missing_roots: bool,
    extra_pack_roots_key: tuple[str, ...],
) -> tuple[tuple[ElementDefinition, ...], ElementKindRegistry, tuple[SkippedElement, ...]]:
    """Parse the element corpus once per cache key; return raw definitions.

    A fresh parse costs seconds of YAML work per call (measured: ~2s per load,
    ~189 ``yaml.safe_load`` calls — a 93-event timeline replay that validates
    four config events spends ~6s total).  Callers rebuild a fresh
    :class:`ElementRegistry` from the cached raw definitions, so per-call
    registry mutation never leaks into the shared cache.
    """
    project_root = Path(project_root_key)
    pack_defs = tuple(
        discovered.pack
        for discovered in discover_pack_metadata(
            project_root=project_root,
            extra_pack_roots=tuple(Path(key) for key in extra_pack_roots_key),
            discover_packs_fn=discover_packs,
        )
    )
    element_kind_registry = _element_kind_registry_for_packs(pack_defs)
    pack_elements, diagnostics = _load_pack_elements_with_diagnostics(
        pack_defs,
        element_kind_registry=element_kind_registry,
    )
    elements: list[ElementDefinition] = list(pack_elements)
    for source in default_sources(project_root=project_root):
        if not source.root.exists():
            if include_missing_roots:
                source.root.mkdir(parents=True, exist_ok=True)
            else:
                continue
        elements.extend(
            load_source_elements(
                source,
                element_kind_registry=element_kind_registry,
            )
        )
    return (tuple(elements), element_kind_registry, diagnostics)


def clear_default_registry_cache() -> None:
    """Invalidate the shared corpus and SDK schema bindings."""
    _publish(clear=True)
    from astrid.sdk.timeline_address import clear_schema_cache
    clear_schema_cache()


def lookup_default_registry(lookup, *, project_root=None):
    """Resolve misses against a serialized, pre-discovery root stamp.

    Root mtimes cannot see in-place edits or a pack landing after the stamp
    read until a later miss (issue #1584). A hit served from a snapshot a
    peer refresh has already passed revalidates the same way, so a removed
    pack stops resolving instead of validating from the stale snapshot (#1542).
    """
    root_key = _project_root_key(REPO_ROOT if project_root is None else project_root)
    key = (root_key, False, ())
    original_root = REPO_ROOT if project_root is None else project_root
    token = _resolved_lookup_root.set((original_root, root_key))
    stale_token = _served_stale_snapshot.set(False)
    try:
        registry = (load_default_registry() if project_root is None
                    else load_default_registry(project_root=project_root))
    finally:
        served_stale = _served_stale_snapshot.get()
        _served_stale_snapshot.reset(stale_token)
        _resolved_lookup_root.reset(token)
    result = lookup(registry)
    if result is not None and not served_stale:
        return result, registry
    return _publish(key, lookup)


def load_default_registry(
    *,
    project_root: str | Path = REPO_ROOT,
    include_missing_roots: bool = False,
    extra_pack_roots: tuple[str, ...] = (),
    blocking: bool = False,
) -> ElementRegistry:
    """Return an independently mutable registry from the published corpus.

    With ``blocking``, a stale snapshot waits for the serialized publication
    instead of serving the old corpus while a peer refreshes: bounded
    same-process discovery for membership and renderer snapshots (#1564).
    Plain loads keep the non-blocking fast path.
    """
    resolved = _resolved_lookup_root.get()
    if resolved is not None and project_root == resolved[0]:
        _resolved_lookup_root.set(None)
        project_root = resolved[1]
    else:
        project_root = _project_root_key(project_root)
    extra_pack_roots = tuple(str(Path(root).resolve()) for root in extra_pack_roots)
    key = (project_root, include_missing_roots, extra_pack_roots)
    entry = _default_registry_cache.get(key)
    if entry is None:
        _served_stale_snapshot.set(False)
        return _publish(key)
    roots = _pack_roots(key[0], key[2])
    state = _root_state(roots)
    if (roots, state) == entry[:2]:
        _served_stale_snapshot.set(False)
        return deepcopy(entry[2])
    if blocking:
        return _publish(key)
    # Stale snapshot: refresh inline when no peer is already publishing.
    # While a peer refresh is in flight, serve the snapshot now and mark it
    # stale-served, so lookup_default_registry revalidates even hits against
    # the fresh publication in _publish instead of trusting the snapshot.
    if _default_registry_refresh_lock.acquire(blocking=False):
        try:
            with _default_registry_lock:
                _served_stale_snapshot.set(False)
                return _refresh_locked(key, roots, state)
        finally:
            _default_registry_refresh_lock.release()
    _served_stale_snapshot.set(True)
    return deepcopy(entry[2])


def default_sources(*, project_root: str | Path = REPO_ROOT) -> tuple[ElementSource, ...]:
    """Return no filesystem Styledoc sources.

    Executable element definitions belong to discovered packs.  A runtime
    theme document is visual data and cannot add or override element code.
    ``project_root`` is retained for callers that construct the source list.
    """

    del project_root
    return ()


def load_pack_elements(
    *,
    project_root: str | Path = REPO_ROOT,
    extra_pack_roots: tuple[str, ...] = (),
    element_kind_registry: ElementKindRegistry | None = None,
) -> tuple[ElementDefinition, ...]:
    packs = tuple(
        discovered.pack
        for discovered in discover_pack_metadata(
            project_root=project_root,
            extra_pack_roots=extra_pack_roots,
            discover_packs_fn=discover_packs,
        )
    )
    registry = element_kind_registry or _element_kind_registry_for_packs(packs)
    return _load_pack_elements_from_packs(
        packs,
        element_kind_registry=registry,
    )


def load_source_elements(
    source: ElementSource,
    *,
    element_kind_registry: ElementKindRegistry | None = None,
) -> tuple[ElementDefinition, ...]:
    from .schema import ELEMENT_MANIFEST_NAMES

    elements: list[ElementDefinition] = []
    registry = _snapshot_kind_registry(element_kind_registry or ELEMENT_KIND_REGISTRY)
    for kind in registry.canonical_kinds():
        kind_root = source.root / kind
        if not kind_root.is_dir():
            continue
        for child in sorted(kind_root.iterdir(), key=lambda path: path.name):
            if not child.is_dir():
                continue
            if not any((child / name).is_file() for name in ELEMENT_MANIFEST_NAMES):
                continue
            try:
                elements.append(
                    load_element_definition(
                        child,
                        kind=kind,
                        source=source.name,
                        editable=source.editable,
                        priority=source.priority,
                        element_kind_registry=registry,
                    )
                )
            except ElementValidationError as exc:
                print(f"WARN skipping {child}: {exc}", file=sys.stderr)
    return tuple(elements)

def _element_kind_registry_for_packs(
    packs: Iterable[PackDefinition],
) -> ElementKindRegistry:
    descriptors = []
    # A custom kind (or alias) belongs to the one pack that declares it. Name
    # both packs when two declare the same name, instead of a bare duplicate.
    builtin_names = set(ELEMENT_KIND_REGISTRY.accepted_names())
    owners: dict[str, str] = {}
    for pack in packs:
        declared = pack_element_kind_descriptors(pack)
        descriptors.extend(declared)
        if not declared:
            continue
        try:
            pack_registry = ElementKindRegistry(descriptors=declared)
        except ValueError as exc:
            raise PackValidationError(
                f"pack {pack.id!r}: pack.extensions.elements.kinds is invalid: {exc}"
            ) from exc
        canonical = set(pack_registry.canonical_kinds())
        names = set(pack_registry.accepted_names()) - builtin_names
        # Canonical kinds first, so the error names the kind before its aliases.
        for name in sorted(names, key=lambda item: (item not in canonical, item)):
            other = owners.setdefault(name, pack.id)
            if other != pack.id:
                raise PackValidationError(
                    f"element kind {name!r} is declared by more than one pack: {other!r} and "
                    f"{pack.id!r}; a custom element kind belongs to one pack, so rename it in "
                    "one pack's extensions.elements.kinds"
                )
    if not descriptors:
        return _snapshot_kind_registry(ELEMENT_KIND_REGISTRY)
    try:
        return ElementKindRegistry(descriptors=descriptors)
    except ValueError as exc:
        raise PackValidationError(f"pack.extensions.elements.kinds is invalid: {exc}") from exc


def _load_pack_elements_from_packs(
    packs: Iterable[PackDefinition],
    *,
    element_kind_registry: ElementKindRegistry,
) -> tuple[ElementDefinition, ...]:
    """Load valid pack elements while preserving the historical tuple API."""
    elements, _diagnostics = _load_pack_elements_with_diagnostics(
        packs,
        element_kind_registry=element_kind_registry,
    )
    return elements


def _load_pack_elements_with_diagnostics(
    packs: Iterable[PackDefinition],
    *,
    element_kind_registry: ElementKindRegistry,
) -> tuple[tuple[ElementDefinition, ...], tuple[SkippedElement, ...]]:
    """Load pack elements with per-element isolation and diagnostics.

    Invalid optional element manifests are omitted individually.  A malformed
    element cannot hide valid siblings in the same pack.  Pack-alignment and
    V3 declared-identity failures remain :class:`PackValidationError`s: those
    are packaging contract violations, not optional element defects.
    """
    elements: list[ElementDefinition] = []
    skipped: list[SkippedElement] = []
    for pack in packs:
        # All discovered packs share the same priority.  Discovery order is
        # canonical; the editable personal pack cannot shadow a source pack.
        priority = 30
        for kind, manifest in iter_element_manifest_paths(
            pack,
            element_kind_registry=element_kind_registry,
        ):
            root = manifest.parent
            try:
                element = load_element_definition(
                    root,
                    manifest_path=manifest,
                    kind=kind,
                    source=f"pack:{pack.id}",
                    editable=pack.id == "personal",
                    priority=priority,
                    element_kind_registry=element_kind_registry,
                )
                if str(pack.schema_version) == "3":
                    declaration_key, declaration = next(
                        (key, item)
                        for key, item in pack.rendering.items()
                        if item["type"] == "element" and (pack.root / item["path"]).resolve() == manifest
                    )
                    expected = declaration_key.split("/", 1)[1]
                    if element.id != expected:
                        raise PackValidationError(
                            f"element descriptor identity {element.id!r} must match declared {expected!r}"
                        )
                    element.metadata.setdefault("pack_id", pack.id)
                    element = replace(
                        element,
                        support_files=tuple(
                            (pack.root / resource["path"]).resolve()
                            for resource in declaration.get("resources", ())
                            if resource["kind"] in {"support", "implementation"}
                            and (pack.root / resource["path"]).resolve() != element.component
                        ),
                    )
                validate_element_pack_id(element.metadata.get("pack_id"), pack, element_root=root)
            except ElementValidationError as exc:
                record = SkippedElement(
                    pack_id=pack.id,
                    kind=kind,
                    path=manifest,
                    error=str(exc),
                )
                skipped.append(record)
                _LOGGER.warning(
                    "skipping optional element %s from pack %r: %s",
                    manifest,
                    pack.id,
                    exc,
                )
                continue
            elements.append(element)
    return tuple(elements), tuple(skipped)

"""The extension registry: one object that finds, validates, orders and loads every contribution (M-Core, X-4).

Discovery walks the pack folders (through ``discover_pack_metadata``) and the SDK folder, and parses
YAML only. Nothing is imported by ``load()``. A contribution's code is imported lazily by ``entry()``,
which also runs the protocol check. Every problem is kept and listed by ``problems()``; none is dropped.
"""

from __future__ import annotations

import hashlib
import importlib
import importlib.util
import inspect
import os
import sys
from collections.abc import Callable, Sequence
from contextlib import nullcontext
from dataclasses import dataclass
from pathlib import Path
from threading import RLock
from typing import Any

from astrid.pack_validation import (
    _DEFAULT_SDK_ROOT,
    SDK_OWNER,
    _Entry,
    _Pack,
    _parse,
    _Snapshot,
)
from astrid.pack_validation import (
    RESERVED_OWNERS as RESERVED_OWNERS,
)
from astrid.pack_validation import (
    SCOPE_RANK as SCOPE_RANK,
)
from astrid.pack_validation import (
    parse_staged_candidate as parse_staged_candidate,
)

from .model import (
    Contribution,
    ExtensionPoint,
    Quarantined,
)
from .model import (
    parse_contribution as parse_contribution,
)
from .model import (
    parse_point as parse_point,
)
from .refs import Ref, one_line
from .scopes import Root, contribution_roots, disabled_ids
from .sidecar import ManifestFile, iter_extension_manifests, iter_sdk_manifests


@dataclass(frozen=True)
class Shadowed:
    id: str
    point: str
    winner: str
    loser_scope: str
    loser_path: Path


@dataclass(frozen=True)
class Disabled:
    id: str
    point: str
    path: Path


class ExtensionUnavailable(Exception):
    """A contribution cannot be used: ``reason`` is quarantined | incompatible | disabled | unknown | custody."""

    def __init__(self, message: str, *, reason: str, fix: str):
        super().__init__(message)
        self.reason = reason
        self.fix = fix


class _LoadFailure(Exception):
    def __init__(self, what: str, fix: str):
        super().__init__(one_line(what))
        self.fix = one_line(fix)


def _scope_of(pack_dir: Path, roots: Sequence[Root]) -> str:
    """The scope of the most specific root that contains the pack folder (``installed`` if none does)."""
    target = pack_dir.resolve()
    best: tuple[str, Path] | None = None
    for root in roots:
        try:
            base = root.path.resolve()
        except OSError:
            continue
        if target == base or target.is_relative_to(base):
            if best is None or len(base.parts) > len(best[1].parts):
                best = (root.scope, base)
    return best[0] if best else "installed"


def _built_in_pack_discovery(*, extra_pack_roots: Sequence[str] = ()) -> tuple[Any, ...]:
    """Discovery over the built-in source tree alone (see :func:`built_in_pack_registry`).

    ``discover_pack_metadata`` is the ambient walk: it also reads the user's personal
    collection, validated managed sources, the project's ``local`` pack and
    ``ASTRID_PACKS_PATH`` roots. A sealed worker image has none of those, so the only
    records kept here are the ones that walk labels ``source`` — the built-in packs and the
    runtime-owned ``hivemind`` core pack, admitted by the same scanner with the same
    isolation and ordering. Caller-supplied roots are ignored: an image has no caller.
    """
    del extra_pack_roots
    from astrid.core.pack.discovery import discover_pack_metadata

    return tuple(record for record in discover_pack_metadata()
                 if record.source_kind == "source")


def built_in_pack_registry(*, sdk_root: Path | None = None) -> ExtensionRegistry:
    """A registry whose whole pack inventory is the built-in source tree.

    A sealed remote worker runs exactly one operator-pinned image, so the only packs it can
    admit are the built-in ones that image baked. A host preparing a job for such a worker
    must admit contributions from that same inventory: the approved build commitment names
    every admitted provider, and a worker that never saw the host's personal collection,
    managed sources, project root or ``ASTRID_PACKS_PATH`` roots can never recompute a
    commitment that counted them. Nothing here filters contributions after the fact — the
    inventory itself is the deployment's, so capabilities, libraries and requirements stay
    consistent.
    """
    roots = tuple(root for root in contribution_roots() if root.scope == "built-in")
    return ExtensionRegistry(roots=roots, sdk_root=sdk_root, discover=_built_in_pack_discovery).load()


_MACHINE_IMPORT_LOCK = RLock()

# One parse per process per manifest set: `load()` keys this by the manifest
# fingerprint below, so registries built in the same process share the parse
# and re-parse only when the manifests change on disk.
_PARSED_SNAPSHOTS: dict[Any, "_Snapshot"] = {}
_PARSED_SNAPSHOTS_LOCK = RLock()
_MAX_PARSED_SNAPSHOTS = 8
# POSIX ``st_ctime_ns`` is bumped by every inode write and cannot be rewound by
# ``os.utime``; off POSIX (NTFS ``st_ctime_ns`` is creation time) it is not
# content-safe, so manifest bytes are hashed into the stamp instead.
_POSIX_STAT_KEY = os.name == "posix"


def _import_ref(ref: Ref, *, machine_source: tuple[str, bytes] | None = None) -> Any:
    """Import a reference lazily. A file is loaded under a unique module name; ``attr`` is then looked up."""
    label = ref.target
    try:
        if ref.kind == "file":
            path_hash = hashlib.sha256(ref.target.encode("utf-8")).hexdigest()
            name = "_astrid_ext_" + path_hash[:16]
            if machine_source is not None:
                # One module per verified driver, shared across attributes and registries.
                digest, source = machine_source
                name = f"_astrid_machine_{path_hash}_{digest}"
            with _MACHINE_IMPORT_LOCK if machine_source is not None else nullcontext():
                module = sys.modules.get(name)
                if module is None:
                    spec = importlib.util.spec_from_file_location(name, ref.target)
                    if spec is None or spec.loader is None:
                        raise _LoadFailure(
                            f"{label} is not a Python file", "point it at a .py file"
                        )
                    module = importlib.util.module_from_spec(spec)
                    sys.modules[name] = module
                    try:
                        if machine_source is None:
                            spec.loader.exec_module(module)
                        else:
                            # Timestamp bytecode can outlive a same-size in-place update.
                            code = compile(source, ref.target, "exec", dont_inherit=True)
                            exec(code, module.__dict__)
                            spec.loader_state = name
                    except BaseException:
                        sys.modules.pop(name, None)
                        raise
                elif (
                    machine_source is not None
                    and getattr(module.__spec__, "loader_state", None) != name
                ):
                    raise _LoadFailure(f"unverified machine module for {label}", "restart the host")
        else:
            module = importlib.import_module(ref.target)
    except _LoadFailure:
        raise
    except Exception as exc:  # noqa: BLE001 - reported as a quarantine by the caller
        raise _LoadFailure(
            f"importing {label} raised {type(exc).__name__}: {exc}",
            f"fix the error in {label}, then load it again",
        ) from None
    if ref.attr is None:
        return module
    try:
        return getattr(module, ref.attr)
    except AttributeError:
        raise _LoadFailure(
            f"{label} has no attribute {ref.attr!r}",
            f"define {ref.attr} in {label}, or drop the :{ref.attr} part of the reference",
        ) from None


def _protocol_members(proto: Any) -> list[tuple[str, list[str]]]:
    """(name, parameter names) of each public callable the protocol itself declares."""
    is_class = inspect.isclass(proto)
    out: list[tuple[str, list[str]]] = []
    for name, member in inspect.getmembers(proto):
        if name.startswith("_") or not callable(member):
            continue
        if is_class:
            if not getattr(member, "__qualname__", "").startswith(proto.__name__ + "."):
                continue
        elif getattr(member, "__module__", None) != getattr(proto, "__name__", None):
            continue
        try:
            params = list(inspect.signature(member).parameters.values())
        except (TypeError, ValueError):
            params = []
        if params and params[0].name in ("self", "cls") and is_class:
            params = params[1:]
        names = [
            p.name
            for p in params
            if p.kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
        ]
        out.append((name, names))
    return out


class ExtensionRegistry:
    """One per process. ``load()`` is cheap and cached; ``entry()`` is the only place contribution code runs."""

    def __init__(
        self,
        *,
        roots: Sequence[Root] | None = None,
        sdk_root: Path | None = None,
        discover: Callable[..., Sequence[Any]] | None = None,
    ):
        self._roots_arg = None if roots is None else tuple(roots)
        self._sdk_root = Path(sdk_root) if sdk_root is not None else _DEFAULT_SDK_ROOT
        if discover is None:
            from astrid.core.pack.discovery import discover_pack_metadata

            discover = discover_pack_metadata
        self._discover = discover
        self._snap: _Snapshot | None = None
        self._snap_key: Any = None
        self._points: dict[str, ExtensionPoint] = {}
        self._winners: list[_Entry] = []
        self._short: dict[tuple[str, str], _Entry] = {}
        self._problems: list[Any] = []
        self._disabled: frozenset[str] = frozenset()
        self._loaded: dict[str, Any] = {}
        self._runtime_failed: dict[str, Quarantined] = {}
        self._protocols: dict[str, Any] = {}

    # ------------------------------------------------------------ loading

    def _current_roots(self) -> tuple[Root, ...]:
        if self._roots_arg is not None:
            return self._roots_arg
        return contribution_roots()

    def _packs(self, roots: Sequence[Root]) -> list[_Pack]:
        # Pass only the roots discovery does not already scan (source tree, managed sources, ASTRID_PACKS_PATH).
        extra = tuple(
            str(r.path)
            for r in roots
            if r.scope != "built-in"
            and not r.origin.startswith("managed:")
            and r.origin != "ASTRID_PACKS_PATH"
            and r.path.is_dir()
        )
        records = self._discover(extra_pack_roots=extra)
        packs: list[_Pack] = []
        for (
            rec
        ) in records:  # a repeated pack id is kept: its contributions are shadowed, and reported
            pack_dir = Path(rec.pack_dir)
            inner = getattr(rec, "pack", None)
            version = str(getattr(inner, "version", None) or getattr(rec, "version", "0.0.0"))
            packs.append(_Pack(str(rec.id), pack_dir, version, _scope_of(pack_dir, roots)))
        return packs

    def _collect(self, packs: Sequence[_Pack], sdk_pack: _Pack) -> list[tuple[ManifestFile, _Pack]]:
        items: list[tuple[ManifestFile, _Pack]] = []
        for pack in packs:
            for m in iter_extension_manifests(pack.root):
                if m.kind != "legacy":
                    items.append((m, pack))
        for m in iter_sdk_manifests(self._sdk_root):
            items.append((m, sdk_pack))
        return items

    def _fingerprint(
        self,
        roots: Sequence[Root],
        packs: Sequence[_Pack],
        items: Sequence[tuple[ManifestFile, _Pack]],
    ) -> Any:
        head = (
            tuple((str(r.path), r.scope) for r in roots),
            str(self._sdk_root),
            tuple((p.id, str(p.root), p.version, p.scope) for p in packs),
        )
        files = []
        for m, _pack in items:
            try:
                st = m.path.stat()
                # Kind, size, mtime and ctime: POSIX ``ctime`` cannot be restored
                # by ``os.utime``, so a same-size edit with a rewritten timestamp
                # still changes the key. Off POSIX the stat key is not
                # content-safe, so the manifest bytes are hashed instead.
                stamp: tuple[int, int, int] | str | None = (
                    (st.st_size, st.st_mtime_ns, st.st_ctime_ns)
                    if _POSIX_STAT_KEY
                    else hashlib.sha256(m.path.read_bytes()).hexdigest()
                )
            except OSError:
                stamp = None
            files.append((str(m.path), stamp))
        return head, tuple(files)

    def _disabled_now(self) -> tuple[frozenset[str], list[Quarantined]]:
        try:
            return disabled_ids(), []
        except ValueError as exc:
            return frozenset(), [
                Quarantined(
                    id="[extensions] disable",
                    point=None,
                    path=Path(".astrid") / "config.toml",
                    error=one_line(exc),
                    fix="fix the TOML at the path shown, then load again",
                )
            ]

    def load(self, *, refresh: bool = False) -> ExtensionRegistry:
        """Discover, parse and resolve. Imports nothing. Re-parses only when roots or manifests changed."""
        roots = self._current_roots()
        sdk_pack = _Pack(SDK_OWNER, self._sdk_root.parent, "0.0.0", "built-in", sdk=True)
        packs = self._packs(roots)
        items = self._collect(packs, sdk_pack)
        key = self._fingerprint(roots, packs, items)
        if refresh or self._snap is None or key != self._snap_key:
            # One parse per process per manifest set: a fresh registry that
            # discovers the same manifests adopts the published snapshot
            # instead of re-reading them. ``refresh=True`` always re-parses.
            # The cache is process-global and may be touched by concurrent
            # discovery, so the read, the bounded trim and the publish share one
            # lock. ``RLock`` because ``_parse`` may re-enter discovery.
            with _PARSED_SNAPSHOTS_LOCK:
                snapshot = None if refresh else _PARSED_SNAPSHOTS.get(key)
                if snapshot is None:
                    snapshot = _parse(items)
                    if len(_PARSED_SNAPSHOTS) >= _MAX_PARSED_SNAPSHOTS:
                        _PARSED_SNAPSHOTS.clear()
                    _PARSED_SNAPSHOTS[key] = snapshot
            self._snap = snapshot
            self._snap_key = key
            self._loaded.clear()
            self._runtime_failed.clear()
            self._protocols.clear()
        disabled, config_problems = self._disabled_now()
        self._resolve(self._snap, disabled, config_problems)
        return self

    def _ensure(self) -> None:
        if self._snap is None:
            self.load()

    def _resolve(
        self, snap: _Snapshot, disabled: frozenset[str], config_problems: list[Quarantined]
    ) -> None:
        winners: dict[str, _Entry] = {}
        shadows: list[Shadowed] = []
        for e in snap.entries:  # best first, so the first of a qualified id is the winner
            held = winners.get(e.id)
            if held is None:
                winners[e.id] = e
            elif e.quarantine is None:
                shadows.append(Shadowed(e.id, e.point, held.id, e.scope, e.path))

        groups: dict[tuple[str, str], list[_Entry]] = {}
        for e in winners.values():
            groups.setdefault((e.point, e.key), []).append(e)
        short: dict[tuple[str, str], _Entry] = {}
        for group_key, group in groups.items():
            # A built-in short name is reserved: built-ins rank first, then the most specific scope.
            ordered = sorted(
                group, key=lambda e: (e.scope != "built-in", -SCOPE_RANK[e.scope], e.id)
            )
            holder = ordered[0]
            short[group_key] = holder
            for loser in ordered[1:]:
                if loser.quarantine is None:
                    shadows.append(
                        Shadowed(loser.id, loser.point, holder.id, loser.scope, loser.path)
                    )

        disabled_rows = [
            Disabled(e.id, e.point, e.path) for e in winners.values() if e.id in disabled
        ]
        self._points = dict(snap.points)
        self._winners = list(winners.values())
        self._short = short
        self._disabled = disabled
        self._problems = [
            *snap.point_problems,
            *config_problems,
            *(e.quarantine for e in snap.entries if e.quarantine is not None),
            *shadows,
            *disabled_rows,
        ]

    # ------------------------------------------------------------ listing

    def points(self) -> list[ExtensionPoint]:
        self._ensure()
        return sorted(self._points.values(), key=lambda p: p.id)

    def contributions(
        self, point: str, *, include_experimental: bool = False
    ) -> list[Contribution]:
        self._ensure()
        out: list[Contribution] = []
        for e in self._winners:
            if e.point != point or e.contribution is None or e.quarantine is not None:
                continue
            if e.id in self._disabled or e.contribution.ref in self._runtime_failed:
                continue
            if e.contribution.status == "experimental" and not include_experimental:
                continue
            out.append(e.contribution)
        return sorted(out, key=lambda c: c.id)

    def problems(self) -> list[Quarantined | Shadowed | Disabled]:
        self._ensure()
        return [*self._problems, *self._runtime_failed.values()]

    # ------------------------------------------------------------ resolving

    def resolve(self, point: str, name: str) -> Contribution:
        self._ensure()
        if point not in self._points:
            known = ", ".join(sorted(self._points)) or "none"
            raise ExtensionUnavailable(
                f"unknown point {point!r}",
                reason="unknown",
                fix=f"use a known point id; known points: {known}",
            )
        if "." in name:
            entry = next((e for e in self._winners if e.point == point and e.id == name), None)
            if entry is None:
                elsewhere = next((e for e in self._winners if e.id == name), None)
                if elsewhere is not None:
                    raise ExtensionUnavailable(
                        f"{name} is a contribution of {elsewhere.point}, not {point}",
                        reason="unknown",
                        fix=f"ask for it under {elsewhere.point}",
                    )
                raise ExtensionUnavailable(
                    f"no contribution {name!r} for {point}",
                    reason="unknown",
                    fix="check the qualified id; list the point's contributions to see the ids",
                )
        else:
            entry = self._short.get((point, name))
            if entry is None:
                names = sorted(k for (p, k) in self._short if p == point)
                raise ExtensionUnavailable(
                    f"no contribution named {name!r} for {point}",
                    reason="unknown",
                    fix=f"check the spelling; known names: {', '.join(names) or 'none'}",
                )
        return self._usable(entry)

    def _usable(self, entry: _Entry) -> Contribution:
        if entry.id in self._disabled:
            raise ExtensionUnavailable(
                f"{entry.id} is disabled",
                reason="disabled",
                fix=f"remove {entry.id!r} from [extensions] disable in .astrid/config.toml",
            )
        if entry.quarantine is not None or entry.contribution is None:
            q = entry.quarantine
            raise ExtensionUnavailable(
                f"{entry.id} is quarantined: {q.error if q else 'it did not parse'}",
                reason=entry.reason or "quarantined",
                fix=q.fix if q else "fix the manifest at the path shown",
            )
        c = entry.contribution
        failed = self._runtime_failed.get(c.ref)
        if failed is not None:
            raise ExtensionUnavailable(
                f"{c.id} is quarantined: {failed.error}", reason="quarantined", fix=failed.fix
            )
        return c

    def _require_current(self, c: Contribution) -> Contribution:
        """Refresh metadata and require the same admitted contribution before activation."""
        self.load()
        current = self.resolve(c.point, c.id)
        if current != c:
            raise ExtensionUnavailable(
                f"{c.id} changed since it was resolved",
                reason="custody",
                fix=f"resolve {c.id!r} under {c.point} again before using it",
            )
        return current

    def entry(self, c: Contribution, *, source_digest: str | None = None) -> Any:
        """Import and check an entry lazily. Pin file machines to the caller's admitted pack digest."""
        c = self._require_current(c)
        if c.entry is None:
            return None
        cache_key = c.ref
        machine_source = None
        if c.point == "generation.machine":
            try:
                root = c.path.parents[2]
                if c.entry.kind == "file":
                    from astrid.core.pack.identity import pack_digest
                    from astrid.core.pack.imports import _require_digest_covered_path

                    path = Path(c.entry.target)
                    _require_digest_covered_path(path, root)
                    # Hold the driver bytes across verification. Neither the YAML snapshot
                    # nor timestamp-based bytecode identifies an in-place replacement.
                    source = path.read_bytes()
                    digest = pack_digest(root)
                    if source_digest is not None and digest != source_digest:
                        raise ValueError("machine source changed after admission")
                    if path.read_bytes() != source:
                        raise ValueError("machine source changed during verification")
                    cache_key = f"{c.ref}:{digest}"
                    machine_source = digest, source

                # resolve() exposes the snapshot's fields by reference. On first activation
                # parse and hash the same bytes independently, then use the adapter's frozen copy.
                if cache_key in self._loaded:
                    admitted = self._loaded[cache_key].contribution
                else:
                    admitted = parse_contribution(
                        c.path,
                        pack=c.pack,
                        pack_root=root,
                        scope=c.scope,
                        pack_version=c.version,
                        point=self._points[c.point],
                        text=c.path.read_bytes().decode("utf-8"),
                    )
            except (OSError, ValueError) as exc:
                raise ExtensionUnavailable(
                    f"cannot verify {c.id}: {one_line(exc)}",
                    reason="custody",
                    fix="refresh the registry and resolve the machine again",
                ) from None
            # Mapping equality alone treats a boolean and its integer value as equal.
            if admitted != c or any(
                type(c.fields.get(key)) is not type(value) for key, value in admitted.fields.items()
            ):
                raise ExtensionUnavailable(
                    f"{c.id} changed since it was resolved",
                    reason="custody",
                    fix="refresh the registry and resolve the machine again",
                )
            c = admitted
        if cache_key in self._loaded:
            return self._loaded[cache_key]
        try:
            obj = _import_ref(c.entry, machine_source=machine_source)
            point = self._points.get(c.point)
            if point is not None and point.protocol is not None:
                adapted = self._check_protocol(point, obj, contribution=c)
                if adapted is not None:
                    obj = adapted
        except _LoadFailure as exc:
            self._runtime_failed[c.ref] = Quarantined(
                id=c.id, point=c.point, path=c.path, error=one_line(f"{c.id}: {exc}"), fix=exc.fix
            )
            raise ExtensionUnavailable(
                f"{c.id} is quarantined: {exc}", reason="quarantined", fix=exc.fix
            ) from None
        self._loaded[cache_key] = obj
        return obj

    def _check_protocol(
        self, point: ExtensionPoint, obj: Any, *, contribution: Contribution | None = None
    ) -> Any:
        assert point.protocol is not None
        proto = self._protocols.get(point.id)
        if proto is None:
            proto = _import_ref(point.protocol)
            self._protocols[point.id] = proto
        if point.id == "generation.machine":
            # Only the point is shared. Adapt each admitted entry separately,
            # even if two manifests target the same Python object.
            try:
                return proto._adapt(obj, contribution)
            except (AttributeError, TypeError, ValueError) as exc:
                raise _LoadFailure(
                    f"does not match the protocol of {point.id}: {exc}",
                    "check the machine API, declarations and method signatures",
                ) from None
        problems: list[str] = []
        fixes: list[str] = []
        optional = set(getattr(proto, "__optional__", ()))
        for name, names in _protocol_members(proto):
            member = getattr(obj, name, None)
            if member is None and name in optional:
                continue  # an optional member may be absent; if present it is checked below
            if member is None or not callable(member):
                problems.append(f"has no callable {name}()")
                fixes.append(f"define {name}({', '.join(names)})")
                continue
            try:
                sig = inspect.signature(member)
            except (TypeError, ValueError):
                problems.append(f"{name}() has no inspectable signature")
                fixes.append(f"define {name}({', '.join(names)})")
                continue
            try:
                sig.bind(**{n: None for n in names})
            except TypeError:
                problems.append(f"{name}() does not accept ({', '.join(names)})")
                fixes.append(f"make {name}() accept ({', '.join(names)})")
        if problems:
            raise _LoadFailure(
                f"does not match the protocol of {point.id}: {'; '.join(problems)}",
                "; ".join(fixes) or f"make the entry match {point.id}",
            )
        return None


__all__ = [
    "Disabled",
    "ExtensionRegistry",
    "ExtensionUnavailable",
    "SCOPE_RANK",
    "Shadowed",
    "built_in_pack_registry",
]

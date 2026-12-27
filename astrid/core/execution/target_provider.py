"""Bind a generation machine to one admitted pack. Local tasks never import providers."""
from __future__ import annotations

import importlib
import re
import sys
from importlib.machinery import PathFinder
from pathlib import Path
from types import SimpleNamespace
from typing import Any


def resolve_target_provider(kind: str, pack_roots: tuple[Path, ...], *, policy=None,
                            inventory=None, previous=None) -> Any:
    """Check current metadata and source custody before activating a machine.

    Host registration pins the source bytes independently of the submitted
    policy. Recheck both even for an owner retained across serving slots.
    """
    from astrid.core.execution.machine_run import BUILT_IN, POINT
    from astrid.core.extensions.registry import ExtensionRegistry, ExtensionUnavailable, Shadowed
    from astrid.core.extensions.scopes import contribution_roots
    from astrid.core.pack.identity import pack_digest
    from astrid.core.pack.imports import _require_digest_covered_path
    from astrid.core.pack.loader import load_pack_manifest, packs_root

    if not isinstance(kind, str) or not re.fullmatch(r"[a-z][a-z0-9_-]*", kind) or kind in BUILT_IN:
        raise ValueError("target provider id is invalid")
    roots = tuple(Path(root).resolve() for root in pack_roots if not Path(root).is_symlink())
    bundled = packs_root().resolve()
    extra = tuple(str(r) for r in roots if r != bundled and r.parent != bundled)
    registry = ExtensionRegistry(roots=contribution_roots(extra_pack_roots=extra)).load()
    try:
        contribution = registry.resolve(POINT, kind)
    except ExtensionUnavailable as exc:
        raise ValueError(f"target provider unavailable: {exc}") from exc
    if any(p.id == "[extensions] disable" or (
            isinstance(p, Shadowed) and p.point == POINT and p.id.endswith("." + kind))
            for p in registry.problems()):
        raise ValueError("target provider must resolve to one unambiguous enabled contribution")
    root = contribution.path.parents[2]
    if (root != root.resolve() or (root not in roots and root.parent not in roots)
            or contribution.path != root / "extensions" / POINT / f"{kind}.yaml"):
        raise ValueError("target provider escaped its admitted pack root")
    pack = load_pack_manifest(root / "pack.yaml", expected_pack_id=contribution.pack)
    if pack.status != "active" or pack.root != root or contribution.entry is None:
        raise ValueError("target provider requires an active pack and executable entry")
    digest = pack_digest(root)
    if inventory is not None and inventory.get(str(root), (None,))[0] != digest:
        raise ValueError("target provider differs from the admitted host inventory")
    if ((root / "PIN").exists() or (root.parent / ".group.json").exists()
            or root.parent == (Path.home() / "Astrid/packs").resolve()):
        from astrid.core.generation.engine_facts import current_extension_facts

        facts = current_extension_facts(registry).get(contribution.id)
        if not facts or facts["group_identity"]["sourceDigest"] != digest:
            raise ValueError("target provider differs from its committed group admission")

    identity = (root, contribution.ref, digest)
    if previous is not None and previous.identity != identity:
        raise ValueError("target provider differs from its retained binding")
    if policy is not None and policy.get("kind") != kind:
        raise ValueError("target policy differs from the selected provider")
    if contribution.api == 2:
        if (policy is None or policy.get("machine_ref") != contribution.ref
                or policy.get("pack_digest") != digest
                or policy.get("lifecycle") != contribution.fields.get("lifecycle")
                or policy.get("paid") is not contribution.fields.get("paid")):
            raise ValueError("target policy differs from the admitted machine identity")
    elif (contribution.id != "runpod.runpod" or root != bundled / "runpod"
          or contribution.entry.target != "astrid.packs.runpod.machine" or contribution.entry.attr != "MACHINE"):
        # API 1 declares no host factory. Preserve only the existing built-in
        # host integration, never search another pack for a missing binding.
        raise ValueError("legacy target provider has no admitted host binding")

    def verify_module(name):
        # find_spec(fullname) would execute package initializers. Inspect each
        # search location ourselves, including packages already in sys.modules.
        import astrid.packs

        if not name.startswith(f"astrid.packs.{pack.id}."):
            raise ValueError("target provider module is outside its owning pack")
        locations = astrid.packs.__path__
        parent = "astrid.packs"
        directory = root.parent
        for part in name.split(".")[2:]:
            parent += "." + part
            directory /= part
            module = sys.modules.get(parent)
            spec = getattr(module, "__spec__", None) if module is not None else PathFinder.find_spec(parent, locations)
            if spec is None:
                raise ValueError("target provider module is unavailable")
            locations = getattr(module, "__path__", spec.submodule_search_locations)
            if locations is not None and tuple(Path(p).resolve() for p in locations) != (directory,):
                raise ValueError("target provider imports do not match the admitted pack")
            if spec.origin is None and locations is not None and parent != name:
                continue
            expected = directory / "__init__.py" if locations is not None else directory.with_suffix(".py")
            if (not spec.origin or Path(spec.origin).resolve() != expected or not expected.is_file()
                    or module is not None and getattr(module, "__file__", None) != str(expected)
                    or locations is None and parent != name):
                raise ValueError("target provider module does not match the admitted pack")
            _require_digest_covered_path(expected, root)

    if contribution.entry.kind == "file":
        _require_digest_covered_path(Path(contribution.entry.target).resolve(), root)
    else:
        verify_module(contribution.entry.target)
    if contribution.api == 1:
        verify_module("astrid.packs.runpod.adapter")
    if previous is not None:
        target = previous
    else:
        machine = registry.entry(contribution, source_digest=digest)
        legacy = importlib.import_module("astrid.packs.runpod.adapter") if contribution.api == 1 else None
        factory = legacy.TargetProviderBindings if legacy else machine.binding
        prefix = kind.upper().replace("-", "_") + "_"
        other_prefixes = tuple(c.key.upper().replace("-", "_") + "_"
                               for c in registry.contributions(POINT, include_experimental=True)
                               if c.key != kind)

        def bind(*, holds, credentials, environ, pack_roots=None):
            if pack_roots is not None and not any(r in (root, root.parent) for r in pack_roots):
                raise ValueError("provider binding is outside the selected roots")
            # Only service settings are environment inputs. Resolve secrets
            # lazily through this contribution's unambiguous namespace.
            def scoped_credentials(name):
                if (not isinstance(name, str) or not re.fullmatch(r"[A-Z][A-Z0-9_]*", name)
                        or not name.startswith(prefix) or name.startswith(other_prefixes)):
                    raise ValueError("credential is outside the selected provider namespace")
                return credentials(name)

            def lease(key, *, stop, lock):
                return holds.lease((identity, key), stop=stop, lock=lock)

            return factory(
                pack_roots=(root,), holds=SimpleNamespace(lease=lease, release=holds.release),
                credentials=scoped_credentials,
                environ={k: environ[k] for k in ("ASTRID_WARM_IDLE_SECONDS",) if k in environ},
            )

        target = SimpleNamespace(
            identity=identity, machine=machine,
            TargetProviderBindings=bind,
            build_host_adapter=legacy.build_host_adapter if legacy else None,
        )
    if contribution.api == 2:
        target.machine.validate_policy(policy)
    return target


def build_target_provider(kind: str, pack_roots: tuple[Path, ...], **context: Any) -> Any:
    """Keep the original adapter factory and support declared machine bindings."""
    target = resolve_target_provider(kind, pack_roots, policy=context.pop("policy", None))
    if target.build_host_adapter is not None:
        return target.build_host_adapter(**context)
    return target.TargetProviderBindings(**context)

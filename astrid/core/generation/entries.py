"""Thin discovery and execution helpers for canonical workflow entries."""
from __future__ import annotations

import json
import logging
import math
from collections.abc import Callable, Mapping, Sequence
from functools import lru_cache
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, Any

from astrid.core.contracts.errors import AstridValueError

if TYPE_CHECKING:
    from astrid.core.generation.workflows import InputRequirements

logger = logging.getLogger(__name__)

# The one set of generation kinds, shared by every entry source.
_KINDS = frozenset({'image', 'video', 'audio'})
# Mode tried first when an entry declares modes but the caller names none, per kind.
_DEFAULT_MODE_CANDIDATES = {'image': ('t2i',), 'video': ('t2v',), 'audio': ('music',)}
# The engine every local workflow declaration runs on. ``describe_entry`` states the same
# default; ``find_entry`` carries it so a resolved entry declares its engine to callers
# such as ``runpod_engine`` without re-deriving it from the source.
WORKFLOW_ENGINE = 'comfyui'


class MissingRequiredEntryInputsError(ValueError):
    """Entry validation failed because one or more required inputs are absent."""


def user_entries() -> list[dict[str, Any]]:
    """Saved entries (``VIBECOMFY_ENTRIES_DIR``), then entries contributed through ``vibecomfy.workflows``."""
    try:
        from vibecomfy.entries import discover_entries
    except ImportError:
        # Workflow contributions are still discoverable as metadata when the
        # optional VibeComfy runtime is not installed. Their public declaration
        # and capability hooks do not require loading a workflow graph.
        return contributed_entries()
    from astrid.sdk.generation import _explicit_workflow_needs
    rows = discover_entries()
    # A raw audio manifest deliberately has no catalog slot. Project the
    # explicit workflow mode from the producer's stable advisory code; keep
    # the persisted manifest and every other readiness need unchanged.
    rows = [{**row, "modes": ["workflow"], "needs": _explicit_workflow_needs(row["needs"])}
            if row.get("kind") == "audio" and not row.get("modes")
            and any(need.get("code") == "audio_mode_unknown" for need in row.get("needs", []))
            else row for row in rows]
    # Keep both owners visible so an unqualified collision fails closed in find_entry.
    return rows + contributed_entries()


def _yaml(path: Path) -> Any:
    import yaml
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def _admitted_workflow_manifests(registry: Any = None) -> set[Path]:
    """The ``vibecomfy.workflows`` manifests the extension registry admits, as resolved paths.

    The registry is the one source of admission: it applies the disabled, quarantined,
    experimental, shadowed and runtime-failure filters. ``contributions`` reads declaration data
    only, so asking it imports no contribution code.
    """
    from astrid.core.generation.workflows import POINT

    return {contribution.path.resolve()
            for contribution in _extension_registry(registry).contributions(POINT)}


def _registry_pack_roots(registry: Any) -> list[Any]:
    """The pack folders of the registry's admitted workflow contributions, as scoped roots.

    Each folder is a one-pack root (``pack.yaml`` is not required here: the registry already
    admitted the manifest), so discovery follows the caller's registry and nothing else.
    """
    from types import SimpleNamespace

    from astrid.core.generation.workflows import POINT

    seen, roots = set(), []
    for contribution in registry.contributions(POINT):
        pack = contribution.path.parents[2]
        if pack not in seen:
            seen.add(pack)
            roots.append(SimpleNamespace(path=pack, scope=contribution.scope, single_pack=True))
    return roots


def contributed_entries(*, exclude: Any = (), registry: Any = None) -> list[dict[str, Any]]:
    """Thin entries of every admitted ``vibecomfy.workflows`` contribution, per pack manifest.

    Reads YAML only (no import, no hook), but offers only what the extension registry admits:
    a manifest it refuses is never offered here, whichever step later resolves the entry.
    With ``registry`` the projection is that registry's admitted contributions, wherever its
    roots are; without one it is the process default's.
    """
    try:
        if registry is None:
            from astrid.core.extensions.scopes import contribution_roots
            roots = contribution_roots()
        else:
            roots = _registry_pack_roots(registry)
    except Exception:  # noqa: BLE001 - best-effort fallback; diagnostic at debug, never a user-facing traceback
        # Contributions are optional; preserve the prior empty projection if discovery fails.
        logger.debug('Could not discover workflow contribution roots', exc_info=True)
        return []
    # Two contributions that share an id
    # but belong to different packs are both kept: each is a distinct, qualified owner, and
    # picking one silently would lose the other. The same pack seen again in a later root
    # is that pack's own override, so it still yields to the first.
    rows, excluded, owned = [], set(exclude), set()
    # Admission is the registry's: a manifest it refuses (disabled, quarantined, experimental or
    # shadowed) is never read, so selection is never offered a contribution the registry refuses.
    admitted = _admitted_workflow_manifests(registry)
    for root in roots:
        path = Path(root.path)
        if not path.is_dir():
            continue
        try:
            packs = (path,) if getattr(root, "single_pack", False) or (path / "pack.yaml").is_file() else tuple(p for p in path.iterdir() if p.is_dir())
        except OSError:
            continue
        for pack in packs:
            folder = pack / "extensions" / "vibecomfy.workflows"
            if not folder.is_dir():
                continue
            for manifest in sorted(folder.glob("*.y*ml")):
                if manifest.resolve() not in admitted:
                    continue
                try:
                    data = _yaml(manifest)
                    ready = (manifest.parent / str(data["ready_root"])).resolve()
                    listed = data.get("entries") or []
                except Exception:  # noqa: BLE001 - best-effort fallback; diagnostic at debug, never a user-facing traceback
                    # A malformed or unavailable third-party manifest is skipped independently.
                    logger.debug('Could not read workflow contribution manifest %s', manifest, exc_info=True)
                    continue
                if not ready.is_relative_to(pack.resolve()):
                    continue
                for raw in listed:
                    if (not isinstance(raw, Mapping) or raw.get("id") in excluded
                            or (pack.name, raw.get("id")) in owned):
                        continue
                    bundle = Path(str(raw.get("bundle", "")))
                    declared = [name for name in ("build", "after_outputs") if data.get(name)]
                    rows.append({"needs": [], "binds": {}, "defaults": {}, **raw,
                                 **({"producer_evidence": dict(data["producer_evidence"])}
                                    if isinstance(data.get("producer_evidence"), Mapping) else {}),
                                 **({"hooks_declared": declared} if declared else {}),
                                 **({"inspect_inputs_declared": True} if data.get("inspect_inputs") else {}),
                                 **({"capabilities_declared": True} if data.get("capabilities") else {}),
                                 "bundle": str(bundle if bundle.is_absolute() else (ready / bundle).resolve()),
                                 "contribution": f"{pack.name}.{manifest.stem}", "contribution_scope": root.scope,
                                 "pack_root": str(pack.resolve())})
                    owned.add((pack.name, raw.get("id")))
    return rows


def entry_owner(row: Mapping[str, Any]) -> str | None:
    """The pack that contributed ``row``; ``None`` for a saved, ready or catalog row."""
    contribution = row.get('contribution')
    return str(contribution).split('.', 1)[0] if contribution else None


def owned_by(row: Mapping[str, Any], owner: str) -> bool:
    """Whether ``row`` is offered by the pack ``owner`` of a qualified pin.

    ``vibecomfy`` is the label a pin carries for a saved or ready entry, and ``known_entries``
    also gives it to every contributed row, so it matches any workflow row.
    """
    return owner == 'vibecomfy' or (entry_owner(row) or 'vibecomfy') == owner


def _ready_entry_rows(entry_id: str | None = None, *, registry: Any = None,
                      before_projection: Callable[[], None] | None = None,
                      load_registry: Callable[[], Any] | None = None) -> list[dict[str, Any]]:
    """Project cheap repository metadata without loading workflow graphs."""
    try:
        # vibecomfy is an optional install (not in the wheel's runtime lock):
        # without it there are simply no ready-template entries, as before.
        from vibecomfy import resources
    except ModuleNotFoundError as exc:
        # Only an absent vibecomfy means "no entries"; a present one at the
        # wrong revision (missing submodule or name) must still fail loudly.
        if exc.name != "vibecomfy":
            raise
        return []
    root = resources.ready_templates_root().parent
    index = resources.template_index()['templates']
    coverage = resources.coverage_manifest()['workflows']
    if before_projection is not None:
        before_projection()
    task_modes = {'text_to_image': 't2i', 'text_to_image_single_frame': 't2i', 'image_to_image': 'i2i', 'image_edit': 'edit',
                  'text_to_video': 't2v', 'image_to_video': 'i2v', 'first_last_frame': 'flf',
                  'first_last_frame_video': 'flf', 'text_to_audio_song': 'music', 'music': 'music',
                  'video_to_audio_foley': 'sfx', 'tts': 'tts',
                  'text_to_speech_custom_voice': 'tts', 'text_to_speech_voice_clone': 'tts',
                  'text_to_speech_voice_design': 'tts'}
    from astrid.core.model_catalog.registry import ModelRegistry
    catalog_by_template = {}
    if registry is None:
        registry = load_registry() if load_registry is not None else ModelRegistry.load_default()
    for model in registry.list_all(include_closed=True):
        for mode, spec in model.modes.items():
            local = spec.backends.get('local')
            if local and local.template:
                catalog_by_template.setdefault((local.template, mode), model.id)
    by_template: dict[str, list[dict[str, Any]]] = {}
    for item in coverage:
        template = item.get('ready_template')
        if isinstance(template, str):
            by_template.setdefault(template, []).append(item)
    rows = []
    for item in index:
        if entry_id is not None and item['id'] != entry_id:
            continue
        candidates = by_template.get(item['id'], [])
        kinds = {row.get('media') for row in candidates if row.get('media') in {'image', 'video', 'audio'}}
        modes = {task_modes[row['task']] for row in candidates if row.get('task') in task_modes}
        # Output declarations are stronger than a directory or broad capability.
        for out in item.get('public_outputs', []):
            value = str(out.get('output_type', '')).lower()
            if 'video' in value or 'vhs_' in value:
                kinds.add('video')
            elif 'audio' in value:
                kinds.add('audio')
            elif 'image' in value:
                kinds.add('image')
        kind = next(iter(kinds)) if len(kinds) == 1 else None
        ambiguity = None if kind and modes else 'kind or mode requires review'
        registry_ids = {catalog_by_template[(item['id'], mode)] for mode in modes
                        if (item['id'], mode) in catalog_by_template}
        custom_nodes = item.get('custom_nodes', [])
        rows.append({'id': item['id'], 'kind': kind, 'modes': sorted(modes),
                     'bundle': str((root / item['path']).resolve()), 'needs': [], 'binds': {},
                     'defaults': {}, 'inputs': item.get('public_inputs', []), 'source': 'ready-template',
                     'requirements': {'custom_nodes': custom_nodes, 'models': []},
                     'model_assets': [],
                     'registry_id': next(iter(registry_ids)) if len(registry_ids) == 1 else None,
                     'ambiguity': ambiguity,
                     **({'license_notice': item['license_notice']} if item.get('license_notice') else {})})
    return rows


def _discover_ready_workflows() -> Any:
    try:
        import vibecomfy  # noqa: F401 - distinguish an absent package from a broken installation
    except ModuleNotFoundError as exc:
        if exc.name != 'vibecomfy':
            raise
        return None
    from vibecomfy.registry.ready import _discover_ready_templates
    return _discover_ready_templates(include_dynamic=False, include_json_references=False)


def _complete_ready_entry(row: dict[str, Any], *, discovery: Any) -> dict[str, Any]:
    """Fill graph-derived fields for one already projected ready entry."""
    from vibecomfy.entries import LOADER_ROLES
    from vibecomfy.errors import ShippedResourceMissingError
    from vibecomfy.model_assets import _referenced_model_values
    from vibecomfy.registry.ready import workflow_from_ready

    try:
        workflow = workflow_from_ready(row['id'], _discovery=discovery)
        # A transient projection of the owning workflow declaration. Never
        # persist or maintain a separate asset list alongside the template.
        model_assets = workflow.metadata.get('model_assets', [])
        needs = [{**ref, 'role': LOADER_ROLES.get(ref['class_type']),
                  **({'ambiguity': 'unknown loader role'} if ref['class_type'] not in LOADER_ROLES else {})}
                 for ref in _referenced_model_values(workflow)]
        binds = {name: name for name in workflow.inputs}
    except ShippedResourceMissingError:
        raise
    except Exception:  # noqa: BLE001 - best-effort fallback; diagnostic at debug, never a user-facing traceback
        logger.debug('Could not load ready workflow metadata for %s', row.get('id'), exc_info=True)
        needs, binds, model_assets = [], {}, []
        row['ambiguity'] = 'ready workflow metadata could not be loaded'
    row.update(needs=needs, binds=binds, model_assets=model_assets)
    row['requirements']['models'] = needs
    return row


def _ready_entries_for(entry_id: str | None = None) -> list[dict[str, Any]]:
    """Project repository metadata and complete each row with workflow metadata."""
    discovery: list[Any] = []
    rows = _ready_entry_rows(entry_id, before_projection=lambda: discovery.append(_discover_ready_workflows()))
    return [_complete_ready_entry(row, discovery=discovery[0]) for row in rows]


def ready_entries() -> list[dict[str, Any]]:
    return _ready_entries_for()


_DEFAULT_READY_ENTRIES = ready_entries
_DEFAULT_READY_ENTRIES_FOR = _ready_entries_for
_DEFAULT_READY_ENTRY_ROWS = _ready_entry_rows


def action_entries(discovery: Any | None = None) -> list[dict[str, Any]]:
    """Project action entry declarations and their authoritative input ports."""
    if discovery is None:
        from astrid.core.pack.discovery import reuse_pack_projection
        return reuse_pack_projection(_discover_action_entries)
    rows = []
    for capability in discovery.actions:
        definition = getattr(capability, "definition", {})
        metadata = definition.get("metadata", {}) if isinstance(definition, dict) else {}
        declaration = metadata.get("generation_entry") if isinstance(metadata, dict) else None
        if not isinstance(declaration, dict):
            continue
        names = declaration.get("inputs")
        ports = {port.name: port for port in capability.inputs}
        local_files = declaration.get("producer_local_inputs", [])
        if (not isinstance(declaration.get("id"), str) or not declaration["id"]
                or declaration.get("kind") not in _KINDS
                or not isinstance(declaration.get("modes"), list)
                or not declaration["modes"]
                or not all(isinstance(mode, str) and mode for mode in declaration["modes"])
                or not isinstance(names, list) or not names
                or any(not isinstance(name, str) or name not in ports for name in names)
                or len(names) != len(set(names))
                or not isinstance(local_files, list)
                or any(not isinstance(name, str) or name not in names
                       or _input_type(ports[name].type) != "file" for name in local_files)
                or len(local_files) != len(set(local_files))):
            raise ValueError(f"invalid generation entry declaration on {capability.id!r}")
        rows.append({"id": declaration["id"], "kind": declaration["kind"],
                     "modes": list(declaration["modes"]), "action": capability.id,
                     "inputs": [{"name": ports[name].name, "type": ports[name].type,
                                 "required": ports[name].required,
                                 "description": ports[name].description,
                                 **({"file_custody": "producer_local"} if name in local_files else {}),
                                 **_declared_default({"type": ports[name].type,
                                     "default": getattr(ports[name], "default", None)})} for name in names],
                     "requirements": declaration.get("requirements"),
                     "isolation_requirements": definition.get("isolation", {}).get("requirements", [])})
    return rows


def _discover_action_entries() -> list[dict[str, Any]]:
    from astrid.sdk.invocation import discover
    return action_entries(discover())


def bundle_path(entry: dict[str, Any]) -> Path:
    path = Path(entry['bundle']).expanduser()
    return path / 'workflow.py' if path.is_dir() else path


def find_entry(entry_id: str, *, owner: str | None = None,
               _discovery: _EntryDiscovery | None = None) -> dict[str, Any] | None:
    """The one entry ``entry_id`` names; ``owner`` is the pack a qualified pin names, if any.

    Two packs may contribute one short id. Without ``owner`` that is ambiguous and refused;
    with it, only that pack's row matches, so the pin's owner is never swapped for another.

    Packs are admitted once for this lookup: the nested scope is a no-op inside a
    caller-owned scope, so a scoped generation request keeps its single walk and
    observable edits; a standalone lookup gains the same one-walk bound without
    retaining the inventory after it returns.
    """
    from astrid.core.pack.discovery import pack_discovery_scope

    with pack_discovery_scope():
        return _find_entry(entry_id, owner=owner, _discovery=_discovery)


def _find_entry(entry_id: str, *, owner: str | None = None,
                _discovery: _EntryDiscovery | None = None) -> dict[str, Any] | None:
    users = _discovery.users() if _discovery is not None else user_entries()
    declared = _discovery.actions() if _discovery is not None else action_entries()
    matches = [entry for entry in users if entry['id'] == entry_id
               and (owner is None or owned_by(entry, owner))]
    actions = [entry for entry in declared if entry['id'] == entry_id]

    def ready_rows():
        if _discovery is not None:
            return _discovery.ready_for(entry_id)
        return _ready_entries_for(entry_id)

    if actions:
        ready = ready_rows()
        from astrid.core.model_catalog.registry import ModelRegistry
        try:
            catalog = _discovery.registry if _discovery is not None else ModelRegistry.load_default()
            catalog.get(entry_id)
        except KeyError:
            catalog_match = False
        else:
            catalog_match = True
        if len(actions) != 1 or matches or ready or catalog_match:
            raise ValueError(f'ambiguous generation entry {entry_id!r}')
        return actions[0]
    if len(matches) > 1:
        raise ValueError(f'ambiguous workflow entry {entry_id!r}')
    if matches:
        return {**matches[0], 'source': 'user-entry', 'engine': WORKFLOW_ENGINE}
    row = next(iter(ready_rows()), None)
    # A resolved local workflow entry declares its engine, so callers never re-derive it
    # from a source that is not present on a real row (``describe_entry`` states the same).
    return None if row is None else {**row, 'engine': WORKFLOW_ENGINE}


def _input_type(value: Any) -> str:
    """Normalize declaration spellings, without inferring a missing contract."""
    token = str(value or 'unknown').lower()
    return {'int': 'integer', 'float': 'number', 'bool': 'boolean',
            'str': 'string', 'text': 'string', 'path': 'file',
            'choice': 'string', 'combo': 'string',
            'files': 'file_map', 'file-map': 'file_map'}.get(token, token)


def _declared_default(port: dict[str, Any]) -> dict[str, Any]:
    value = port.get('default')
    if value is None or value == '':
        return {}
    kind = _input_type(port.get('type'))
    if isinstance(value, str):
        try:
            if kind == 'integer':
                value = int(value)
            elif kind == 'number':
                value = float(value)
            elif kind == 'boolean' and value.lower() in {'true', 'false'}:
                value = value.lower() == 'true'
        except ValueError:
            return {}
    return {'default': value}


def _catalog_inputs(kind: str, spec: Any, mode: str | None = None) -> list[dict[str, Any]]:
    """Mode membership comes from the catalog; scalar metadata from action ports."""
    import yaml

    from astrid.core.pack.loader import packs_root
    declarations = yaml.safe_load((packs_root() / 'generation' / 'pack.yaml').read_text())
    actions = declarations['actions']
    primary = actions[f'generate_{kind}']['inputs']
    ports = {port['name']: port for action in actions.values()
             for port in action.get('inputs', [])}
    ports.update({port['name']: port for port in primary})
    result = []
    for name in spec.supports:
        port = ports.get(name, {})
        result.append({'name': name, 'type': _input_type(port.get('type')),
                       'required': name in spec.requires,
                       **_declared_default(port),
                       **{key: port[key] for key in ('description', 'choices', 'min', 'max') if key in port}})
    backend = spec.backends.get('local')
    if backend is not None and backend.template:
        from astrid.core.generation.backends.vibecomfy import _load_pinned_catalog_workflow
        try:
            workflow = _load_pinned_catalog_workflow(backend)
        except (ImportError, OSError, ValueError, KeyError):
            return result  # retained declared inputs remain useful offline
        fields = _workflow_inputs({'binds': _entry_bindings(workflow, None, mode or 'workflow', backend.param_map), 'defaults': {}}, mode or 'workflow', workflow=workflow)
        for row in fields:
            if {row['name'], *row.get('aliases', ())} & set(spec.requires):
                row['required'] = True
                row['_explicit_required'] = True
        # Legacy count=1 is an admission control, not another writable widget.
        fields.extend({**row, '_hidden': True} for row in result if row['name'] == 'count')
        return fields
    return result


def _ready_ids() -> set[str]:
    """Read identities without building unrelated workflows; empty without the optional VibeComfy."""
    try:
        from vibecomfy import resources
    except ModuleNotFoundError as exc:
        if exc.name != 'vibecomfy':
            raise
        return set()
    return {item['id'] for item in resources.template_index()['templates']}


def declared_source_member(workflow: Any) -> str | None:
    """The bundle member the workflow metadata declares as its source, if any.

    Mirrors the snapshot reader in ``astrid.sdk.generation``: a declared
    member is required evidence, not an optional adjacent convenience file.
    """
    metadata = getattr(workflow, 'metadata', None)
    if not isinstance(metadata, Mapping):
        return None
    declared = (metadata.get('source_workflow_path') or metadata.get('source_path')
                or metadata.get('source_workflow'))
    return str(declared) if declared else None


def require_declared_source_member(workflow: Any, bundle_dir: Path) -> None:
    """Refuse a staged bundle that lacks the source member it declares.

    VibeComfy's entry writer emits only ``workflow.py``/``workflow.vibe.json``
    for a Python source bundle, dropping a sibling ``source.json`` that the
    emitted metadata still declares. Loading alone does not notice; the
    generation snapshot reader requires the declared member and fails.
    Publication must fail with that reason instead of installing a revision
    no later read can use.
    """
    declared = declared_source_member(workflow)
    if declared is None:
        return
    archive = Path(declared)
    if not archive.is_absolute():
        if archive.parts and archive.parts[0] == 'ready_templates':
            from vibecomfy.registry.ready import repo_ready_template_root
            archive = repo_ready_template_root().parent / archive
        else:
            archive = Path(bundle_dir) / archive
    if not archive.is_file():
        raise ValueError(
            f"workflow bundle declares source member {declared!r} but it is "
            f"missing from the staged bundle at {archive}; refusing to "
            "publish an entry revision that cannot be read")


def _load_entry_workflow(entry: dict[str, Any]) -> Any:
    from vibecomfy.schema import get_authoring_schema_provider
    from vibecomfy.security.provenance import Provenance
    from vibecomfy.workflow_bundle import load_bundle
    return load_bundle(bundle_path(entry), trust=Provenance.USER_CONFIRMED,
                       schema_provider=get_authoring_schema_provider(on_demand_schemas=False)).workflow


def _entry_bindings(workflow: Any, binds: dict[str, Any] | None, mode: str,
                    param_map: dict[str, str] | None = None) -> dict[str, Any]:
    """Use the executor's existing canonical-to-public workflow translation."""
    from astrid.core.generation.backends.vibecomfy import VibeComfyBackend
    mapping = dict(binds if binds is not None else {name: name for name in workflow.inputs})
    translation = param_map or VibeComfyBackend.DEFAULT_PARAM_MAP.get(mode, {})
    for canonical, public in translation.items():
        if canonical not in mapping and public in mapping:
            mapping[canonical] = mapping[public]
    if mode == 'workflow' and 'audio_ref' not in mapping:
        # The convenience flag must name one declared audio port, never choose
        # arbitrarily between two media loaders or replace an explicit bind.
        audio = {spec.name for spec in workflow.inputs.values()
                 if spec.media_semantics == 'audio'}
        if len(audio) == 1:
            name = next(iter(audio))
            if name in mapping:
                mapping['audio_ref'] = mapping[name]
    return mapping


def _workflow_inputs(entry: dict[str, Any], mode: str, *, workflow: Any) -> list[dict[str, Any]]:
    from vibecomfy.entries import media_loader_kind
    # Registered names are authoritative. Entry/common spellings are accepted
    # internally, but never add alias metadata to the public inventory.
    mapping = _entry_bindings(workflow, {**{name: name for name in workflow.inputs},
                                       **entry.get('binds', {})}, mode)
    mapping.update(_writable_node_bindings(workflow))
    fields: dict[tuple[str, str], dict[str, Any]] = {}
    defaults = entry.get('defaults', {})
    for name, target in mapping.items():
        candidate = workflow._resolve_input(target) if isinstance(target, str) else None
        if candidate is not None and _linked(workflow, candidate.node_id, candidate.field):
            continue
        public = _resolve_binding(workflow, name, target)
        spec = workflow.inputs[public]
        identity = (spec.node_id, spec.field)
        if identity in fields:
            fields[identity].setdefault('aliases', []).append(name)
            continue
        aliases = sorted(set((public, *getattr(spec, 'aliases', ()))) - {name})
        kind = _input_type(spec.type)
        node = workflow.nodes.get(str(spec.node_id))
        # Explicit media semantics declare a string reference that is staged
        # separately (pre-main). Native media pickers otherwise carry local
        # filenames at the public boundary (PINS). Link sockets on arbitrary
        # nodes retain their declared media type and fail closed.
        if kind == 'image' and spec.media_semantics == 'image':
            kind = 'string'
        elif media_loader_kind(getattr(node, 'class_type', ''), spec.field):
            kind = 'file'
        if kind == 'unknown':
            # InputSpec defaults and the bound widget are declared workflow
            # values, so their primitive shape is an authoritative fallback.
            for value in (defaults.get(name), spec.default, spec.value):
                primitive = {bool: 'boolean', int: 'integer', float: 'number', str: 'string'}.get(type(value))
                if primitive is not None:
                    kind = primitive
                    break
        row = {'name': name, 'type': kind, 'required': spec.required,
               'default': defaults.get(name, spec.default), '_binding': identity}
        for spelling, binding in mapping.items():
            if binding == target and spelling in defaults:
                row['default'] = defaults[spelling]
        if aliases:
            row['aliases'] = aliases
        if spec.media_semantics:
            row['media_semantics'] = spec.media_semantics
        limits = getattr(spec, 'range', None)
        if isinstance(limits, Mapping):
            row.update({key: limits[key] for key in ('choices', 'min', 'max') if key in limits})
        elif limits is not None:
            row['range'] = limits
        fields[identity] = row
    # Canonical metadata must be JSON representable; report unsupported values
    # rather than silently manufacturing a schema from Python repr strings.
    result = list(fields.values())
    try:
        json.dumps(result, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise ValueError('workflow input metadata is not JSON representable') from exc
    return result


def _schema_provider():
    from vibecomfy.schema import get_authoring_schema_provider
    return get_authoring_schema_provider(on_demand_schemas=False)


def _linked(workflow: Any, node_id: str, field: str) -> bool:
    return any(str(edge.to_node) == str(node_id) and edge.to_input == field
               for edge in workflow.edges)


# ComfyUI spells a choice widget COMBO (live /object_info) while VibeComfy templates retain it
# as CHOICE or ENUM; all three name the same value channel.
_CHOICE_SOCKET_TYPES = frozenset({'COMBO', 'CHOICE', 'ENUM'})


def _binding_type(node: Any, field: str, provider_type: Any) -> Any:
    """The public type for a writable node field: the node's own retained socket type when the
    schema provider names the same choice channel with another spelling, else the provider's."""
    names = getattr(node, 'native_input_names', None) or ()
    types = getattr(node, 'native_input_types', None) or ()
    native = types[list(names).index(field)] if field in names and list(names).index(field) < len(types) else None
    if (isinstance(native, str) and isinstance(provider_type, str)
            and native.upper() in _CHOICE_SOCKET_TYPES and provider_type.upper() in _CHOICE_SOCKET_TYPES):
        return native
    return provider_type


def _writable_node_bindings(workflow: Any, provider: Any = None) -> dict[str, str]:
    """Expose schema-backed literals through Vibe's existing validated binding.

    Missing schema leaves registered inputs usable; it grants no additional
    writable fields. No native imports, target probes or schema installation.
    """
    provider = provider or _schema_provider()
    registered = {(str(spec.node_id), spec.field) for spec in workflow.inputs.values()}
    bindings = {}
    for node_id, node in workflow.nodes.items():
        schema = provider.get_schema(node.class_type)
        if schema is None:
            continue
        for field, spec in schema.inputs.items():
            if (field.startswith('_') or _linked(workflow, node_id, field)
                    or field not in node.inputs and field not in node.widgets):
                continue
            kind = _input_type(spec.type)
            if kind not in {'string', 'integer', 'number', 'boolean', 'json', 'array', 'object'}:
                continue
            name = f'node:{node_id}.{field}'
            # Also accept the exact node spelling of a registered public input;
            # it resolves to the same identity for conflict rejection.
            if (str(node_id), field) in registered:
                continue
            value = node.inputs.get(field, node.widgets.get(field))
            limits = {key: getattr(spec, key) for key in ('choices', 'min', 'max')
                      if getattr(spec, key, None) is not None}
            workflow.register_input(name, str(node_id), field, value,
                                    type=_binding_type(node, field, spec.type), default=spec.default,
                                    range=limits)
            bindings[name] = name
    return bindings


def input_inventory(fields: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The single public row shape; native constraints remain internal."""
    return [{'name': field['name'], 'type': field['type'], 'default': field.get('default')}
            for field in fields if not field.get('_hidden')]


def public_description(description: dict[str, Any]) -> dict[str, Any]:
    return {**description, 'inputs': input_inventory(description['inputs']),
            **({'mode_descriptions': {mode: {**row, 'inputs': input_inventory(row['inputs'])}
                                      for mode, row in description['mode_descriptions'].items()}}
               if 'mode_descriptions' in description else {})}


def merge_input_values(*sources: Mapping[str, Any], assignments=()) -> dict[str, Any]:
    """Merge supplied controls without last-wins behavior, before admission."""
    result = {}
    for source in sources:
        if not isinstance(source, Mapping):
            raise ValueError('inputs must be an object')
        for name, value in source.items():
            if not isinstance(name, str) or not name:
                raise ValueError('input names must be nonempty strings')
            if name in result:
                raise ValueError(f'duplicate input values: {name}')
            result[name] = value
    for assignment in assignments:
        if not isinstance(assignment, str) or '=' not in assignment:
            raise ValueError('--input requires name=value')
        name, raw = assignment.split('=', 1)
        if not name:
            raise ValueError('--input requires a nonempty name')
        if name in result:
            raise ValueError(f'duplicate input values: {name}')
        try:
            value = json.loads(raw)
        except ValueError:
            value = raw
        result[name] = value
    return result


def _declared_inputs(entry: Mapping[str, Any]) -> list[dict[str, Any]]:
    """An entry's declared ``inputs`` as ports: name, normalized type, required, description."""
    return [{**port, 'type': _input_type(port.get('type')), 'required': bool(port.get('required', False))}
            for port in entry['inputs']]


def describe_entry(entry_id: str, mode: str | None = None, *, registry: Any = None,
                   _native: bool = False, _discovery: _EntryDiscovery | None = None,
                   intent: bool = False) -> dict[str, Any]:
    """Project the shared entry contract using local declarations only.

    No target inventory, readiness checks, Runtime client, provider or installer
    is involved. Multi-mode callers select a mode or inspect mode_descriptions.
    """
    if registry is None:
        from astrid.core.model_catalog.registry import ModelRegistry
        registry = ModelRegistry.load_default()
    try:
        catalog = registry.get(entry_id)
    except KeyError:
        catalog = None
    users = [row for row in (_discovery.users() if _discovery is not None else user_entries()) if row['id'] == entry_id]
    actions = [row for row in (_discovery.actions() if _discovery is not None else action_entries()) if row['id'] == entry_id]
    if len(users) > 1 or len(actions) > 1 or (actions and (users or catalog or entry_id in _ready_ids())):
        raise ValueError(f'ambiguous generation entry {entry_id!r}')
    if actions:
        entry = actions[0]
        base = {key: entry[key] for key in ('id', 'kind', 'action', 'isolation_requirements') if key in entry}
        base['requirements'] = None
        base['source'] = 'action'
        base['engine'] = None
        modes = entry['modes']
        schemas = {name: [{**port, 'type': _input_type(port.get('type'))} for port in entry['inputs']]
                   for name in modes}
    elif users or catalog is None:
        matches = users or (_discovery.ready_for(entry_id) if _discovery is not None
                            else _ready_entries_for(entry_id))
        if len(matches) != 1:
            raise ValueError(f'unknown generation entry {entry_id!r}')
        entry = {**matches[0], 'source': 'user-entry' if users else 'ready-template'}
        modes = entry['modes']
        if not modes or entry.get('kind') not in _KINDS:
            raise ValueError(f'entry {entry_id!r} kind or mode requires review')
        base = {'id': entry_id, 'kind': entry['kind'], 'source': 'workflow', 'engine': WORKFLOW_ENGINE,
                **({'default_mode': entry['default_mode']} if entry.get('default_mode') in modes else {}),
                **({'license_notice': entry['license_notice']} if entry.get('license_notice') else {})}
        if entry.get('inputs') and entry.get('contribution'):
            # The entry declares its own inputs (a contribution whose build picks the graph): the
            # bundle's widgets are not its interface.
            schemas = {name: _declared_inputs(entry) for name in modes}
        else:
            workflow = _load_entry_workflow(entry)
            schemas = {name: _workflow_inputs(entry, name, workflow=workflow) for name in modes}
    else:
        modes = list(catalog.modes)
        base = {'id': entry_id, 'kind': catalog.modality, 'source': 'catalog',
                'engine': WORKFLOW_ENGINE if any('local' in spec.backends for spec in catalog.modes.values()) else None}
        schemas = {name: _catalog_inputs(catalog.modality, spec, name) for name, spec in catalog.modes.items()}
    if mode is not None and mode not in modes:
        raise ValueError(f'entry {entry_id!r} does not support mode {mode!r}')
    selected = mode or (modes[0] if len(modes) == 1 else None)
    description = {**base, 'modes': list(modes), 'mode': selected,
            'inputs': schemas[selected] if selected is not None else [],
            'mode_descriptions': {name: {'mode': name, 'inputs': fields} for name, fields in schemas.items()}}
    from astrid.core.generation.availability import (
        availability_declaration,
        availability_projection,
        entry_availability,
        model_availability,
    )
    declaration = availability_declaration()
    for name, row in description['mode_descriptions'].items():
        if base['source'] == 'catalog':
            backends = {backend: availability_projection(model_availability(entry_id, name, backend, declaration=declaration))
                        for backend in catalog.modes[name].backends}
            row['backends'] = backends
            projection = next((item for item in backends.values() if item['availability'] == 'available'),
                              next(iter(backends.values()), availability_projection({'available': True})))
        else:
            projection = availability_projection(entry_availability(entry, name, declaration=declaration))
        row.update(projection)
    rows = description['mode_descriptions']
    projection = rows[selected] if selected is not None else next(
        (row for row in rows.values() if row['availability'] == 'available'),
        next(iter(rows.values()), availability_projection({'available': True})))
    description.update({key: projection[key] for key in ('availability', 'reason', 'fix')})
    if base['source'] == 'workflow' and entry.get('capabilities_declared'):
        if intent:
            description.update(_entry_capabilities(entry, intent=True))
        else:
            description['capabilities'] = _entry_capabilities(entry)
    elif intent:
        description['intent_index'] = []
    return description if _native else public_description(description)


# The data-only point that lets one author entry bind two or more explicit native
# implementations by qualified entry reference (Plan 17 PG17-1).
GROUPED_ENTRIES_POINT = 'generation.grouped_entries'


def _extension_registry(registry: Any) -> Any:
    """The extension registry a grouped-entry read uses; the process default when none is given."""
    if registry is not None:
        return registry
    from astrid.core.extensions.registry import ExtensionRegistry
    return ExtensionRegistry().load()


def grouped_entries(*, registry: Any = None) -> list[dict[str, Any]]:
    """Every ``generation.grouped_entries`` declaration, in contribution order.

    Reads the registry's validated data fields only: no contribution code is imported
    and no workflow graph is loaded. ``contribution`` and ``pack`` name the manifest
    the row came from.
    """
    rows = []
    for contribution in _extension_registry(registry).contributions(GROUPED_ENTRIES_POINT):
        for raw in contribution.fields.get('entries') or ():
            rows.append({**raw, 'contribution': contribution.id, 'pack': contribution.pack,
                         'ref': contribution.ref})
    return rows


def _pack_engines(registry: Any) -> dict[str, str]:
    """The one engine each pack owns, named by its admitted ``generation.engine`` contribution."""
    engines: dict[str, str] = {}
    for contribution in registry.contributions('generation.engine'):
        engines.setdefault(contribution.pack, contribution.id.rsplit('.', 1)[-1])
    return engines


def _implementation_engine(description: Mapping[str, Any], *, engines: Mapping[str, str]) -> str | None:
    """An implementation's engine, derived from its resolved target entry.

    A workflow entry declares its own engine. An action-backed entry names the pack
    that owns the action, which is the pack that declares the engine contribution.
    """
    declared = description.get('engine')
    if declared:
        return str(declared)
    action = description.get('action')
    return engines.get(str(action).split('.', 1)[0]) if action else None


def _implementation_model(description: Mapping[str, Any], *, entry_id: str) -> str:
    """The model an implementation's resolved target runs, derived from that declaration.

    A native entry names the model it runs as one of its own inputs (``wan2gp.generate_video``
    declares ``model`` defaulting to ``wan-2.2``), so its entry id is not the model a reader needs.
    A workflow entry is its own model identity: the catalog model a ready template binds
    (``registry_id``) when it has one, else the entry id it is reached by. Nothing here loads a
    graph or probes a target; the declaration decides.
    """
    for row in (description.get('mode_descriptions') or {'': {'inputs': description.get('inputs') or []}}).values():
        for port in row.get('inputs') or ():
            if port.get('name') == 'model':
                declared = port.get('default')
                if isinstance(declared, str) and declared:
                    return declared
    return str(description.get('registry_id') or entry_id)


def _declared_ports(description: Mapping[str, Any]) -> dict[str, str]:
    """Every port the target entry declares, across its modes, as name -> normalized type."""
    ports: dict[str, str] = {}
    for row in description['mode_descriptions'].values():
        for port in row['inputs']:
            ports.setdefault(port['name'], _input_type(port.get('type')))
    return ports


def resolve_grouped_entry(entry_id: str, *, registry: Any = None, mode: str | None = None,
                          pack: str | None = None, _discovery: _EntryDiscovery | None = None) -> dict[str, Any]:
    """One grouped entry with each implementation resolved to its qualified native entry.

    ``registry`` is the extension registry the declarations are read from. ``pack`` names the
    owner when several packs declare ``entry_id``; without it that is refused as ambiguous.
    Refuses a duplicate implementation id, an implementation whose ``entry`` does not resolve,
    and an input binding whose target port type differs from the declared type.
    """
    registry = _extension_registry(registry)
    # One discovery serves every target, so the action and workflow inventories are read once.
    discovery = _discovery or _EntryDiscovery()
    matches = [row for row in grouped_entries(registry=registry)
               if row['id'] == entry_id and (pack is None or row['pack'] == pack)]
    if len(matches) > 1:
        raise ValueError(f'ambiguous grouped entry {entry_id!r}: offered by '
                         + ', '.join(sorted(row['pack'] for row in matches)))
    if len(matches) != 1:
        raise ValueError(f'unknown grouped entry {entry_id!r}')
    row = matches[0]
    declared = {port['name']: _input_type(port.get('type')) for port in row.get('inputs') or ()}
    engines = _pack_engines(registry)
    seen_ids: set[str] = set()
    seen_targets: set[str] = set()
    implementations = []
    for raw in row['implementations']:
        name, target = raw['id'], raw['entry']
        if name in seen_ids:
            raise ValueError(f'grouped entry {entry_id!r} repeats implementation {name!r}')
        if target in seen_targets:
            raise ValueError(f'grouped entry {entry_id!r} binds target {target!r} twice')
        seen_ids.add(name)
        seen_targets.add(target)
        try:
            description = describe_entry(target, mode=mode, _native=True, _discovery=discovery)
        except (ValueError, KeyError) as exc:
            raise ValueError(f'grouped entry {entry_id!r} implementation {name!r} '
                             f'cannot resolve target {target!r}: {exc}') from exc
        ports = _declared_ports(description)
        bindings = {}
        for port_name, target_port in raw['inputs'].items():
            if port_name not in declared:
                raise ValueError(f'grouped entry {entry_id!r} implementation {name!r} binds '
                                 f'undeclared input {port_name!r}')
            if target_port not in ports:
                raise ValueError(f'grouped entry {entry_id!r} implementation {name!r} binds '
                                 f'{port_name!r} to undeclared target input {target_port!r}')
            if ports[target_port] != declared[port_name]:
                raise ValueError(f'grouped entry {entry_id!r} implementation {name!r} binds '
                                 f'{port_name!r} ({declared[port_name]}) to {target_port!r} '
                                 f'({ports[target_port]})')
            bindings[port_name] = target_port
        implementations.append({'id': name, 'entry': target,
                                'engine': _implementation_engine(description, engines=engines),
                                'model': _implementation_model(description, entry_id=target),
                                'mode': description.get('mode'), 'bindings': bindings,
                                'availability': description.get('availability'),
                                'reason': description.get('reason'), 'fix': description.get('fix')})
    return {'id': entry_id, 'pack': row['pack'], 'contribution': row['contribution'], 'ref': row['ref'],
            'kind': row['kind'], 'modes': list(row['modes']),
            'inputs': list(row.get('inputs') or ()), 'implementations': implementations}


# One selection serves ``generate list``, ``describe``, a dry run and the submission that follows
# (Plan 17 PG17-2). It is resolved here once and carried as data, so no later step re-derives it
# from a short id and lands on another owner.
GROUPED_SEPARATOR = '@'


def _selection_refusal(code: str, message: str, *, options: Sequence[str] = (), fix: str | None = None):
    from astrid.core.contracts.errors import AstridError
    return AstridError(message, code=code, valid_options=list(options), fix=fix)


def _content_seal(path: Path) -> str:
    """The digest of one file's exact content; a file that cannot be read seals as its own token."""
    import hashlib
    try:
        return 'sha256:' + hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return 'unreadable'


def _bundle_seal(entry: str, *, discovery: _EntryDiscovery, registry: Any = None) -> dict[str, str]:
    """The seal of the workflow bundle ``entry`` binds: the manifest that declares it and its graph.

    The target of a selected implementation is an ordinary workflow entry, and its graph is a file an
    author can edit after a preview. Sealing that exact content, and the ``vibecomfy.workflows``
    manifest that declares it, is what lets :func:`select_grouped` refuse a preview whose graph was
    replaced rather than load the new one. An action-backed or catalog entry binds no bundle of its
    own and seals empty.
    """
    row = next((row for row in discovery.users() if row['id'] == entry), None)
    if row is None or not row.get('bundle'):
        return {}
    seal = {'graph': _content_seal(bundle_path(row))}
    declared = row.get('contribution')
    manifest = next((item for item in _extension_registry(registry).contributions('vibecomfy.workflows')
                     if item.id == declared), None) if declared else None
    if manifest is not None:
        seal['manifest'] = _content_seal(manifest.path)
    return seal


def _selection_digest(selection: Mapping[str, Any]) -> str:
    """The digest of what was selected: owner, manifest revision, implementation, target, bindings and bundle."""
    import hashlib
    body = {key: selection[key] for key in ('tool', 'pack', 'ref', 'implementation', 'entry', 'engine',
                                            'mode', 'bindings', 'bundle')}
    return 'sha256:' + hashlib.sha256(
        json.dumps(body, sort_keys=True, separators=(',', ':')).encode('utf-8')).hexdigest()


def split_grouped_selector(selector: str) -> tuple[str, str | None]:
    """``TOOL`` or ``TOOL@IMPLEMENTATION`` as ``(tool, implementation or None)``."""
    tool, _, named = selector.partition(GROUPED_SEPARATOR)
    return tool, named or None


def grouped_rows_for(selector: str, *, registry: Any = None, pack: str | None = None) -> list[dict[str, Any]]:
    """Every grouped declaration the selector's tool names, one per owning pack."""
    tool, _ = split_grouped_selector(selector)
    return [row for row in grouped_entries(registry=registry)
            if row['id'] == tool and (pack is None or row['pack'] == pack)]


def _slot_modes(row: Mapping[str, Any], mode: str | None) -> list[str]:
    return [mode] if mode is not None else list(row['modes'])


def _pinned_owners(row: Mapping[str, Any], mode: str | None, pins: Mapping[str, Any]) -> set[str]:
    """The packs a slot pin names for this tool's id, in any slot of the tool's kind and modes."""
    owners = set()
    for name in _slot_modes(row, mode):
        pin = pins.get(f"{row['kind']}.{name}")
        if isinstance(pin, Mapping) and pin.get('entry') == row['id'] and pin.get('pack'):
            owners.add(str(pin['pack']))
    return owners


def _names_an_ordinary_entry(tool: str, *, discovery: _EntryDiscovery) -> bool:
    """Whether an id other than a grouped tool already answers to ``tool``.

    Every namespace an id can belong to is consulted: the saved, contributed and action entries
    discovery reports, a catalog model through the request's own model registry, and a ready
    template through its index. A grouped tool sharing an id with any of them would otherwise
    answer an explicit ``entry=`` or ``model=`` request for that ordinary entry, so the request
    refuses rather than silently choosing the tool (R1.3).
    """
    if any(row['id'] == tool for row in (*discovery.users(), *discovery.actions())):
        return True
    try:
        discovery.registry.get(tool)
    except KeyError:
        pass
    else:
        return True
    return tool in _ready_ids()


def _own_tool(selector: str, *, kind: str, mode: str | None, registry: Any,
              pins: Mapping[str, Any], pack: str | None, discovery: _EntryDiscovery) -> dict[str, Any]:
    """The one declaration an explicit selector names.

    A pin that names an owner for the tool's own slot is kept exactly: another pack's tool with
    the same short id is never substituted for it, and a pin whose owner no longer offers the
    tool refuses rather than falling back. An id that already names a catalog model, a ready
    template, a saved or contributed workflow entry or an action entry is never answered by a
    grouped tool, whichever selector named it; the request refuses and says what collided.
    """
    tool, _ = split_grouped_selector(selector)
    rows = grouped_rows_for(selector, registry=registry)
    if not rows:
        raise _selection_refusal('generation_selection_unknown', f'unknown grouped entry {tool!r}')
    if _names_an_ordinary_entry(tool, discovery=discovery):
        raise _selection_refusal(
            'generation_selection_ambiguous',
            f'entry {tool!r} names both a grouped tool and an ordinary entry; nothing was chosen',
            options=[f'{row["pack"]}/{tool}' for row in rows],
            fix='rename the grouped tool or the ordinary entry so one id names one thing')
    mismatched = [row for row in rows if row['kind'] != kind]
    if mismatched and len(mismatched) == len(rows):
        raise _selection_refusal('generation_selection_conflict',
                                 f'entry {tool!r} is a {rows[0]["kind"]} tool, not {kind}',
                                 fix=f'astrid generate {rows[0]["kind"]} --entry {tool}')
    rows = [row for row in rows if row['kind'] == kind]
    pinned = set().union(*(_pinned_owners(row, mode, pins) for row in rows))
    offered = {row['pack'] for row in rows}
    if pack is not None:
        owners = {pack}
    elif pinned:
        owners = pinned
    else:
        owners = offered
    if pinned and not pinned & offered:
        raise _selection_refusal(
            'generation_selection_stale',
            f'the pinned owner of {tool!r} ({", ".join(sorted(pinned))}) no longer offers it; '
            'nothing else was substituted',
            options=sorted(f'{owner}/{tool}' for owner in offered),
            fix=f'astrid generate defaults unset {kind} {mode or rows[0]["modes"][0]}')
    chosen = [row for row in rows if row['pack'] in owners]
    if len(chosen) > 1 or not chosen:
        raise _selection_refusal(
            'generation_selection_ambiguous',
            f'entry {tool!r} is offered by several packs: {", ".join(sorted(offered))}; none is pinned',
            options=sorted(f'{owner}/{tool}' for owner in offered),
            fix=f'astrid generate defaults set {kind} {mode or rows[0]["modes"][0]} {tool} --pack PACK')
    return chosen[0]


def _choose_implementation(resolved: Mapping[str, Any], *, named: str | None,
                           engine: str | None) -> tuple[dict[str, Any], str]:
    tool = resolved['id']
    implementations = resolved['implementations']
    choices = [f'{tool}{GROUPED_SEPARATOR}{item["id"]}' for item in implementations]
    if named is not None:
        chosen = next((item for item in implementations if item['id'] == named), None)
        if chosen is None:
            raise _selection_refusal('generation_selection_unknown',
                                     f'tool {tool!r} has no implementation {named!r}', options=choices,
                                     fix=f'astrid generate describe --entry {tool}')
        if engine is not None and chosen['engine'] != engine:
            raise _selection_refusal(
                'generation_selection_conflict',
                f'implementation {named!r} of {tool!r} runs on {chosen["engine"]!r}, not {engine!r}',
                options=choices, fix=f'drop --engine, or name an implementation that runs on {engine}')
        return chosen, 'named'
    pool = [item for item in implementations if item['availability'] == 'available'
            and (engine is None or item['engine'] == engine)]
    if not pool:
        reasons = '; '.join(f'{item["id"]}: {item["reason"] or "not available"}' for item in implementations
                            if engine is None or item['engine'] == engine)
        raise _selection_refusal(
            'generation_route_unqualified',
            f'no implementation of {tool!r} qualifies' + (f' on engine {engine!r}' if engine else '')
            + (f' ({reasons})' if reasons else ''), options=choices,
            fix=f'astrid generate describe --entry {tool}')
    if len(pool) > 1:
        raise _selection_refusal(
            'generation_selection_ambiguous',
            f'{len(pool)} implementations of {tool!r} qualify and none is chosen: ' + ', '.join(choices),
            options=[f'{tool}{GROUPED_SEPARATOR}{item["id"]}' for item in pool],
            fix=f'name one, for example --entry {tool}{GROUPED_SEPARATOR}{pool[0]["id"]}')
    return pool[0], ('engine' if engine else 'only qualifying')


def _selection_mode(row: Mapping[str, Any], kind: str, mode: str | None) -> str | None:
    if mode is not None:
        if mode not in row['modes']:
            raise _selection_refusal('generation_selection_conflict',
                                     f'entry {row["id"]!r} does not support mode {mode!r}',
                                     options=row['modes'],
                                     fix=f'use one of the modes {row["id"]!r} supports: '
                                         f'{", ".join(row["modes"])}')
        return mode
    if len(row['modes']) == 1:
        return row['modes'][0]
    return next((name for name in _DEFAULT_MODE_CANDIDATES[kind] if name in row['modes']), None)


def build_selection(row: Mapping[str, Any], *, named: str | None = None, engine: str | None = None,
                    mode: str | None = None, registry: Any = None, source: str = 'explicit',
                    _discovery: _EntryDiscovery | None = None,
                    _resolved: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """The selection one grouped declaration yields: the tool, its owner, one implementation and why.

    The selection names the model the chosen implementation runs beside the entry it is reached by
    (see :func:`_implementation_model`): a native entry's id is an action, not the model it runs.

    It also carries the seal of the bundle the implementation binds (see :func:`_bundle_seal`), so
    the digest it is given covers the graph a preview was made against and not just its name.
    """
    mode = _selection_mode(row, row['kind'], mode)
    discovery = _discovery or _EntryDiscovery()
    try:
        resolved = _resolved or resolve_grouped_entry(row['id'], registry=registry, mode=mode, pack=row['pack'],
                                                      _discovery=discovery)
    except ValueError as exc:
        raise _selection_refusal(
            'generation_selection_conflict', str(exc),
            fix=f'fix the implementation binding {row["id"]!r} declares in the pack manifest, '
                f'then rerun astrid generate describe --entry {row["id"]}') from exc
    chosen, how = _choose_implementation(resolved, named=named, engine=engine)
    selection = {'tool': resolved['id'], 'pack': resolved['pack'], 'contribution': resolved['contribution'],
                 'ref': resolved['ref'], 'kind': resolved['kind'], 'implementation': chosen['id'],
                 'entry': chosen['entry'], 'engine': chosen['engine'], 'model': chosen['model'],
                 'mode': chosen['mode'] or mode,
                 'bindings': dict(chosen['bindings']), 'bundle': _bundle_seal(chosen['entry'],
                                                                              discovery=discovery,
                                                                              registry=registry),
                 'source': source, 'chosen_by': how}
    selection['digest'] = _selection_digest(selection)
    return selection


def select_grouped(selector: str | None, *, kind: str, mode: str | None = None, engine: str | None = None,
                   pins: Mapping[str, Any] | None = None, registry: Any = None,
                   expect: str | None = None, _discovery: _EntryDiscovery | None = None) -> dict[str, Any] | None:
    """Resolve the tool and implementation a request means; ``None`` when it names no grouped tool.

    Order, as everywhere else: an explicit entry, then the user's slot pin, then the
    highest-priority pack default. Slot resolution is :func:`defaults.resolve`, unchanged. A named
    implementation (``TOOL@ID``) must exist exactly; ``engine`` narrows or conflicts, never
    switches. When several implementations qualify and nothing declares a choice the refusal lists
    them. ``expect`` is the digest an earlier preview returned: a different outcome refuses.
    """
    registry = _extension_registry(registry)
    pins = pins or {}
    discovery = _discovery or _EntryDiscovery()
    if selector is None:
        if mode is None or not any(row['kind'] == kind for row in grouped_entries(registry=registry)):
            return None
        from astrid.core.generation import defaults
        slot = defaults.resolve(kind, mode, pins=pins, candidates=defaults.pack_candidates(registry),
                                entries=defaults.known_entries(registry))
        if slot.entry is None:
            return None
        rows = grouped_rows_for(slot.entry, registry=registry, pack=slot.pack)
        if not rows:
            return None
        row, named, source = rows[0], None, slot.source
    else:
        if not grouped_rows_for(selector, registry=registry):
            return None
        named = split_grouped_selector(selector)[1]
        row, source = _own_tool(selector, kind=kind, mode=mode, registry=registry, pins=pins, pack=None,
                                discovery=discovery), 'explicit'
    selection = build_selection(row, named=named, engine=engine, mode=mode, registry=registry, source=source,
                                _discovery=discovery)
    if expect is not None and expect != selection['digest']:
        raise _selection_refusal(
            'generation_selection_stale',
            f'the selection changed after preview: previewed {expect}, now {selection["digest"]} '
            f'({selection["tool"]} from {selection["pack"]}, implementation {selection["implementation"]}, '
            f'binding {selection["entry"]})',
            fix='run the dry run again and submit its selection')
    return selection


def selection_inputs(selection: Mapping[str, Any], values: Mapping[str, Any]) -> dict[str, Any]:
    """The tool's input values renamed to the selected target's ports, by the declared bindings."""
    bindings = selection['bindings']
    unbound = sorted(name for name in values if name not in bindings)
    if unbound:
        raise ValueError(f"implementation {selection['implementation']!r} of {selection['tool']!r} "
                         f"does not bind: {', '.join(unbound)}")
    return {bindings[name]: value for name, value in values.items()}


def grouped_slot_modes(kind: str, inputs: Mapping[str, Any], mode: str | None = None) -> tuple[str, ...]:
    """The slot modes a request without an entry can mean, in the order ``resolve_entry_inputs`` tries them."""
    if mode is not None:
        return (mode,)
    if inputs.get('image_ref') and inputs.get('image_end_ref'):
        return ('flf',)
    if inputs.get('video_ref'):
        return ('v2v',)
    if inputs.get('image_ref'):
        return ('i2v',) if kind == 'video' else ('i2i', 'edit')
    return _DEFAULT_MODE_CANDIDATES[kind]


def validate_grouped_inputs(selection: Mapping[str, Any], values: Mapping[str, Any], *,
                            registry: Any = None) -> dict[str, Any]:
    """Check ``values`` against the tool's own declared inputs, then rename them to the target's ports."""
    row = next(row for row in grouped_entries(registry=registry)
               if row['id'] == selection['tool'] and row['pack'] == selection['pack'])
    description = {'id': row['id'], 'source': 'grouped',
                   'inputs': _declared_inputs({'inputs': list(row.get('inputs') or ())})}
    return selection_inputs(selection, validate_inputs(description, values))


def describe_grouped(selector: str, mode: str | None = None, *, registry: Any = None,
                     pins: Mapping[str, Any] | None = None, engine: str | None = None,
                     client: Any = None, _native: bool = False) -> dict[str, Any] | None:
    """The author entry as ``describe`` shows it: its own inputs, every implementation and the selection.

    ``None`` when the selector names no grouped tool. A selection that cannot be made (several
    owners, several qualifying implementations) is reported as ``selection_error`` with its
    choices rather than raised, so ``describe`` is the place those choices are read.
    """
    from astrid.core.contracts.errors import AstridError
    registry = _extension_registry(registry)
    discovery = _EntryDiscovery()
    rows = grouped_rows_for(selector, registry=registry)
    if not rows:
        return None
    if pins is None:
        from astrid.core.generation import settings
        pins = settings.read_snapshot(client).content.get('defaults', {})
    tool, named = split_grouped_selector(selector)
    kind = rows[0]['kind']
    ports = _declared_inputs({'inputs': [{**port} for port in rows[0].get('inputs') or ()]})
    modes = list(rows[0]['modes'])
    selected_mode = mode if mode is not None else (modes[0] if len(modes) == 1 else None)
    if selected_mode is not None and selected_mode not in modes:
        raise ValueError(f'entry {tool!r} does not support mode {selected_mode!r}')
    description: dict[str, Any] = {
        'id': tool, 'kind': kind, 'source': 'grouped', 'engine': None, 'modes': modes, 'mode': selected_mode,
        'pack': rows[0]['pack'], 'inputs': ports,
        'mode_descriptions': {name: {'mode': name, 'inputs': ports} for name in modes}}
    selection = None
    try:
        selection = select_grouped(selector, kind=kind, mode=selected_mode, engine=engine,
                                   pins=pins, registry=registry, _discovery=discovery)
    except AstridError as exc:
        description['selection_error'] = {'code': exc.code, 'message': exc.cause,
                                          'choices': list(exc.valid_options), 'fix': exc.fix}
    owners = {row['pack'] for row in rows}
    shown = [row for row in rows if selection is None or row['pack'] == selection['pack']]
    description['implementations'] = []
    for row in shown:
        try:
            resolved = resolve_grouped_entry(tool, registry=registry, mode=selected_mode, pack=row['pack'],
                                             _discovery=discovery)
        except ValueError as exc:
            description.setdefault('selection_error', {'code': 'generation_selection_conflict',
                                                       'message': str(exc), 'choices': [], 'fix': None})
            continue
        description['implementations'] += [
            {key: item[key] for key in ('id', 'entry', 'engine', 'mode', 'bindings', 'availability', 'reason', 'fix')}
            | {'pack': row['pack'], 'selected': bool(selection and selection['implementation'] == item['id']
                                                     and selection['pack'] == row['pack'])}
            for item in resolved['implementations']]
    description['owners'] = sorted(owners)
    description['selection'] = selection
    chosen = next((item for item in description['implementations'] if item['selected']), None)
    first = chosen or next(iter(description['implementations']), None)
    unavailable = first is None or first['availability'] != 'available'
    description.update(availability='unavailable' if unavailable and not chosen else 'available',
                       reason=(first or {}).get('reason') if unavailable and not chosen else None,
                       fix=(first or {}).get('fix') if unavailable and not chosen else None)
    return description if _native else public_description(description)


def describe_workflow(path: Path, mode: str | None = None, *, _native=False, comfy_url: str = '') -> dict[str, Any]:
    """Describe raw/canonical Comfy work; ``comfy_url`` (an attached server) converts UI JSON against its schema."""
    from vibecomfy.entries import draft_entry

    from astrid.packs.vibecomfy.production_engine import load_workflow_path
    path = path.expanduser()
    if path.is_dir():
        path = path / 'workflow.py'
    with TemporaryDirectory(prefix='astrid-workflow-describe-') as scratch:
        loaded = load_workflow_path(path, scratch, comfy_url=comfy_url)
        workflow = loaded.resolved.workflow
        entry = draft_entry(workflow, 'workflow', bundle=str(path.resolve()))
        selected = mode or (entry['modes'][0] if len(entry['modes']) == 1 else 'workflow')
        fields = _workflow_inputs(entry, selected, workflow=workflow)
    result = {'id': 'workflow', 'engine': 'comfyui', 'source': 'workflow',
              'kind': entry['kind'], 'modes': [selected], 'mode': selected, 'inputs': fields}
    return result if _native else public_description(result)


def resolve_workflow_inputs(path: Path, inputs: Mapping[str, Any], *, mode=None, comfy_url: str = '',
                            required: bool = True):
    """Validate supplied inputs, requiring run inputs unless only saving a reusable entry."""
    description = describe_workflow(path, mode=mode, _native=True, comfy_url=comfy_url)
    values = validate_inputs(description, _dimension_values(description, inputs), required=required)
    return public_description(description), values


def _dimension_values(description, inputs):
    values = dict(inputs)
    names = {port['name'] for port in description['inputs']}
    supplied = {'size', 'resolution'} & values.keys()
    pair = {'width', 'height'} & values.keys()
    if len(supplied) > 1 or supplied and pair:
        raise ValueError('duplicate/conflicting dimensions: size/resolution and width/height')
    if pair:
        if pair != {'width', 'height'}:
            raise ValueError('width and height must be supplied together')
        if any(type(values[name]) is not int or values[name] <= 0 for name in pair):
            raise ValueError('width and height require positive integers')
        if not pair & names and {'size', 'resolution'} & names:
            values['size' if 'size' in names else 'resolution'] = f"{values.pop('width')}x{values.pop('height')}"
    elif supplied and {'width', 'height'} <= names:
        from astrid.core.generation.backends.base import parse_dimension_pair
        value = values.pop(next(iter(supplied)))
        dimensions = parse_dimension_pair(value) if isinstance(value, str) else None
        if dimensions is None or any(dimension <= 0 for dimension in dimensions):
            raise ValueError('invalid dimensions')
        values.update(width=dimensions[0], height=dimensions[1])
    return values


def file_map_is_valid(value: Any, *, allow_output_handles: bool = False) -> bool:
    """Validate file-map IDs, including canonical output handles on opted-in ports."""
    def valid_id(key: Any) -> bool:
        if not isinstance(key, str) or not key:
            return False
        if '/' not in key:
            return True
        if not allow_output_handles:
            return False
        from astrid.sdk.media_handles import _OUTPUT_HANDLE
        match = _OUTPUT_HANDLE.fullmatch(key)
        return bool(match and match.group(3))

    return (isinstance(value, Mapping) and bool(value)
            and all(valid_id(key) and isinstance(path, (str, Path)) and bool(str(path).strip())
                    for key, path in value.items()))


def read_file_map_document(value: Any, *, allow_output_handles: bool = False,
                           allow_empty: bool = False) -> Any:
    """A ``file_map`` given as a path to its JSON document becomes the map; anything else is returned as is."""
    if not isinstance(value, (str, Path)):
        return value
    document = Path(str(value)).expanduser()
    if not document.is_file():
        return value  # a missing path is reported by the caller's map check
    try:
        raw = json.loads(document.read_text(encoding='utf-8'))
    except (OSError, ValueError) as exc:
        raise ValueError(f'file map document {str(value)!r} is not readable JSON: {exc}') from exc
    if not (allow_empty and isinstance(raw, dict) and not raw) and not file_map_is_valid(
            raw, allow_output_handles=allow_output_handles):
        allowed_ids = ('ids without "/" or canonical output handles' if allow_output_handles else 'ids without "/"')
        raise ValueError(f'file map document {str(value)!r} must be a nonempty JSON object of id to file path '
                         f'({allowed_ids}, non-blank string paths)')
    return {key: (item if Path(item).is_absolute() else str((document.parent / item).resolve()))
            for key, item in raw.items()}


def validate_inputs(description: dict[str, Any], inputs: Mapping[str, Any], *, required: bool = True) -> dict[str, Any]:
    """Validate declared fields before SDK custody or execution admission."""
    if not isinstance(inputs, Mapping) or any(not isinstance(key, str) for key in inputs):
        raise ValueError('entry inputs must be an object with string keys')
    ports = {port['name']: port for port in description['inputs']}
    aliases: dict[str, str] = {}
    for port in ports.values():
        for alias in port.get('aliases', []):
            if alias in ports and alias != port['name'] or alias in aliases and aliases[alias] != port['name']:
                raise ValueError(f'ambiguous entry input alias {alias!r}')
            aliases[alias] = port['name']
    values: dict[str, Any] = {}
    bound_identities: set[tuple[str, str]] = set()
    for supplied, value in inputs.items():
        name = aliases.get(supplied, supplied)
        if name.startswith('node:') and name not in ports:
            identity = tuple(name[5:].split('.', 1))
            matches = [key for key, port in ports.items() if tuple(port.get('_binding', ())) == identity]
            if len(matches) == 1:
                name = matches[0]
        if name not in ports:
            raise ValueError('unsupported entry inputs: ' + supplied)
        if name in values:
            raise ValueError(f'duplicate/conflicting entry inputs for {name!r}')
        port = ports[name]
        identity = tuple(port.get('_binding', ()))
        if identity and identity in bound_identities:
            raise ValueError(f'duplicate/conflicting entry inputs for {supplied!r}')
        if identity:
            bound_identities.add(identity)
        kind = _input_type(port.get('type'))
        if value is None:
            raise ValueError(f'entry input {name!r} must not be null')
        if (kind == 'file' and port.get('file_custody') != 'producer_local'
                and (description.get('source') in {'action', 'action-entry'} or 'action' in description)):
            from astrid.core.execution.managed_inputs import managed_file_digest
            managed_file_digest(value, name)
        elif kind == 'file' and port.get('file_custody') == 'producer_local':
            if isinstance(value, Path):
                value = str(value)
            if not isinstance(value, str):
                raise ValueError(f'entry input {name!r} requires a string producer-local file path')
            from astrid.core.execution.managed_inputs import managed_file_digest
            try:
                managed_file_digest(value, name)
            except ValueError:
                managed = value.startswith('sha256:')
            else:
                managed = True
            if managed:
                raise ValueError(f'entry input {name!r} requires a string producer-local file path, not a managed digest')
        elif kind == 'file_map':
            # {id: path}; shipped in the managed-assets archive, one binding per id (asset_manifest.file_map_bindings).
            if isinstance(value, (str, Path)) and Path(str(value)).expanduser().is_file():
                # A path to the map's JSON document: read when the job is built
                # (``entry_job``), not here, so describing and dry-running do not open the media.
                value = str(value)
            elif not file_map_is_valid(value, allow_output_handles=port.get('allow_output_handle_keys') is True):
                raise ValueError(f'entry input {name!r} requires a nonempty map of id to file path')
            else:
                value = {key: str(path) for key, path in value.items()}
        elif kind in {'string', 'file'}:
            if not isinstance(value, str):
                raise ValueError(f'entry input {name!r} requires a string')
        elif kind == 'integer':
            if not isinstance(value, int) or isinstance(value, bool):
                raise ValueError(f'entry input {name!r} requires an integer')
        elif kind == 'number':
            if (not isinstance(value, (int, float)) or isinstance(value, bool)
                    or isinstance(value, float) and not math.isfinite(value)):
                raise ValueError(f'entry input {name!r} requires a finite number')
        elif kind == 'boolean':
            if not isinstance(value, bool):
                raise ValueError(f'entry input {name!r} requires a boolean')
        elif kind in {'json', 'object', 'array'}:
            if kind == 'object' and not isinstance(value, Mapping) or kind == 'array' and not isinstance(value, list):
                raise ValueError(f'entry input {name!r} requires {kind}')
            try:
                json.dumps(value, allow_nan=False)
            except (TypeError, ValueError) as exc:
                raise ValueError(f'entry input {name!r} requires JSON') from exc
        else:
            raise ValueError(f'entry input {name!r} has no declared scalar type ({kind})')
        if 'choices' in port and value not in port['choices']:
            raise ValueError(f'entry input {name!r} must be one of {port["choices"]!r}')
        for bound, violates in (('min', lambda limit: value < limit), ('max', lambda limit: value > limit)):
            if bound in port and violates(port[bound]):
                raise ValueError(f'entry input {name!r} violates {bound}={port[bound]}')
        values[name] = value
    if required:
        missing = [name for name, port in ports.items() if port.get('required')
                   and (name in values and (values[name] is None or isinstance(values[name], str) and not values[name].strip())
                        or name not in values and (port.get('_explicit_required') or port.get('default') in (None, '')))]
        if missing:
            raise MissingRequiredEntryInputsError('missing required entry inputs: ' + ', '.join(missing))
    return values


def resolve_entry_inputs(entry_id: str, inputs: Mapping[str, Any], *, mode: str | None = None,
                         kind: str | None = None, registry: Any = None,
                         _discovery: _EntryDiscovery | None = None) -> tuple[dict[str, Any], dict[str, Any]]:
    description = (_discovery.describe_entry(entry_id, mode=mode, registry=registry, _native=True)
                   if _discovery is not None else describe_entry(entry_id, mode=mode, registry=registry, _native=True))
    if kind is not None and description['kind'] != kind:
        raise ValueError(f'entry {entry_id!r} does not support {kind}')
    if description['mode'] is None:
        supported = description['modes']
        candidates: Sequence[str]
        if inputs.get('image_ref') and inputs.get('image_end_ref'):
            candidates = ['flf']
        elif inputs.get('video_ref'):
            candidates = ['v2v']
        elif inputs.get('image_ref'):
            candidates = ['i2v'] if description['kind'] == 'video' else ['i2i', 'edit']
        else:
            candidates = _DEFAULT_MODE_CANDIDATES[description['kind']]
        selected = next((name for name in candidates if name in supported), None)
        if selected is None and description.get('default_mode') in supported:
            selected = description['default_mode']  # the entry's graph does not depend on the mode (the entry's build picks it)
        if selected is None:
            raise ValueError(f'entry {entry_id!r} requires an explicit mode')
        description = {**description, **description['mode_descriptions'][selected]}
    values = _dimension_values(description, inputs)
    if description['kind'] == 'audio' and description['mode'] == 'tts' and 'prompt' in values:
        ports = {port['name']: port for port in description['inputs']}
        declared_names = set(ports) | {alias for port in ports.values() for alias in port.get('aliases', [])}
        text = ports.get('text')
        # The convenience prompt is only an alias for canonical TTS text. Never
        # override a workflow's declared prompt or choose among other text ports.
        if 'prompt' not in declared_names:
            if text is None or _input_type(text.get('type')) != 'string':
                raise ValueError('TTS prompt has no unambiguous text input; use declared --input NAME=VALUE')
            explicit_text = {'text', *text.get('aliases', [])}
            if text.get('_binding'):
                explicit_text.add('node:' + '.'.join(text['_binding']))
            if explicit_text.intersection(values):
                raise ValueError('duplicate/conflicting TTS prompt and text; pass only --input text=...')
            values = {('text' if name == 'prompt' else name): value for name, value in values.items()}
    values = validate_inputs(description, values)
    if _discovery is not None and mode is None:
        _discovery.remember_selected_mode(entry_id, registry, description)
    return public_description(description), values


_DEFAULT_FIND_ENTRY = find_entry
_DEFAULT_DESCRIBE_ENTRY = describe_entry
_DEFAULT_RESOLVE_ENTRY_INPUTS = resolve_entry_inputs


class _EntryDiscovery:
    """The registry and discovery observations shared by one generation request."""

    def __init__(self, load_registry: Callable[[], Any] | None = None) -> None:
        if load_registry is None:
            from astrid.core.model_catalog.registry import ModelRegistry
            from astrid.sdk.command_timing import timed_call

            def load_registry():
                return timed_call('model registry', ModelRegistry.load_default)
        self._load_registry = load_registry
        self._registry = None
        self._users: list[dict[str, Any]] | None = None
        self._actions: list[dict[str, Any]] | None = None
        self._ready: dict[str, list[dict[str, Any]]] = {}
        self._ready_candidates: list[dict[str, Any]] | None = None
        self._pending_ready: set[int] = set()
        self._workflow_discovery = None
        self._found: dict[str, dict[str, Any] | None] = {}
        self._descriptions: dict[tuple[str, str | None, int], dict[str, Any]] = {}

    @property
    def registry(self) -> Any:
        if self._registry is None:
            self._registry = self._load_registry()
        return self._registry

    def users(self) -> list[dict[str, Any]]:
        if self._users is None:
            self._users = user_entries()
        return self._users

    def actions(self) -> list[dict[str, Any]]:
        if self._actions is None:
            self._actions = action_entries()
        return self._actions

    def ready_for(self, entry_id: str) -> list[dict[str, Any]]:
        if entry_id not in self._ready:
            if _ready_entries_for is not _DEFAULT_READY_ENTRIES_FOR:
                self._ready[entry_id] = _ready_entries_for(entry_id)
            else:
                if self._ready_candidates is not None:
                    if self._workflow_discovery is None:
                        self._workflow_discovery = _discover_ready_workflows()
                    rows = [row for row in self._ready_candidates if row['id'] == entry_id]
                elif _ready_entry_rows is not _DEFAULT_READY_ENTRY_ROWS:
                    if self._workflow_discovery is None:
                        self._workflow_discovery = _discover_ready_workflows()
                    rows = [row for row in self._ready_rows() if row['id'] == entry_id]
                else:
                    def discover() -> None:
                        if self._workflow_discovery is None:
                            self._workflow_discovery = _discover_ready_workflows()
                    rows = _ready_entry_rows(entry_id, before_projection=discover,
                                             load_registry=lambda: self.registry)
                    self._pending_ready.update(id(row) for row in rows)
                self._ready[entry_id] = [self.complete_ready(row) for row in rows]
        return self._ready[entry_id]

    def _ready_rows(self) -> list[dict[str, Any]]:
        if self._ready_candidates is None:
            self._ready_candidates = _ready_entry_rows(registry=self.registry)
            self._pending_ready = {id(row) for row in self._ready_candidates}
        return self._ready_candidates

    def ready_candidates(self) -> list[dict[str, Any]]:
        if ready_entries is not _DEFAULT_READY_ENTRIES:
            return [{**row, 'source': 'ready-template'} for row in ready_entries()]
        return self._ready_rows()

    def complete_ready(self, row: dict[str, Any]) -> dict[str, Any]:
        identity = id(row)
        if identity in self._pending_ready:
            if self._workflow_discovery is None:
                self._workflow_discovery = _discover_ready_workflows()
            _complete_ready_entry(row, discovery=self._workflow_discovery)
            self._pending_ready.remove(identity)
        return row

    def find_entry(self, entry_id: str, owner: str | None = None) -> dict[str, Any] | None:
        key = entry_id if owner is None else f'{owner}/{entry_id}'
        if key not in self._found:
            options = {'_discovery': self} if find_entry is _DEFAULT_FIND_ENTRY else {}
            if owner is not None:
                options['owner'] = owner
            self._found[key] = find_entry(entry_id, **options)
        return self._found[key]

    def describe_entry(self, entry_id: str, *, mode: str | None = None, registry: Any = None,
                       _native: bool = False) -> dict[str, Any]:
        if describe_entry is not _DEFAULT_DESCRIBE_ENTRY:
            options = {'registry': registry, '_native': _native} if registry is not None or _native else {}
            return describe_entry(entry_id, mode=mode, **options)
        registry = self.registry if registry is None else registry
        key = (entry_id, mode, id(registry))
        if key not in self._descriptions:
            self._descriptions[key] = describe_entry(entry_id, mode=mode, registry=registry,
                                                     _native=True, _discovery=self)
        description = self._descriptions[key]
        return description if _native else public_description(description)

    def remember_selected_mode(self, entry_id: str, registry: Any, description: dict[str, Any]) -> None:
        if describe_entry is not _DEFAULT_DESCRIBE_ENTRY:
            return
        registry = self.registry if registry is None else registry
        native = self._descriptions[entry_id, None, id(registry)]
        selected = {key: description[key] for key in ('mode', 'inputs', 'availability', 'reason', 'fix')}
        self._descriptions.setdefault((entry_id, description['mode'], id(registry)), {**native, **selected})

    def resolve_entry_inputs(self, entry_id: str, inputs: Mapping[str, Any], *, mode: str | None = None,
                             kind: str | None = None, registry: Any = None) -> tuple[dict[str, Any], dict[str, Any]]:
        options = ({'registry': registry, '_discovery': self}
                   if resolve_entry_inputs is _DEFAULT_RESOLVE_ENTRY_INPUTS else {})
        return resolve_entry_inputs(entry_id, inputs, mode=mode, kind=kind, **options)


def infer_kind(workflow: Any) -> str:
    from vibecomfy.entries import infer_output_kind
    return infer_output_kind(workflow)


def _resolve_binding(workflow: Any, name: str, target: Any) -> str:
    if isinstance(target, dict):
        target = f"{target['node']}.{target['field']}"
    if isinstance(target, str) and target.startswith('node:'):
        target = target[5:]
    resolved = workflow._resolve_input(target)
    if resolved is not None:
        if _linked(workflow, resolved.node_id, resolved.field):
            raise ValueError(f'entry input {name!r} targets a graph link')
        return resolved.name
    if '.' not in target:
        raise ValueError(f'entry binding {name!r} refers to unknown public input {target!r}')
    node_id, field = target.split('.', 1)
    if _linked(workflow, node_id, field):
        raise ValueError(f'entry input {name!r} targets a graph link')
    matches = [item.name for item in workflow.inputs.values() if item.node_id == node_id and item.field == field]
    if len(matches) > 1:
        raise ValueError(f'entry binding {name!r} has ambiguous target {target!r}')
    if matches:
        return matches[0]
    from vibecomfy.entries import media_loader_kind
    node = workflow.nodes.get(node_id)
    media = media_loader_kind(node.class_type, field) if node is not None else None
    schema = _schema_provider().get_schema(node.class_type) if node is not None else None
    spec = schema.inputs.get(field) if schema is not None else None
    value = node.inputs.get(field, node.widgets.get(field)) if node is not None else None
    limits = {key: getattr(spec, key) for key in ('choices', 'min', 'max')
              if getattr(spec, key, None) is not None}
    workflow.register_input(name, node_id, field, value,
                            type=getattr(spec, 'type', None), default=value,
                            range=limits, media_semantics=media)
    return name


def prepare(path: Path, *, target_client: Any, mode: str, binds: dict[str, Any] | None,
            values: dict[str, Any], defaults: dict[str, Any] | None = None,
            param_map: dict[str, str] | None = None):
    """Load a canonical workflow and bind controls with its public InputSpecs."""
    from astrid.packs.vibecomfy.production_engine import load_workflow_path
    with TemporaryDirectory(prefix="astrid-entry-inspect-") as scratch:
        loaded = load_workflow_path(path, scratch, comfy_url=target_client.target.url if target_client else "")
        workflow = loaded.resolved.workflow
        return apply_workflow_inputs(workflow, mode=mode, binds=binds, values=values,
                                     defaults=defaults, param_map=param_map,
                                     saved_seed_controls=loaded.saved_seed_controls)


def _output_prefix_binding(workflow: Any, requested: dict[str, Any], binds) -> dict[str, str]:
    """Bind a requested ``filename_prefix`` to the workflow's one declared output.

    The output contract names its save node; that node's prefix is the
    workflow's own binding for the control. Several prefixed outputs stay
    unbound (ambiguous), and an explicit input or entry bind wins.
    """
    if 'filename_prefix' not in requested or 'filename_prefix' in {**workflow.inputs, **(binds or {})}:
        return {}
    sinks = {str(output.node_id) for output in getattr(workflow, 'outputs', ())
             if getattr(output, 'filename_prefix', None)}
    node = workflow.nodes.get(next(iter(sinks))) if len(sinks) == 1 else None
    if (node is None or 'filename_prefix' not in {**node.inputs, **node.widgets}
            or _linked(workflow, node.id, 'filename_prefix')):
        return {}
    return {'filename_prefix': _resolve_binding(workflow, 'filename_prefix', f'{node.id}.filename_prefix')}


def prepare_execution_bindings(workflow: Any, bindings: Mapping[str, Any] | None = None, *,
                               saved_seed_controls: Mapping[str, Mapping[str, Any]] | None = None) -> dict[str, Any]:
    """Resolve run randomness once, before sealing, and retain it as native bindings.

    The same helper prepares catalog, entry, hook and direct workflow executions.
    An explicit or replayed seed is authoritative; independent seedless preparations stay fresh.
    ``saved_seed_controls`` is only given for a person's own saved UI workflow (the seed and control
    read from the file, ``production_engine.saved_ui_seed_controls``): its seed is kept when the
    control is ``fixed`` (as ComfyUI queues it); ``randomize``, ``increment`` and ``decrement`` stay fresh.
    """
    import secrets

    prepared = dict(bindings or {})
    if "seed" in getattr(workflow, "inputs", {}) and "seed" not in prepared:
        saved = _saved_fixed_seed(workflow, saved_seed_controls)
        prepared["seed"] = saved if saved is not None else secrets.randbelow(2**32)
    return prepared


def _saved_fixed_seed(workflow: Any, controls: Mapping[str, Mapping[str, Any]] | None) -> int | None:
    """The saved seed when its control is ``fixed``; None for any other control or without saved controls."""
    seed = getattr(workflow, "inputs", {}).get("seed")
    saved = (controls or {}).get(str(getattr(seed, "node_id", "")))
    if saved is None or saved.get("field") != seed.field or saved.get("control") != "fixed":
        return None
    value = saved.get("value")
    return value if type(value) is int and 0 <= value < 2**32 else None


def apply_workflow_inputs(workflow: Any, *, mode: str, values: dict[str, Any],
                          binds=None, defaults=None, param_map=None, saved_seed_controls=None):
    """One validated native binding path for catalog, entry and raw workflows."""
    kind = infer_kind(workflow)
    binds = {**_output_prefix_binding(workflow, {**(defaults or {}), **values}, binds), **(binds or {})}
    mapping = _entry_bindings(workflow, {**{name: name for name in workflow.inputs}, **binds}, mode, param_map)
    mapping.update(_writable_node_bindings(workflow))
    fields = _workflow_inputs({'binds': {}, 'defaults': {}}, mode, workflow=workflow)
    values = _dimension_values({'inputs': fields}, values)
    requested = {**(defaults or {}), **values}
    dimensions = requested.pop("size", requested.pop("resolution", None))
    if dimensions is not None:
        from astrid.core.generation.backends.base import parse_dimension_pair
        pair = parse_dimension_pair(str(dimensions))
        if pair is None:
            raise ValueError("invalid dimensions")
        requested.update(width=pair[0], height=pair[1])
    requested.pop("count", None)
    applied, unbound, assets = {}, [], {}
    explicit_bindings = set()
    for name, value in requested.items():
        target = mapping.get(name)
        if target is None and name.startswith('node:'):
            target = name[5:]
            node_id, _, field = target.partition('.')
            known = {(str(spec.node_id), spec.field) for spec in workflow.inputs.values()}
            if (node_id, field) not in known:
                raise ValueError(f'unknown or unwritable input {name!r}')
        if target is None:
            unbound.append(name)
            continue
        public = _resolve_binding(workflow, name, target)
        identity = (workflow.inputs[public].node_id, workflow.inputs[public].field)
        if name in values:
            if identity in explicit_bindings:
                raise ValueError(f'duplicate/conflicting entry inputs for {name!r}')
            explicit_bindings.add(identity)
        # A supplied alias overrides a default for that same binding.
        elif identity in explicit_bindings:
            continue
        validate_inputs({'inputs': fields}, {public: value}, required=False)
        applied[public] = value
        if getattr(workflow.inputs[public], "media_semantics", None) in {"image", "video", "audio", "mask"}:
            assets[public] = Path(value)
        else:
            workflow.set_input(public, value)
    prepared = prepare_execution_bindings(workflow, applied, saved_seed_controls=saved_seed_controls)
    for name in prepared.keys() - applied.keys():
        workflow.set_input(name, prepared[name])
    return workflow, {"kind": kind, "bindings": prepared, "unbound": sorted(unbound)}, assets


# RunPod engines in their declared preference order: the lighter recipe first.
RUNPOD_PLATFORM = "linux-x86_64-cu130"


@lru_cache(maxsize=1)
def runpod_engines() -> tuple[str, ...]:
    """RunPod engines: one name per generation.engine contribution with a RunPod recipe row.

    Read from the recipe index, which refuses a name that more than one contribution declares.
    """
    from astrid.core.generation.engine_recipe import load_recipe_index
    return tuple(entry.engine for entry in load_recipe_index().entries if entry.platform == RUNPOD_PLATFORM)


class DuplicateEngineError(AstridValueError):
    """Two ``generation.engine`` contributions claim one engine name (Plan 12 E1).

    The registry-level refusal: :func:`engine_table` raises it, and each boundary
    translates it into its own typed error (``GenerationInputError`` in the SDK,
    ``HostError`` in the execution host) rather than every registry caller importing
    the SDK exception.
    """


@lru_cache(maxsize=1)
def engine_table() -> dict[str, Any]:
    """Engines by name, built from the generation.engine contributions."""
    from astrid.core.extensions.registry import ExtensionRegistry
    registry = ExtensionRegistry().load()
    table = {}
    for contribution in registry.contributions("generation.engine"):
        engine = registry.entry(contribution)
        name = getattr(engine, "name", contribution.id.rsplit(".", 1)[-1])
        if name in table:  # Plan 12 E1: one admitted owner per engine name, never the last loaded
            raise DuplicateEngineError(f"two generation.engine contributions claim engine {name!r}")
        table[name] = engine
    return table


def requirements(entry: Mapping[str, Any], inputs: Any = None) -> dict[str, Any]:
    """The one requirements manifest: {engine, base, models[name, subdir, url, sha256, size], extra}.

    The entry's engine builds it and validates its own ``extra``.
    """
    carried = entry.get("requirements")
    name = entry.get("engine")
    if isinstance(carried, Mapping) and {"engine", "base", "models", "extra"} <= set(carried):
        if name and carried["engine"] != name:
            raise ValueError(f"entry engine {name!r} differs from its carried {carried['engine']!r} manifest")
        return dict(carried)  # a described entry already carries its manifest
    engine = engine_table().get(name or "comfyui")
    if engine is None:
        raise ValueError(f"no generation.engine contribution for {entry.get('engine')!r}")
    return engine.requirements(entry, inputs)


def runpod_engine(entry: Mapping[str, Any] | None) -> str:
    """Resolve one admitted RunPod recipe for the entry's declared engine.

    The entry's declared identity wins; a single admitted recipe is
    unambiguous without one. Never fall back to recipe order, so two
    engines on one platform resolve by identity and an undecidable
    request is refused instead of silently picking the first row.
    """
    from astrid.core.contracts.errors import AstridError
    engines = runpod_engines()
    declared = (entry or {}).get("engine")
    chosen = declared if declared in engines else (engines[0] if declared is None and len(engines) == 1 else None)
    if entry is not None and chosen is not None:
        return chosen
    identifier = (entry or {}).get("id")
    raise AstridError(f"No RunPod engine is available for {identifier!r}; nothing was created.",
                      code="runpod_engine_unavailable", field="target",
                      state_snapshot={"entry": identifier, "engine": declared, "engines": list(engines)})


def _workflow_description(entry: Mapping[str, Any]) -> dict[str, Any]:
    return {'id': entry.get('id'), 'engine': 'comfyui'}


def _shipped_node_provider_available(*, pending_target: Mapping[str, Any] | None,
                                     align: str, engine_missing: bool) -> bool:
    """Does this placement prepare or already link the shipped custom nodes?

    Managed alignment calls link_vibecomfy_custom_node on the verified worker
    checkout before restoring nodes. Check/trust never does that. An attached
    target is handled separately by its live object_info, never this helper.
    """
    if engine_missing:
        return False
    if pending_target is not None:
        # The retained RunPod owner aligns by default; an explicit check/trust
        # must not assume a rented machine already has the package linked.
        return (pending_target.get('placement') == 'runpod'
                and pending_target.get('engine') == 'comfyui' and align == 'align')

    from .engine_local_endpoint import DEFAULT_ENGINE, DEFAULT_PLATFORM, recorded_engine_root
    from .engine_recipe import load_recipe

    root = recorded_engine_root(DEFAULT_ENGINE)
    if root is None:
        return False
    recipe = load_recipe(DEFAULT_ENGINE, DEFAULT_PLATFORM)
    checkout = Path(root) / next(source.relative_path for source in recipe.sources if source.name == 'vibecomfy')
    comfy = Path(root) / next(source.relative_path for source in recipe.sources if source.name == 'comfyui')
    source = checkout / 'vibecomfy' / 'comfy_nodes'
    if not (source / '__init__.py').is_file() or not (comfy / 'main.py').is_file():
        return False
    if align == 'align':
        return True  # managed preparation links this verified checkout
    # Read-only witness of the current or legacy link created by VibeComfy.
    return any(link.is_dir() and link.resolve() == source.resolve()
               for link in (comfy / 'custom_nodes' / 'vibecomfy_custom_nodes',
                            comfy / 'custom_nodes' / 'vibecomfy'))


def _json_workflow_source(entry: Mapping[str, Any]) -> str | None:
    """The entry's own ``.json`` workflow source, when it declares one.

    Only a person's source file is useful here: the recheck command has to name
    a path they can run it against.
    """
    for key in ('consent_source_path', 'bundle'):
        value = entry.get(key)
        if isinstance(value, str) and value.lower().endswith('.json'):
            return value
    return None


def _deferred_machine_kind(target: Mapping[str, Any] | None) -> str | None:
    """The machine kind a deferred target names; None for a local or attached target."""
    placement = (target or {}).get('placement')
    return placement if placement not in (None, 'local', 'attached') else None


def _deferred_missing_node_classes(workflow: Any, *, pending_target: Mapping[str, Any] | None = None,
                                   align: str = 'check', engine_missing: bool = False) -> list[str]:
    """Active classes that lack an installable provider on a deferred target.

    A schema is evidence of an interface, not installation. The only schema
    exemption is a core class in VibeComfy's shipped ComfyUI schema index.
    The shipped VibeComfy registry is a separate provider, and only counts
    when the selected placement links it or has a verified link already.
    Other classes need an exact shipped catalog pin or a declared pinned ref.
    The host still checks consent, restoration and the actual object_info.
    """
    import re

    import vibecomfy
    from vibecomfy.node_packs import CORE_COMFY_CLASSES, read_lockfile
    from vibecomfy.schema.provider import ObjectInfoIndexSchemaProvider

    active = {node.class_type for node in workflow.runtime_nodes().values()}
    unresolved = active - CORE_COMFY_CLASSES
    if not unresolved:
        return []

    def exact_git_pin(ref):
        return (ref.source == 'git' and ref.url and isinstance(ref.commit, str)
                and re.fullmatch(r'[0-9a-fA-F]{40}', ref.commit) is not None)

    requirements = getattr(workflow, 'requirements', None)
    declared = {name for ref in getattr(requirements, 'typed_custom_node_refs', ())
                if exact_git_pin(ref) for name in ref.classes}
    locked = {name for ref in read_lockfile()
              if exact_git_pin(ref) for name in ref.class_set}
    unresolved -= declared | locked
    if not unresolved:
        return []

    # The shipped index identifies core schema provenance even for classes
    # absent from CORE_COMFY_CLASSES (for example SaveAudio). An ambient
    # authoring cache or provisional registry schema cannot grant this.
    root = Path(vibecomfy.__file__).resolve().parent / 'porting' / 'cache' / 'object_info'
    provider = ObjectInfoIndexSchemaProvider(root)
    for name in sorted(unresolved):
        schema = provider.get_schema(name)
        if schema is None or schema.source_provider != 'object_info_index' or not schema.source_cache_path:
            continue
        pack_file = Path(schema.source_cache_path)
        if pack_file.resolve().is_relative_to(root.resolve()) and pack_file.name.startswith(('comfy_core@', 'comfy_extras@')):
            unresolved.remove(name)
    if unresolved:
        from vibecomfy.comfy_nodes import NODE_CLASS_MAPPINGS

        shipped = unresolved.intersection(NODE_CLASS_MAPPINGS)
        if shipped and _shipped_node_provider_available(
            pending_target=pending_target, align=align, engine_missing=engine_missing,
        ):
            unresolved -= shipped
    return sorted(unresolved)


def target_schema(entry: dict[str, Any], workflow: Any, client: Any, *, engine: str | None = None,
                  pending_target: Mapping[str, Any] | None = None, align: str = 'check',
                  initial_readiness: Mapping[str, Any] | None = None):
    """Check the selected target's node and exact loader inventory.

    ``align='trust'`` feeds the workflow's own declared model rows as target custody,
    so approval skips the model presence check; nothing about the target is verified.
    """
    for need in entry.get("needs", []):
        if need.get("ambiguity"):
            raise ValueError(f"entry requires review: {need['ambiguity']}")
    from types import SimpleNamespace

    from astrid.core.generation.backends.comfy_schema import TargetSchemaProvider
    from astrid.core.generation.backends.comfy_target import _resolve_roles
    from astrid.core.generation.preflight import GenerationReadinessError, readiness_envelope

    if client is None:
        if workflow is None:
            # Without a workflow or a client there is no inventory to check (as on main).
            return None
        missing_classes = _deferred_missing_node_classes(
            workflow, pending_target=pending_target, align=align,
            engine_missing=initial_readiness is not None,
        )
        observed = {}
    else:
        observed = client.object_info()
        if not isinstance(observed, dict):
            raise ValueError("target model inventory is malformed")
        if align == 'trust':
            from .target_inventory import trust_declared_loader_choices
            observed = trust_declared_loader_choices(observed, workflow)
        missing_classes = sorted({node.class_type for node in workflow.runtime_nodes().values()} - observed.keys())

    if initial_readiness is not None and not missing_classes:
        # No additional pack issue; keep the original typed engine refusal.
        raise GenerationReadinessError(initial_readiness)
    issues = list(initial_readiness['issues']) if initial_readiness is not None else []
    for class_type in missing_classes:
        message = (f'target is missing node {class_type!r}; '
                   'install it on the requested ComfyUI target, '
                   'or choose a target that provides it.') if client is not None else (
                   f'no known providing pack for workflow node {class_type!r}; '
                   'identify the providing pack before preparing the requested target.')
        issues.append({'code': 'missing_node_pack', 'severity': 'error',
                       'message': message,
                       'details': {'engine_code': 'comfyui.missing_node', 'node': class_type, 'bytes': None}})
    roles = {}
    needs_by_key = {}
    for index, need in enumerate(entry.get("needs", [])):
        node_class, field, value = need.get("class_type"), need.get("field"), need.get("value")
        if not (node_class and field and value):
            continue
        key = str(index)
        roles[key] = SimpleNamespace(node_class=node_class, input=field, names=(value,))
        needs_by_key[key] = need
    _, failures = (_resolve_roles(SimpleNamespace(model_roles=roles), observed)
                   if client is not None else ({}, {}))
    for key in failures:
        need = needs_by_key[key]
        if need['class_type'] not in observed:
            continue  # the missing node already explains this observation
        issues.append({'code': 'missing_model', 'severity': 'error',
                       'message': f"target is missing {need.get('role') or 'model'} {need['value']!r} for {need['class_type']}.{need['field']}",
                       'details': {'engine_code': 'comfyui.models_missing', 'model': need['value'],
                                   'node': need['class_type'], 'field': need['field'], 'bytes': need.get('bytes')}})
    if issues:
        if client is None:
            target = pending_target or {'engine': engine or 'comfyui', 'placement': 'local',
                                        'state': 'pending_host_readiness'}
            fixes = []
            source = _json_workflow_source(entry)
            machine = _deferred_machine_kind(target)
            if missing_classes and source is not None and machine is not None:
                # Read-only, and the only place that names this placement's whole
                # requirement set; it installs nothing and approves nothing.
                fixes.append({'argv': ['astrid', 'generate', 'requirements', source,
                                       '--placement', machine, '--json'],
                              'scope': 'read_only',
                              'details': {'action': ('Preview this workflow\'s requirements for the '
                                                     'selected machine before declaring a pinned source.')}})
            fixes += [{'argv': ['vibecomfy', 'nodes', 'lookup', '--', name], 'scope': 'read_only',
                       'details': {'action': 'Identify the providing pack before declaring its pinned source.'}}
                      for name in missing_classes]
            if missing_classes and source is not None and machine is not None:
                # A class the offline index cannot resolve is declared by
                # pinning its repository at an exact commit; `nodes lookup`
                # names the pack, never the commit a target install pins.
                declared = ','.join(missing_classes)
                fixes.append({'scope': 'read_only',
                              'details': {'who': 'agent',
                                          'classes': missing_classes,
                                          'action': (f'Declare the unregistered class(es) with a pinned import: '
                                                     f'astrid generate import {source} --add '
                                                     f'<repo>@<40-hex-commit>:{declared} — then recheck with '
                                                     f'astrid generate requirements {source} '
                                                     f'--placement {machine} --json.'),
                                          'then_argv': ['astrid', 'generate', 'import', source, '--add',
                                                        f'<repo>@<40-hex-commit>:{declared}']}})
        else:
            from .asset_gaps import align_argv
            target = getattr(client, 'generation_target', None)
            fixes = [{'argv': align_argv(entry.get('registry_id') or entry.get('id')),
                      'scope': 'user_env', 'details': {'action': 'Install missing locked assets; unlocked assets require a manifest.'}}]
        if initial_readiness is not None:
            target = initial_readiness.get('target') or target
            fixes = [*initial_readiness['fixes'], *fixes]
        description = {**_workflow_description(entry),
                       **((initial_readiness.get('entry') or {}) if initial_readiness is not None else {}),
                       'inputs': input_inventory(_workflow_inputs(entry, entry.get('mode', 'workflow'), workflow=workflow))}
        raise GenerationReadinessError(readiness_envelope(entry=description,
            target=target, issues=issues, fixes=fixes))
    if client is None:
        return None
    custody = {}
    if align != 'trust' and client.target.kind == "managed" and client.target.facts.get("model_root") is not None:
        from .model_root import validate_model_root_binding
        # This selected local managed target was provisioned through its lock.
        # Re-verify local bytes before projecting its inventory; no host registry
        # or graph picker can supply a missing target asset.
        binding = validate_model_root_binding(client.target.facts["model_root"], verify_files=True)
        inventory = {(row['name'], row['subdir']): row for row in binding.inventory}
        for asset in workflow.metadata.get('model_assets', []):
            if not isinstance(asset, Mapping):
                continue
            digest, size = asset.get('sha256'), asset.get('size_bytes')
            if not isinstance(digest, str) and type(size) is not int:
                continue
            name = asset.get('name', asset.get('filename'))
            subdir = asset.get('subdir', asset.get('directory', '')) or ''
            row = inventory.get((name, '' if subdir == '.' else subdir))
            if (row is None
                    or (isinstance(digest, str) and row['sha256'].removeprefix('sha256:')
                        != digest.removeprefix('sha256:'))
                    or (type(size) is int and row['size'] != size)):
                raise ValueError(f"model-root declaration mismatch: {asset.get('name')}")
        workflow.metadata["models_root"] = str(binding.path)
        custody = {"auxiliary_model_custody": "target", "target_model_assets": binding.inventory}
    if align == 'trust':
        from .target_inventory import declared_rows
        custody = {"auxiliary_model_custody": "target", "target_model_assets": list(declared_rows(workflow))}
    provider = TargetSchemaProvider.from_object_info(observed, server_url=client.http_origin,
        model_availability="target",
        refresh_object_info=(lambda: trust_declared_loader_choices(client.object_info(), workflow))
                            if align == 'trust' else client.object_info, **custody)
    if align == 'trust':
        provider.trust_model_assets(declared_rows(workflow))
    return provider


def entry_hooks(entry: Mapping[str, Any], registry: Any = None) -> dict[str, Any]:
    """The ``build`` / ``after_outputs`` callables of a contributed entry, or ``{}``.

    Only entries whose YAML declares a hook (``hooks_declared``) touch the registry.
    Resolution matches the exact admitted contribution (owner, point
    contribution, entry, pack root and current bundle revision) and imports
    that contribution's hooks only — an unrelated pack is never imported.
    """
    if not entry.get('hooks_declared'):
        return {}
    from astrid.core.extensions.registry import ExtensionRegistry
    from astrid.core.generation import workflows
    registry = registry or ExtensionRegistry().load()
    contribution = _entry_contribution(entry, registry)
    if contribution is None:
        return {}
    return {name: fn for name in workflows.HOOKS
            if (fn := workflows.hook(registry, contribution, name)) is not None}


def _entry_contribution(entry: Mapping[str, Any], registry: Any = None) -> Any:
    if not entry.get('contribution'):
        return None
    from astrid.core.extensions.registry import ExtensionRegistry
    from astrid.core.generation import workflows
    for contribution in workflows.contributions(registry or ExtensionRegistry().load()):
        if contribution.id == entry['contribution'] and any(
            raw['id'] == entry['id'] for raw in contribution.fields.get('entries', [])
        ):
            if entry.get('pack_root') and str(contribution.path.parents[2].resolve()) != entry['pack_root']:
                return None
            if entry.get('bundle'):
                # The projected row must still be the admitted row: a manifest
                # edited since projection (new ready root/bundle) is stale.
                try:
                    current = {row['id']: row for row in workflows.entries(contribution, with_inputs=True)}
                except Exception:  # noqa: BLE001 - an unprojectable contribution admits nothing
                    logger.debug('Could not project workflow contribution %s', contribution.id, exc_info=True)
                    return None
                row = current.get(entry['id'])
                if row is None or Path(row['bundle']).resolve() != Path(entry['bundle']).resolve():
                    return None
            return contribution
    return None


def _entry_capabilities(entry: Mapping[str, Any], *, intent: bool = False) -> dict[str, Any]:
    """Project an optional contribution-owned capability mapping."""
    from astrid.core.extensions.registry import ExtensionRegistry
    from astrid.core.generation import workflows
    from astrid.core.generation.engine_facts import comfyui_facts

    registry = ExtensionRegistry().load()
    contribution = _entry_contribution(entry, registry)
    if contribution is None:
        raise ValueError(f"workflow capabilities are unavailable for entry {entry['id']!r}")
    provider = workflows.hook(registry, contribution, 'capabilities')
    if provider is None:
        raise ValueError(f"workflow capabilities are unavailable for entry {entry['id']!r}")
    options = {}
    if intent:
        from inspect import signature
        if 'intent' in signature(provider).parameters:
            options['intent'] = True
    result = provider(engine=comfyui_facts(registry), **options)
    if not isinstance(result, Mapping):
        raise ValueError('workflow capabilities must be a mapping')
    if intent:
        if not options:
            return {'capabilities': dict(result), 'intent_index': []}
        if (set(result) != {'capabilities', 'intent_index'}
                or not isinstance(result['capabilities'], Mapping)
                or not isinstance(result['intent_index'], list)):
            raise ValueError('workflow intent projection requires capabilities and an intent_index array')
        return {'capabilities': dict(result['capabilities']), 'intent_index': result['intent_index']}
    return dict(result)


def inspect_entry_inputs(
    entry: str | Mapping[str, Any] | None, inputs: Mapping[str, Any], *, registry: Any = None,
) -> InputRequirements | None:
    """Inspect the selected entry's inputs on the controller without a Runtime connection."""
    if isinstance(entry, str):
        entry = find_entry(entry)
    if entry is None or not entry.get('inspect_inputs_declared'):
        return None
    contribution = _entry_contribution(entry, registry)
    if contribution is None:
        raise ValueError(f"workflow input inspection is unavailable for entry {entry['id']!r}")
    from astrid.core.generation import workflows
    from astrid.sdk.media_handles import is_media_handle

    inspect_inputs = workflows.hook(registry, contribution, 'inspect_inputs')
    if inspect_inputs is None:
        raise ValueError(f"workflow input inspection is unavailable for entry {entry['id']!r}")
    try:
        import inspect
        if "host" in inspect.signature(inspect_inputs).parameters:
            from types import SimpleNamespace

            from astrid.sdk.exceptions import CapabilityValidationError
            host = SimpleNamespace(read_file_map_document=read_file_map_document,
                                   input_requirements=workflows.InputRequirements,
                                   validation_error=CapabilityValidationError,
                                   is_media_handle=is_media_handle)
            inspected = inspect_inputs(dict(inputs), host=host)
        else:
            inspected = inspect_inputs(dict(inputs))
    except (ValueError, OSError) as exc:
        if not callable(getattr(exc, 'astrid_error_fields', None)):
            raise
        from astrid.core.generation.preflight import generation_error

        raise generation_error(exc) from exc
    if (not isinstance(inspected, workflows.InputRequirements)
            or not isinstance(inspected.handle_ids, tuple)
            or not all(isinstance(handle, str) and is_media_handle(handle) for handle in inspected.handle_ids)):
        raise ValueError('workflow input inspection returned invalid handle requirements')
    if inspected.handle_ids:
        declaration = next(raw for raw in contribution.fields['entries'] if raw['id'] == entry['id'])
        port = next((p for p in declaration.get('inputs', []) if p['name'] == inspected.file_map_port), {})
        if (_input_type(port.get('type')) != 'file_map'
                or not isinstance(inspected.lineage_port, str) or not inspected.lineage_port.strip()
                or not file_map_is_valid(
                    dict.fromkeys(inspected.handle_ids, 'file'),
                    allow_output_handles=port.get('allow_output_handle_keys') is True,
                )):
            raise ValueError('workflow input inspection requires a declared handle-compatible file map and receipt port')
    return inspected


def publishes_source(entry: Mapping[str, Any], *, registry: Any = None) -> bool:
    """Whether the trusted workflow contribution opts in to managed source publication."""
    from astrid.core.generation import workflows
    contribution = _entry_contribution(entry, registry)
    return (contribution is not None and contribution.fields.get('publish_source') is True
            and workflows.declares_build_hook(contribution.fields))


def entry_job(entry: Mapping[str, Any], inputs: Mapping[str, Any], job_dir: Any, *, hooks: Mapping[str, Any],
              align: str = 'check') -> dict[str, Any]:
    """The engine job for a hooked entry: its declared file inputs go in ``files``.

    A ``file_map`` given as the path of its JSON document is read here, when the job is built.
    """
    ports = {port['name']: port for port in entry.get('inputs', [])}
    values = dict(inputs)
    files = {}
    for name, value in inputs.items():
        port = ports.get(name, {})
        kind = _input_type(port.get('type'))
        if kind == 'file_map':
            allow_output_keys = port.get('allow_output_handle_keys') is True
            if isinstance(value, Mapping) and value and not file_map_is_valid(
                value, allow_output_handles=allow_output_keys,
            ):
                raise ValueError(f'entry input {name!r} requires a nonempty map of id to file path')
            value = read_file_map_document(value, allow_output_handles=allow_output_keys)
            values[name] = value
        if kind in {'file', 'file_map'}:
            files[name] = value
    return {'hooks': dict(hooks), 'inputs': values, 'files': files,
            'job_dir': job_dir, 'mode': align, 'entry': entry['id']}


def attach_hooks(entry: Mapping[str, Any], inputs: Mapping[str, Any], job_dir: Any, *, registry: Any = None) -> dict[str, Any]:
    """The entry with what the engine's ``requirements`` and ``prepare`` read: hooks, files, inputs, job_dir.

    ``registry`` is the ExtensionRegistry (the facade's model catalog is a different object).
    """
    hooks = entry_hooks(entry, registry)
    if not hooks:
        return dict(entry)
    job = entry_job(entry, inputs, job_dir, hooks=hooks)
    return {**entry, 'hooks': hooks, 'files': job['files'], 'job_dir': job_dir, 'job_inputs': job['inputs']}


def _current_build_registry() -> Any:
    """The registry scoped to the current synchronous engine preparation call."""
    from astrid.core.generation.engine_facts import _BUILD_REGISTRY

    return _BUILD_REGISTRY.get()


class EffectSelectionRefused(ValueError):
    """A saved or previewed optional-effect selection no longer matches what is installed.

    ``result`` is ``recheck_selection``'s refusal: its preserved ``intent`` and the remedies
    (preview again, restore the pinned host or provider, or reset the effect).
    """

    def __init__(self, result: Mapping[str, Any]):
        remedy = (result.get('remedies') or [{}])[0]
        super().__init__(f"{remedy.get('reason', 'the effect selection no longer matches')}; "
                         f"{remedy.get('fix', 'preview the operation again')}")
        self.result = dict(result)


def recheck_entry_effects(entry: Mapping[str, Any], effects: Sequence[Mapping[str, Any]], *,
                          registry: Any = None, group: Any = None,
                          shot: Mapping[str, Any] | None = None) -> list[dict[str, Any]]:
    """Submit-time recheck of every optional-effect selection against the entry being submitted.

    Each selection must name this entry's own owner and id, and must still match the host
    entry, owner, point, contribution and revision of the registry's installed discovery.
    Anything else raises :class:`EffectSelectionRefused` with the intent preserved; nothing is
    changed, dropped or substituted. Returns the accepted bindings.
    """
    if not effects:
        return []
    from astrid.core.pack.capabilities import recheck_selection

    registry = _extension_registry(registry)
    owner = entry_owner(entry)
    bindings = []
    for selection in effects:
        pinned = selection.get('host_contribution')
        if (selection.get('host') != owner or selection.get('entry') != entry.get('id')
                or (pinned and pinned != entry.get('contribution'))):
            where = f"{selection.get('host')}.{selection.get('entry')}"
            if pinned and pinned != entry.get('contribution'):
                where = f"{where} ({pinned})"
            raise EffectSelectionRefused({
                'status': 'unavailable',
                'intent': {k: selection.get(k) for k in ('operation', 'version', 'provider', 'digest')},
                'remedies': [{'reason': f"the selection is for {where}, "
                                        f"not {owner}.{entry.get('id')} ({entry.get('contribution')})",
                              'fix': 'preview the operation again for this entry, or reset the effect'}]})
        result = recheck_selection(selection, registry=registry, group=group, shot=shot)
        if result['status'] != 'ok':
            raise EffectSelectionRefused(result)
        bindings.append(result['binding'])
    return bindings


def build_entry(entry: Mapping[str, Any], inputs: Mapping[str, Any], job_dir: Any, *, registry: Any = None,
                check_runtime: bool = False, publish_source: Any = None,
                execution_context: Mapping[str, Any] | None = None,
                effects: Sequence[Mapping[str, Any]] = (), effects_group: Any = None,
                effects_shot: Mapping[str, Any] | None = None) -> dict[str, Any] | None:
    """Run the entry's ``build`` through the engine's ``prepare``: ``{workflow, bindings, plan, ...}``, or None.

    ``effects`` are saved or previewed optional-effect selections; each is rechecked before
    anything runs (:func:`recheck_entry_effects`) and a stale one refuses the submit.
    """
    from astrid.core.extensions.registry import ExtensionRegistry
    from astrid.core.generation.engine_facts import _BUILD_REGISTRY

    recheck_entry_effects(entry, effects, registry=registry, group=effects_group, shot=effects_shot)
    if registry is None and entry.get('hooks_declared') and not entry.get('hooks'):
        registry = ExtensionRegistry().load()
    attached = entry if entry.get('hooks') else attach_hooks(entry, inputs, job_dir, registry=registry)
    if not attached.get('hooks'):
        if execution_context is not None:
            raise ValueError("build execution context requires a workflow build hook")
        return None
    job = entry_job(entry, inputs, job_dir, hooks=attached['hooks'])
    if check_runtime:
        job['check_runtime'] = True
    if publish_source is not None:
        job['publish_source'] = publish_source
    if execution_context is not None:
        job['execution_context'] = dict(execution_context)
    token = _BUILD_REGISTRY.set(registry)
    try:
        return engine_table()[entry.get('engine') or 'comfyui'].prepare(job)
    finally:
        _BUILD_REGISTRY.reset(token)

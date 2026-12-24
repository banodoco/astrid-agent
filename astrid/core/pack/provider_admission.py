"""The single provider admission authority: one module, observed enforcement.

Admission is a host-owned decision made once, before any claim. This module owns
the whole of it — the surface grammar, structured overlap, declared-write
ledger, the refusal vocabulary, host-fixed wrapper order and the execution-time
instrumentation that makes the bans **observed** rather than self-attested.

Two rules keep the bans honest:

* **No undeclared mutating capability.** A provider that installs raw node
  classes or raw lowerings (the escape hatch) must declare the write surfaces it
  mutates. An empty write footprint beside a raw node path is refused, because
  the omission of a declaration is not a declaration of innocence (``C7``).
* **One canonical ``attention`` resource.** The host's attention entry point,
  the override slot and ``attn.forward`` hooks all resolve to one domain, so
  every writer of that slot collides deterministically and a truthful
  declaration is admissible under a name the grammar actually has.

The module imports neither Astrid host code nor provider code: the extension
host supplies metadata, an already resolved pure admission function, and the
point's schema document. ``astrid.core.pack.provider_admission`` is the only
implementation; adapters such as ``h3_av.provider`` bind their point to it.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
from collections import Counter
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from types import MappingProxyType
from typing import Any, Callable, Iterable, Mapping, Sequence

import jsonschema
from referencing import Registry
from referencing.exceptions import NoSuchResource, Unresolvable

API_VERSION = 1
SOCKETS = ('actions', 'conditioning', 'model', 'guider', 'sampler_wrap', 'loop', 'media')
EXCLUSIVE_SOCKETS = ('guider', 'loop')
QUALIFIED = re.compile(r'^[a-z][a-z0-9_-]*\.[a-z][a-z0-9_-]*$')

#: The exact grammar of a declarable write surface. It is the same shape the
#: point schema constrains, evaluated once here and never re-derived by string
#: prefixes.
SURFACE = re.compile(
    r'^(?:wrapper:[^/]+/.+'
    r'|object_patch:.+'
    r'|patch_replace:.+'
    r'|weights:.+'
    r'|forward_hook:.+'
    r'|attention(?::.+)?'
    r'|optimized_attention_override'
    r'|denoise_mask_fn)$')

#: Every surface that reaches the host's attention entry point. They share one
#: canonical domain, so two of them never compose by accident, in either
#: declaration order.
ATTENTION_ALIASES = ('optimized_attention_override',)
_ATTENTION_KINDS = ('patch_replace', 'forward_hook')
_ATTENTION_SEGMENTS = ('attn', 'attention')

#: Host-fixed wrapper order. Operations are ordered by what they touch, never
#: alphabetically by pack id, so renaming a pack cannot move a wrapper.
RESOURCE_ORDER = ('attention', 'weights', 'patch_replace', 'forward_hook', 'object_patch',
                  'wrapper', 'denoise_mask_fn')


def freeze(value: Any) -> Any:
    if isinstance(value, Mapping):
        if any(not isinstance(k, str) for k in value):
            raise ValueError('contribution mappings require string keys')
        return MappingProxyType({k: freeze(v) for k, v in sorted(value.items())})
    if isinstance(value, (list, tuple)):
        return tuple(freeze(v) for v in value)
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float) and math.isfinite(value):
        return value
    raise ValueError('contribution metadata must be finite JSON data')


def thaw(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {k: thaw(v) for k, v in value.items()}
    if isinstance(value, tuple):
        return [thaw(v) for v in value]
    return value


@dataclass(frozen=True)
class ProviderContribution:
    id: str
    api: int
    provenance: Mapping[str, Any]
    fields: Mapping[str, Any]
    admit: Callable[[Mapping[str, Any]], str | None] | None = None

    def __post_init__(self):
        object.__setattr__(self, 'provenance', freeze(self.provenance))
        object.__setattr__(self, 'fields', freeze(self.fields))


@dataclass(frozen=True)
class ContributionSnapshot:
    """Single frozen admission authority; serialization preserves its digest."""
    document: Mapping[str, Any]
    digest: str

    def __post_init__(self):
        if not isinstance(self.document, Mapping):
            raise ValueError('H3 contribution snapshot document must be a mapping')
        frozen = freeze(self.document)
        encoded = json.dumps(thaw(frozen), sort_keys=True, separators=(',', ':'), allow_nan=False).encode()
        if hashlib.sha256(encoded).hexdigest() != self.digest or type(frozen.get('api')) is not int or frozen['api'] != API_VERSION:
            raise ValueError('H3 contribution snapshot digest or API mismatch')
        object.__setattr__(self, 'document', frozen)

    def as_dict(self) -> dict[str, Any]:
        return thaw(self.document)

    @classmethod
    def restore(cls, document: Mapping[str, Any], digest: str) -> 'ContributionSnapshot':
        return cls(document, digest)

    @property
    def capabilities(self) -> Mapping[str, Any]:
        return self.document['capabilities']


def _segments(path: str) -> tuple[str, ...]:
    return tuple(segment for segment in re.split(r'[/.]', path) if segment)


def parse_surface(surface: str) -> tuple[str, tuple[str, ...]]:
    """Split a declared surface into its canonical domain and path segments."""
    if surface in ATTENTION_ALIASES or surface == 'attention':
        return 'attention', ()
    if surface == 'denoise_mask_fn':
        return 'denoise_mask_fn', ()
    kind, _, path = surface.partition(':')
    if not path:
        raise ValueError(f'{surface}: a surface needs a kind and a path')
    if kind == 'weights':
        # A weights declaration names the checkpoint, not a Patcher key; keep it
        # opaque so weights:* stays a claim about every weight surface.
        return 'weights', (path,)
    if kind == 'attention' or (kind in _ATTENTION_KINDS
                              and any(segment in _ATTENTION_SEGMENTS for segment in _segments(path))):
        return 'attention', _segments(path)
    if kind not in ('wrapper', 'object_patch', 'patch_replace', 'forward_hook'):
        raise ValueError(f'{surface}: unknown surface kind')
    return kind, _segments(path)


def surfaces_overlap(first: str, second: str) -> bool:
    """Structured overlap: a wildcard matches a segment, a shorter path encloses it.

    ``patch_replace:dit/double_block/*`` therefore conflicts with
    ``patch_replace:dit/double_block/3``, and ``forward_hook:.../blocks.3.attn``
    with ``forward_hook:.../blocks.3.attn.forward``. Prefix string-equality was
    the blind spot that admitted both pairs.
    """
    first_domain, first_segments = parse_surface(first)
    second_domain, second_segments = parse_surface(second)
    if first_domain != second_domain:
        return False
    if first_domain == 'weights':
        return first_segments == second_segments or '*' in (*first_segments, *second_segments)
    if not first_segments or not second_segments:
        # The canonical resource itself owns every path in its domain.
        return True
    for left, right in zip(first_segments, second_segments):
        if left != right and '*' not in (left, right):
            return False
    return True


def resource_rank(surface: str) -> tuple[int, tuple[str, ...]]:
    """Order key by resource type, so operations are host-fixed, not alphabetical."""
    domain, segments = parse_surface(surface)
    rank = RESOURCE_ORDER.index(domain) if domain in RESOURCE_ORDER else len(RESOURCE_ORDER)
    return rank, segments


def wrapper_order(claimed: Mapping[str, Sequence[str]]) -> tuple[str, ...]:
    """Host-fixed wrapper order: by resource type first, never by pack id alone.

    Renaming a pack cannot move a wrapper past a pack that owns a different
    resource type, which is what the alphabetical default silently allowed.
    """
    def key(item: tuple[str, Sequence[str]]):
        provider, surfaces = item
        return (min((resource_rank(surface) for surface in surfaces),
                    default=(len(RESOURCE_ORDER), ())), provider)
    return tuple(provider for provider, _ in sorted(claimed.items(), key=key))


def load_provider_schema(path: str | Path) -> Mapping[str, Any]:
    """Load the point's canonical schema document; the single schema read site."""
    document = json.loads(Path(path).read_text())
    if not isinstance(document, Mapping):
        raise ValueError(f'{path}: a point schema must be a JSON object')
    return document


def _deny_schema_retrieval(uri: str) -> Any:
    raise NoSuchResource(ref=uri)


_LOCAL_SCHEMA_REGISTRY = Registry(retrieve=_deny_schema_retrieval)


def _local_schema(value: Any, owner: str) -> None:
    """A manifest must never cause admission to retrieve an external schema."""
    if isinstance(value, Mapping):
        for keyword in ('$ref', '$dynamicRef', '$recursiveRef', '$schema', '$id'):
            if keyword in value and (not isinstance(value[keyword], str) or not value[keyword].startswith('#')):
                raise ValueError(f'{owner}: parameter schema references must stay inside the manifest')
        for child in value.values():
            _local_schema(child, owner)
    elif isinstance(value, (tuple, list)):
        for child in value:
            _local_schema(child, owner)


def _refuse(first: str, second: str, reason: str) -> None:
    raise ValueError(f'{first} and {second}: {reason}; remove one contribution or change the request.')


def _cost(value: Any, steps: int, owner: str) -> tuple[float, ...]:
    values = list(value) if isinstance(value, (tuple, list)) else [value] * steps
    if len(values) != steps or any(isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or v < 0 for v in values):
        raise ValueError(f'{owner}: cost must be nonnegative evaluations per step, with one value per declared step')
    return tuple(values)


def validate_pair_provenance(rows: Mapping[str, Any]) -> None:
    """Named model failures require observations; native API limits are rules."""
    for kind, row in rows.items():
        pairs = [*row.get('conflicts', ()), *row.get('control_rules', {}).values()]
        for pair in pairs:
            if not isinstance(pair, Mapping):
                raise ValueError(f'{kind}: refusal pair must be an object')
            labels = pair.get('features')
            if (not isinstance(labels, (list, tuple)) or len(labels) != 2
                    or any(not isinstance(label, str) or not label.strip() or label != label.strip()
                           or not label.isprintable() for label in labels)
                    or len(set(labels)) != 2):
                raise ValueError(f'{kind}: conflict features must be exactly two distinct nonempty literal labels')
            if any(not isinstance(pair.get(field), str) or not pair[field].strip() for field in ('reason', 'fix')):
                raise ValueError(f'{kind}: conflict reason and fix must be nonempty strings')
            classification = pair.get('pair_kind')
            if classification not in ('model_failure', 'arrangement_limit', 'capability_limit', 'request_validation'):
                raise ValueError(f'{kind}: refusal pair needs an explicit provenance kind')
            if classification == 'model_failure':
                evidence = pair.get('evidence', {})
                try:
                    if not isinstance(evidence.get('run_reference'), str) or not evidence['run_reference'].strip():
                        raise ValueError('missing run')
                    date.fromisoformat(evidence['date'])
                except (AttributeError, KeyError, TypeError, ValueError):
                    raise ValueError(f'{kind}: model_failure pair requires observed evidence with run_reference and date') from None


SOCKET_OUTPUTS = {'model': 'MODEL', 'conditioning': 'CONDITIONING', 'guider': 'GUIDER',
                  'sampler_wrap': 'SAMPLER', 'loop': 'LATENT'}
SOCKET_INPUTS = {'model': {'model'}, 'conditioning': {'conditioning'},
                 'guider': {'model', 'conditioning'}, 'sampler_wrap': {'sampler'},
                 'loop': {'guider', 'sampler', 'latent', 'sigmas', 'noise'}}
COMPILER_PORTS = {'model': 'MODEL', 'conditioning': 'CONDITIONING', 'guider': 'GUIDER',
                  'sampler': 'SAMPLER', 'latent': 'LATENT', 'sigmas': 'SIGMAS', 'noise': 'NOISE', 'length': 'INT'}


def validate_socket_data(value: Any, label: str) -> None:
    """Socket declarations and converted values never carry local locators."""
    if isinstance(value, Mapping):
        for key, child in value.items():
            if key in {'path', 'local_path', 'bundle', 'manifest_path', 'workflow_path', 'scratch_dir'}:
                raise ValueError(f'{label}: socket data cannot contain local locator key {key}')
            validate_socket_data(child, f'{label}.{key}')
    elif isinstance(value, (list, tuple)):
        for index, child in enumerate(value):
            validate_socket_data(child, f'{label}[{index}]')


def validate_socket_value(value: Any, wire: str, label: str) -> None:
    """Literal inputs have scalar wire types; graph handles come from H3."""
    valid = ((wire == 'INT' and type(value) is int)
             or (wire == 'FLOAT' and type(value) in (int, float) and math.isfinite(value))
             or (wire == 'STRING' and isinstance(value, str))
             or (wire == 'BOOLEAN' and type(value) is bool))
    if not valid:
        raise ValueError(f'{label}: literal value does not match {wire}; graph handles require a compiler source')


def validate_lowering_records(owner: str, fields: Mapping[str, Any]) -> None:
    """Reconcile data-only node calls with the provider's pinned typed surface."""
    validate_socket_data(fields.get('lowerings', ()), owner)
    validate_socket_data(fields.get('mask_claims', ()), owner)
    ports = fields.get('ports', {})
    native_types = {'GRAPH', 'IMAGE', 'AUDIO', 'LATENT', 'CURVE', 'DATA', 'CONDITIONING',
                    'CONDITIONING[]', 'MODEL', 'GUIDER', 'SAMPLER', 'SIGMAS', 'NOISE',
                    'INT', 'FLOAT', 'STRING', 'BOOLEAN', 'MASK'}
    asset_ports = {port for lowering in fields.get('lowerings', ()) for port, spec in lowering['inputs'].items()
                   if 'admitted_asset' in spec and spec['expected_type'] == ports.get(port)}
    if any(wire not in native_types and port not in asset_ports for port, wire in ports.items()):
        raise ValueError(f'{owner}: custom port type requires a declared typed asset loader')
    parameters = fields.get('parameters_schema', {}).get('properties', {})
    identities = {(row['repository'], row['commit'], name)
                  for row in fields.get('nodes', ()) for name in row['classes']}
    ids, exclusive = set(), set()
    for row in fields.get('lowerings', ()):
        name, socket, identity = row['id'], row['socket'], row['node']
        label = f'{owner}.{name}'
        if name in ids:
            raise ValueError(f'{label}: duplicate lowering id')
        ids.add(name)
        if socket not in fields['sockets']:
            raise ValueError(f'{label}: lowering uses an undeclared socket {socket}')
        if socket in EXCLUSIVE_SOCKETS:
            if socket in exclusive:
                raise ValueError(f'{label}: two {socket} lowerings in one pass')
            exclusive.add(socket)
        if (identity['repository'], identity['commit'], identity['class']) not in identities:
            raise ValueError(f'{label}: lowering node is absent from the pinned node inventory')
        if (identity['class'] in {'MiniMaxH3SetAVNoiseMask', 'SetLatentNoiseMask', 'H3V2VGranularFractionalDenoise'}
                or 'noise_mask' in row['inputs'] or 'noise_mask' in row['outputs']):
            raise ValueError(f'{label}: undeclared noise_mask write; use H3 mask_claims')
        if any(port not in ports for port in (*row['inputs'], *row['outputs'])):
            raise ValueError(f'{label}: every input and output needs a declared port type')
        if any(port.startswith('_') or port == 'pass_raw' for port in row['inputs']):
            raise ValueError(f'{label}: lowering inputs cannot set graph construction controls')
        if row['output'] not in row['outputs'] or ports[row['output']] != SOCKET_OUTPUTS[socket]:
            raise ValueError(f'{label}: selected output does not match the {socket} socket')
        supplied = set()
        for port, binding in row['inputs'].items():
            if 'source' in binding:
                source = binding['source']
                supplied.add(source)
                if ports[port] != COMPILER_PORTS[source]:
                    raise ValueError(f'{label}.{port}: compiler source {source} has a different wire type')
            elif 'admitted_asset' in binding or 'audio_occurrence' in binding:
                parameter = binding.get('admitted_asset', binding.get('audio_occurrence'))
                if parameter not in parameters or socket != 'model':
                    raise ValueError(f'{label}.{port}: asset input requires a declared model socket parameter')
                if 'admitted_asset' in binding:
                    loader = binding['loader']
                    if (loader['repository'], loader['commit'], loader['class']) not in identities:
                        raise ValueError(f'{label}.{port}: asset loader is absent from the pinned node inventory')
                    if (binding['expected_type'] != ports[port] or ports[port] in ('INT', 'FLOAT', 'BOOLEAN', 'STRING')
                            or loader['input'].startswith('_') or loader['input'] == 'pass_raw'):
                        raise ValueError(f'{label}.{port}: asset loader requires a matching typed port')
                elif ports[port] != 'AUDIO':
                    raise ValueError(f'{label}.{port}: audio occurrence requires an AUDIO port')
            elif 'parameter' in binding and binding['parameter'] not in parameters:
                raise ValueError(f'{label}.{port}: parameter is not declared in parameters_schema.properties')
            elif 'value' in binding:
                validate_socket_value(binding['value'], ports[port], f'{label}.{port}')
        if (not SOCKET_INPUTS[socket].issubset(supplied)
                or supplied - SOCKET_INPUTS[socket] - ({'length'} if socket == 'loop' else set())):
            raise ValueError(f'{label}: {socket} requires exactly compiler inputs {sorted(SOCKET_INPUTS[socket])}')
        if socket == 'model':
            if row.get('anchor') not in ('loaded', 'after_adapters', 'after_shift', 'before_sample'):
                raise ValueError(f'{label}: model lowering requires a published anchor')
        elif 'anchor' in row:
            raise ValueError(f'{label}: only model lowerings select an anchor')
        if socket == 'conditioning':
            if row.get('stage') not in ('per_branch', 'post_join'):
                raise ValueError(f'{label}: conditioning lowering requires a branch stage')
            if 'branch' in row and row['stage'] != 'per_branch':
                raise ValueError(f'{label}: a branch selector requires per_branch conditioning')
        elif 'stage' in row or 'branch' in row:
            raise ValueError(f'{label}: only conditioning lowerings select a branch stage')
    for claim in fields.get('mask_claims', ()):
        clock = fields.get('clocks', {}).get(claim['during'], {})
        if (claim['during'] not in parameters or clock.get('clock') != 'mask_time'
                or clock.get('space', 'frames') != 'frames'):
            raise ValueError(f'{owner}: mask claim requires a declared mask_time parameter in frames')
        if isinstance(claim['strength'], str) and claim['strength'] not in parameters:
            raise ValueError(f'{owner}: mask strength parameter is not declared')


def resolve_provider_parameters(owner: str, fields: Mapping[str, Any], supplied: Any) -> Any:
    """Resolve top-level defaults and validate the effective, detached object."""
    parameters = thaw(freeze(supplied))
    schema = thaw(fields.get('parameters_schema', {}))
    if isinstance(parameters, dict):
        for name, property_schema in schema.get('properties', {}).items():
            if name not in parameters and isinstance(property_schema, Mapping) and 'default' in property_schema:
                parameters[name] = thaw(freeze(property_schema['default']))
    try:
        jsonschema.Draft202012Validator(schema, registry=_LOCAL_SCHEMA_REGISTRY).validate(parameters)
    except jsonschema.ValidationError as exc:
        _refuse(owner, 'job parameters', exc.message)
    except Unresolvable as exc:
        _refuse(owner, 'job parameters', f'parameter schema reference cannot be resolved inside the manifest: {exc}')
    return parameters


def assemble_snapshot(
    limits: Mapping[str, Any], providers: Sequence[ProviderContribution] = (), *,
    point_dir: str | Path, selected: Sequence[str] = (), used_kinds: Sequence[str] = (),
    job_facts: Mapping[str, Any] | None = None,
    available_requirements: Sequence[str] = (), admitted_actions: Sequence[str] = (),
    requirement_conditions: Sequence[str] = (), native_models: Sequence[Mapping[str, Any]] = (),
    native_host_lock_identity: Mapping[str, Any] | None = None,
    native_runtime: Mapping[str, Any] | None = None, native_workflow_sources: Mapping[str, str] | None = None,
    libraries: Sequence[Mapping[str, Any]] = (),
) -> ContributionSnapshot:
    """Admit once before claim; unused providers add no job requirements or cost.

    ``point_dir`` is the point whose canonical generated schemas bound this
    admission; ``selected`` identifies requested providers while discovery
    retains all admitted metadata. Requirement conditions are explicit facts
    from the host's arrangement analysis, not inferred from a kind's presence.
    """
    facts = freeze(job_facts or {})
    steps = facts.get('steps', 1)
    if isinstance(steps, bool) or not isinstance(steps, int) or steps < 1:
        raise ValueError('job.steps must be a positive integer')
    rows = thaw(freeze(limits))
    schema = load_provider_schema(Path(point_dir) / 'provider.schema.json')
    inventory: dict[str, ProviderContribution] = {
        f'h3_av.{kind.lower()}': ProviderContribution(f'h3_av.{kind.lower()}', API_VERSION,
            {'pack': 'h3_av', 'version': '1', 'digest': hashlib.sha256(json.dumps(row, sort_keys=True).encode()).hexdigest()},
            {'sockets': [], 'footprint': {'writes': [], 'requirements': [], 'refuses': [], 'cost': 0},
             'capabilities': {kind: row},
             **({'models': native_models, 'runtime': native_runtime or {}, 'host_lock_identity': native_host_lock_identity or {}, 'workflow_sources': native_workflow_sources or {}} if kind == 'settings' else {})})
        for kind, row in rows.items()
    }
    kinds: dict[str, str] = {k: f'h3_av.{k.lower()}' for k in rows}
    seen = set(inventory)
    for provider in sorted(providers, key=lambda value: value.id):
        if provider.id in seen:
            _refuse(provider.id, provider.id, 'duplicate contribution id')
        seen.add(provider.id)
    for p in sorted(providers, key=lambda p: p.id):
        if not QUALIFIED.fullmatch(p.id):
            raise ValueError(f'{p.id}: expected a qualified provider id')
        if p.id in inventory or p.id in kinds.values():
            _refuse(p.id, p.id, 'duplicate contribution id')
        if type(p.api) is not int or p.api != API_VERSION:
            raise ValueError(f'{p.id}: unsupported H3 contribution API {p.api}; use {API_VERSION}')
        provenance = p.provenance
        if (not isinstance(provenance, Mapping)
                or provenance.get('pack') != p.id.split('.', 1)[0]
                or not isinstance(provenance.get('version'), str) or not provenance['version'].strip()
                or not isinstance(provenance.get('digest'), str)
                or re.fullmatch(r'(?:[0-9a-f]{12}|[0-9a-f]{64})', provenance['digest']) is None):
            raise ValueError(f'{p.id}: provenance must match its pack and carry a string version and SHA256 digest (registry 12 hex or full 64 hex)')
        try:
            jsonschema.Draft202012Validator(schema, format_checker=jsonschema.FormatChecker()).validate(thaw(p.fields))
            _local_schema(p.fields['parameters_schema'], p.id)
            jsonschema.Draft202012Validator.check_schema(thaw(p.fields['parameters_schema']))
        except (jsonschema.ValidationError, jsonschema.SchemaError) as exc:
            location = '.'.join(str(part) for part in exc.path)
            raise ValueError(f'{p.id}: invalid H3 contribution at {location}: {exc.message}') from None
        sockets = p.fields.get('sockets', ())
        if len(set(sockets)) != len(sockets) or any(s not in SOCKETS for s in sockets):
            raise ValueError(f'{p.id}: invalid sockets')
        validate_lowering_records(p.id, p.fields)
        for action in p.fields.get('actions', ()):
            if action.split('.', 1)[0] != p.provenance['pack']:
                _refuse(p.id, action, 'preprocessing action must belong to its provider pack')
            if action not in admitted_actions:
                _refuse(p.id, action, 'preprocessing action is absent or unadmitted')
        for kind, row in p.fields.get('capabilities', {}).items():
            if not QUALIFIED.fullmatch(kind):
                raise ValueError(f'{p.id}: capability {kind} must be qualified')
            if kind in kinds:
                _refuse(p.id, kinds[kind], f'duplicate capability {kind}')
            kinds[kind] = p.id
            rows[kind] = thaw(row)
        inventory[p.id] = p
    validate_pair_provenance(rows)
    requested = set(selected)
    for kind in used_kinds:
        if kind not in rows:
            _refuse(kind, 'provider inventory', 'capability is absent')
        if rows[kind].get('status') == 'unavailable':
            _refuse(kind, 'job', 'capability is unavailable')
        requested.add(kinds[kind])
    for identifier in sorted(requested):
        if identifier not in inventory:
            _refuse(identifier, 'provider inventory', 'provider is absent')
    active = [inventory[i] for i in sorted(requested)]
    writes: dict[str, list[tuple[str, str, str, str]]] = {}
    owned_surfaces: dict[str, set[str]] = {}
    sockets_used: dict[str, str] = {}
    requirements: set[str] = set()
    total = [0.0] * steps
    effective = {}
    features = (set(facts.get('features', ())) | requested | set(used_kinds)
                | {f'kind={kind}' for kind in used_kinds})
    external_ids = {provider.id for provider in providers}
    for kind in sorted(set(used_kinds)):
        if kinds[kind] not in external_ids:
            continue  # Native validation retains its existing order and messages.
        for pair in sorted(rows[kind].get('conflicts', ()), key=lambda item: (tuple(sorted(item['features'])),
                json.dumps({**thaw(item), 'features': sorted(item['features'])}, sort_keys=True))):
            first, second = sorted(pair['features'])
            if first in features and second in features:
                raise ValueError(f"{first} and {second}: {pair['reason']}; {pair['fix']}")
    for p in active:
        f = p.fields
        for dependency in f.get('dependencies', ()):
            if dependency not in requested:
                _refuse(p.id, dependency, 'required contribution is absent')
        for socket in f.get('sockets', ()):
            if socket in EXCLUSIVE_SOCKETS:
                if socket in sockets_used:
                    _refuse(p.id, sockets_used[socket], f'two {socket} writers in one pass')
                sockets_used[socket] = p.id
        contexts = [(p.id, f.get('footprint'))]
        contexts.extend((kind, rows[kind].get('footprint')) for kind in sorted(set(used_kinds)) if kinds[kind] == p.id)
        provider_cost = [0.0] * steps
        owned_writes = set()
        owned_requirements, owned_refusals, hooks, classes = set(), set(), set(), set()
        self_clocking = False
        aggregate_limits = []
        declared_raw = declared_writes = False
        for origin, footprint in contexts:
            if not isinstance(footprint, Mapping):
                raise ValueError(f'{origin}: footprint required')
            for banned in ('module_patches', 'class_patches', 'outside_scratch', 'http_dependency', 'environment_reads', 'user_folder_reads', 'noise_mask'):
                if footprint.get(banned):
                    _refuse(origin, banned, 'H3 forbids this patch or dependency')
            declared_raw = declared_raw or bool(footprint.get('node_classes') or footprint.get('lowerings'))
            declared_writes = declared_writes or bool(footprint.get('writes'))
            for feature in footprint.get('refuses', ()):
                if feature in features:
                    _refuse(origin, feature, 'declared footprint refusal')
                owned_refusals.add(feature)
            for requirement in footprint.get('requirements', ()):
                if requirement not in available_requirements:
                    _refuse(origin, requirement, 'requirement is missing')
                requirements.add(requirement)
                owned_requirements.add(requirement)
            for write in footprint.get('writes', ()):
                surface, mode, scope = write['surface'], write['mode'], write.get('scope', 'global')
                if not SURFACE.fullmatch(surface) or mode not in ('exclusive', 'additive', 'chain', 'single'):
                    raise ValueError(f'{origin}: invalid footprint write {surface}')
                if scope != 'global' and scope not in {branch['id'] for branch in facts.get('branches', ())}:
                    _refuse(origin, scope, 'footprint branch is absent from the job')
                identity = (surface, mode, scope)
                if identity in owned_writes:
                    continue
                for other_surface, claims in writes.items():
                    if not surfaces_overlap(surface, other_surface):
                        continue
                    for owner, other_origin, other_mode, other_scope in claims:
                        if owner == p.id:
                            continue
                        if (scope == 'global' or other_scope == 'global' or scope == other_scope) and (mode != other_mode or mode in ('exclusive', 'single')):
                            _refuse(p.id, owner, f'{origin} and {other_origin} have incompatible writes to {surface} and {other_surface}')
                writes.setdefault(surface, []).append((p.id, origin, mode, scope))
                owned_writes.add(identity)
                owned_surfaces.setdefault(p.id, set()).add(surface)
            own_limit = footprint.get('cost_limit')
            if own_limit is not None and any(a > b for a, b in zip(_cost(footprint.get('cost', 0), steps, origin),
                                                                  _cost(own_limit, steps, origin))):
                _refuse(origin, f'{origin}.footprint.cost_limit', 'evaluations per step exceed footprint cost limit')
            if footprint.get('aggregate_cost_limit') is not None:
                aggregate_limits.append((origin, _cost(footprint['aggregate_cost_limit'], steps, origin)))
            provider_cost = [a + b for a, b in zip(provider_cost, _cost(footprint.get('cost', 0), steps, origin))]
            hooks.update(footprint.get('runtime_hooks', ()))
            classes.update(footprint.get('node_classes', ()))
            self_clocking = self_clocking or footprint.get('self_clocking', False)
        claimed_live = any(row.get('status') != 'unavailable' for row in f.get('capabilities', {}).values())
        if declared_raw and not declared_writes and claimed_live:
            # C7: a footprint's silence is not an assertion of innocence. A provider
            # that is admitted while installing raw node classes and declaring no
            # write surface has attested nothing, so admission refuses it.
            raise ValueError(
                f'{p.id}: raw node classes or lowerings with no declared write surface; '
                f'an undeclared mutating capability is refused. Declare every surface it writes.')
        for origin, ceiling in aggregate_limits:
            if any(a > b for a, b in zip(provider_cost, ceiling)):
                _refuse(p.id, f'{origin}.footprint.aggregate_cost_limit', 'evaluations per step exceed aggregate cost limit')
        resolve_provider_parameters(p.id, f, facts.get('parameters', {}).get(p.id, {}))
        if f.get('admit') and p.admit is None:
            _refuse(p.id, f['admit'], 'host has not resolved declared admit function')
        if p.admit is not None:
            reason = p.admit(facts)
            if reason is not None:
                _refuse(p.id, 'job', f'admit refused: {reason}')
        total = [a + b for a, b in zip(total, provider_cost)]
        effective[p.id] = {'writes': [{'surface': surface, 'mode': mode, 'scope': scope}
                                     for surface, mode, scope in sorted(owned_writes)],
                           'requirements': sorted(owned_requirements), 'refuses': sorted(owned_refusals),
                           'cost': provider_cost, 'runtime_hooks': sorted(hooks),
                           'node_classes': sorted(classes), 'self_clocking': self_clocking}
    # Native node rows retain pins and conditions, rather than conflating discovery
    # with requirements of an actual emitted graph.
    nodes = [thaw(node) for p in active for node in p.fields.get('nodes', ())]
    if any(p.fields.get('mask_claims') for p in active) and 'masked_edit' not in requirement_conditions:
        # Source-free claims need H3's paired writer; a masked-edit request
        # restricts its existing pre-writer wires and keeps their native pins.
        nodes.extend(thaw(row) for row in limits['edit']['node_requirements']
                     if row.get('when') == 'masked_edit_audio_mask')
    for kind in sorted(set(used_kinds) | set(limits)):
        for requirement in rows[kind].get('node_requirements', ()):
            condition = requirement.get('when')
            # Native graph conditions also cover implicit lowering, such as a
            # placed still with no authored edit grants. External capabilities
            # remain used-only; an unused provider contributes no requirements.
            selected_requirement = (condition in requirement_conditions if condition is not None
                                    else kind in used_kinds)
            if selected_requirement and requirement not in nodes:
                nodes.append(requirement)
    if libraries:
        library_schema = load_provider_schema(Path(point_dir) / 'library.schema.json')
        validator = jsonschema.Draft202012Validator(library_schema)
        for library in libraries:
            try:
                validator.validate(thaw(library['fields']))
            except jsonschema.ValidationError as exc:
                raise ValueError(f"{library['id']}: invalid library metadata: {exc.message}") from None
    claimed = {p.id: sorted(owned_surfaces.get(p.id, ())) for p in active}
    document = freeze({'api': API_VERSION, 'capabilities': rows,
        **({'libraries': sorted(libraries, key=lambda row: row['id'])} if libraries else {}),
        'providers': [{'id': p.id, 'api': p.api, 'provenance': p.provenance, 'fields': p.fields} for p in sorted(inventory.values(), key=lambda p: p.id)],
        'selected': sorted(requested), 'used_kinds': sorted(set(used_kinds)),
        'job_facts': facts, 'requirement_conditions': sorted(set(requirement_conditions)),
        'requirements': sorted(requirements), 'node_requirements': sorted(nodes, key=lambda r: json.dumps(r, sort_keys=True)),
        'model_requirements': [model for p in active for model in p.fields.get('models', ())],
        'wrapper_order': wrapper_order(claimed),
        'cost': total, 'footprints': effective, 'combination_status': 'untested'})
    encoded = json.dumps(thaw(document), sort_keys=True, separators=(',', ':'), allow_nan=False).encode()
    return ContributionSnapshot(document, hashlib.sha256(encoded).hexdigest())

# --------------------------------------------------------------- observation
# The bans above are declarations. These record what execution actually does, so
# an empty footprint cannot pass by staying quiet. A transient patch is a write
# that is undone before the scope closes: the identity diff is blind to it, the
# write journal is not.

_ABSENT = object()


@dataclass(frozen=True)
class WriteEvent:
    surface: str
    attribute: str
    sequence: int


class ProtectedWrites:
    """Journal of writes to protected surfaces, transient or persistent.

    Hand a raw node the value of :meth:`isolate` instead of the protected object
    itself: every write it makes is recorded, including one it restores. Host
    patches installed through :meth:`install` carry a fire counter, so a patch
    that installed and never ran reports a count of zero.
    """

    def __init__(self, declared: Iterable[str] = ()):
        self._declared = tuple(declared)
        self._events: list[WriteEvent] = []
        self._initial: dict[tuple[str, str], Any] = {}
        self._latest: dict[tuple[str, str], Any] = {}
        self._writes: Counter[str] = Counter()
        self._installed: set[str] = set()
        self._fire: Counter[str] = Counter()

    # -- recording --------------------------------------------------------
    def _record(self, surface: str, attribute: str, before: Any) -> None:
        key = (surface, attribute)
        self._initial.setdefault(key, before)
        self._latest[key] = _ABSENT
        self._writes[surface] += 1
        self._events.append(WriteEvent(surface, attribute, len(self._events)))

    def record_write(self, surface: str, attribute: str, before: Any = _ABSENT) -> None:
        """Record a write that happened outside the journal's own isolation."""
        self._record(surface, attribute, before)

    def settle(self, surface: str, attribute: str, value: Any) -> None:
        self._latest[(surface, attribute)] = value

    # -- isolation --------------------------------------------------------
    def isolate(self, target: Any, surface: str) -> 'IsolatedTarget':
        """Wrap a protected object so raw node code cannot touch it silently."""
        return IsolatedTarget(self, target, surface)

    def install(self, surface: str, callable_: Callable[..., Any]) -> Callable[..., Any]:
        """Wrap a host-owned patch so its executions are counted.

        A patch that installed and never ran keeps a count of zero, which is the
        only evidence that separates an inert declaration from a live one.
        """
        self._installed.add(surface)

        def counted(*args: Any, **kwargs: Any) -> Any:
            self._fire[surface] += 1
            return callable_(*args, **kwargs)

        return counted

    # -- reporting --------------------------------------------------------
    @property
    def events(self) -> tuple[WriteEvent, ...]:
        return tuple(self._events)

    @property
    def observed(self) -> tuple[str, ...]:
        return tuple(sorted({event.surface for event in self._events}))

    @property
    def restored(self) -> tuple[tuple[str, str], ...]:
        """Pairs written and put back: invisible to a value diff."""
        return tuple(sorted(key for key in self._latest
                            if self._written(key) > 1 and self._latest[key] is self._initial[key]))

    @property
    def mutated(self) -> tuple[tuple[str, str], ...]:
        """Pairs still changed when the scope closed."""
        return tuple(sorted(key for key in self._latest
                            if self._latest[key] is not self._initial[key]))

    def write_count(self, surface: str) -> int:
        return self._writes[surface]

    def _written(self, key: tuple[str, str]) -> int:
        return sum(1 for event in self._events if (event.surface, event.attribute) == key)

    def fire_count(self, surface: str) -> int:
        return self._fire[surface]

    def findings(self, declared: Iterable[str] | None = None) -> tuple[str, ...]:
        """Surfaces written without a declaration, plus patches that never ran."""
        declared_surfaces = self._declared if declared is None else tuple(declared)
        findings = [f'undeclared surface: {surface}' for surface in self.observed
                    if not any(surfaces_overlap(surface, claim) for claim in declared_surfaces)]
        findings.extend(f'patch installed but never ran: {surface}'
                        for surface in sorted(self._installed) if not self._fire[surface])
        return tuple(sorted(findings))


class IsolatedTarget:
    """A protected object handed to raw node code; every write is journaled."""

    def __init__(self, journal: ProtectedWrites, target: Any, surface: str):
        object.__setattr__(self, '_journal', journal)
        object.__setattr__(self, '_target', target)
        object.__setattr__(self, '_surface', surface)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._target, name)

    def __setattr__(self, name: str, value: Any) -> None:
        self._journal.record_write(self._surface, name, getattr(self._target, name, _ABSENT))
        setattr(self._target, name, value)
        self._journal.settle(self._surface, name, getattr(self._target, name, _ABSENT))

    def __delattr__(self, name: str) -> None:
        self._journal.record_write(self._surface, name, getattr(self._target, name, _ABSENT))
        delattr(self._target, name)
        self._journal.settle(self._surface, name, _ABSENT)

"""The single provider admission authority: one module, observed enforcement.

Admission is a host-owned decision made once, before any claim. This module owns
the whole of it — the surface grammar, structured overlap, the declared-write
ledger, the refusal vocabulary, the host-fixed operation order by resource type
and the execution-time instrumentation that makes the bans **observed** rather
than self-attested. ``astrid.packs.h3_av.shared.contributions`` is the
``h3_av.provider`` adapter over this module and keeps no admission copy of its
own.

149 `MOD-5b` absorbs the last two admission surfaces Steerable-Motion held on its
own copy of this module: the ``conditioning_pair`` reducer socket — one pair
lowering per pass, binding ``conditioning_a`` and ``conditioning_b`` once each
from two distinct named branches — and projection-sourced input bindings, whose
representation is compared with the wire type of the port they feed. Both are
stated here and nowhere else.

149 `MOD-5b-agent-2` parameterizes the last two things this module had fixed for
one pack: the identity its native capability rows carry (``native_pack_id``, so
``steerable_motion.settings`` admits here rather than ``h3_av.settings``) and
the occurrence index a pack's own contract builds (``operations_hook``). Both
default to today's behaviour, so no caller changes and no document gains a key
it did not carry.

Two rules keep the bans honest:

* **No undeclared mutating capability.** The host reports what executed through
  ``job.observed_writes``; a surface the host saw that no declaration reaches is
  refused, so a transient ``mutate -> restore`` patch and a persistent mutation
  are both caught by the write instrumentation rather than by an identity diff
  (``C7``).
* **One canonical ``attention`` resource.** The host's attention entry point,
  block replacements, ``attn.forward`` hooks and the override slot all resolve to
  one domain, so every writer of those rows collides deterministically and a
  truthful declaration is admissible under a name the grammar actually has.

The module imports neither Astrid host code nor provider code: the extension host
supplies metadata, an already resolved pure admission function, and the point's
schema directory. The write vocabulary has exactly one home — the generated point
schema — which :func:`write_grammar` reads; nothing here re-spells it.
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
SOCKETS = ('actions', 'conditioning', 'conditioning_pair', 'model', 'guider', 'sampler_wrap', 'loop', 'media')
EXCLUSIVE_SOCKETS = ('guider', 'loop', 'conditioning_pair')
QUALIFIED = re.compile(r'^[a-z][a-z0-9_-]*\.[a-z][a-z0-9_-]*$')
#: The pack half of a qualified id, and the one home for a native capability's
#: pack prefix: a pack other than ``h3_av`` names its own rows with it, so the
#: inventory this module admits is the pack's rather than this adapter's.
PACK_ID = re.compile(r'^[a-z][a-z0-9_-]*$')
#: The generated point schemas admission reads: the write vocabulary and the
#: library metadata contract. Their directory is the adapter's to name, since
#: the point is the pack's and this module is generic.
PROVIDER_SCHEMA = 'provider.schema.json'
LIBRARY_SCHEMA = 'library.schema.json'
# The two verbs the canonical vocabulary does not have: ``pull`` adds to the
# logits and may be stacked, ``share`` redistributes probability mass, so at
# most one share reaches a set of rows. The schema names them; the module owns
# their algebra.
ATTENTION_MODES = ('pull', 'share')
# One canonical ``attention`` resource: the override slot (the host's own
# setter), block replacements and ``attn.forward`` all bias the same rows.
ATTENTION = 'attention'
ATTENTION_SURFACE = 'optimized_attention_override'
# Host-fixed operation order by resource type, never alphabetical by pack id, so
# renaming a pack cannot move which wrapper sits outside. A remaining tie is
# refused rather than guessed.
RESOURCE_ORDER = (ATTENTION, 'conditioning', 'model', 'weights', 'denoise_mask_fn',
                  'patch_replace', 'forward_hook', 'object_patch', 'wrapper', 'raw_node')


def load_provider_schema(path: str | Path) -> Mapping[str, Any]:
    """Load a point's canonical schema document; the single schema read site."""
    document = json.loads(Path(path).read_text())
    if not isinstance(document, Mapping):
        raise ValueError(f'{path}: a point schema must be a JSON object')
    return document


def write_grammar(schema: Mapping[str, Any]) -> tuple[re.Pattern, tuple[str, ...]]:
    """``(surface pattern, declared verbs)``: the point schema's write grammar.

    Every consumer binds this pair instead of re-spelling it, so a declaration
    the generated schema rejects is rejected here too and the vocabulary has one
    home.
    """
    item = schema['properties']['footprint']['properties']['writes']['items']
    return re.compile(item['properties']['surface']['pattern']), tuple(item['properties']['mode']['enum'])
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


def _surface_parts(surface: str) -> tuple[str, str | None, tuple[str, ...]]:
    """``(kind, block, path segments)``: the one reading of a declared surface.

    ``block`` is the index after ``double_block`` or ``blocks``, ``*`` when the
    marker names no index, and ``None`` when the path has no marker.
    """
    kind, _, rest = surface.partition(':')
    # The engine spells a replacement key as a tuple repr: ('double_block', 3).
    separators = r"[./(),' ]" if kind == 'patch_replace' else r'[./]'
    path = tuple(part for part in re.split(separators, rest) if part)
    # The override slot is the same target under its own name or a model path.
    if kind == ATTENTION_SURFACE or (kind == 'object_patch' and path[-1:] == (ATTENTION_SURFACE,)):
        kind = ATTENTION
    block = None
    for marker in ('double_block', 'blocks'):
        if marker in path:
            block = next(iter(path[path.index(marker) + 1:]), '*')
            break
    return kind, block, path


def resource_of(surface: str) -> str:
    """The single canonical resource a write reaches.

    ``attention`` covers the override slot (the host's own setter), block
    replacements, and object patches or hooks targeting ``attn``: they bias the
    same softmax rows, so one resource owns them rather than aliases that could
    be held at once.
    """
    kind, _, path = _surface_parts(surface)
    if (kind == ATTENTION
            or (kind == 'patch_replace' and path[:2] == ('dit', 'double_block'))
            or (kind in ('object_patch', 'forward_hook') and 'attn' in path)):
        return ATTENTION
    if kind == 'wrapper' and path:
        # Two wrappers on one call share the call: the wrapper key names the
        # wrapper, never the resource.
        return f'wrapper:{path[0]}'
    return surface


def _resource_rank(surface: str) -> int:
    kind = resource_of(surface).partition(':')[0]
    return RESOURCE_ORDER.index(kind) if kind in RESOURCE_ORDER else len(RESOURCE_ORDER)


def _path_overlap(first: tuple[str, ...], second: tuple[str, ...]) -> bool:
    """Semantic path overlap: ``*`` matches one segment, a prefix nests inside."""
    return all(left == right or '*' in (left, right) for left, right in zip(first, second))


def surfaces_overlap(first: str, second: str) -> bool:
    """Structured overlap, so a wildcard or a nesting prefix is a conflict.

    ``weights:*`` is a conservative declaration, not an actual Patcher key, and
    the same reading admits ``double_block/*`` beside ``double_block/3``.
    """
    if first == second:
        return True
    first_kind, _, first_path = _surface_parts(first)
    second_kind, _, second_path = _surface_parts(second)
    return first_kind == second_kind and _path_overlap(first_path, second_path)


def _path_contains(declared: tuple[str, ...], observed: tuple[str, ...]) -> bool:
    """``declared`` reaches every row ``observed`` names: a prefix, ``*`` a whole level."""
    return len(declared) <= len(observed) and all(
        left == right or left == '*' for left, right in zip(declared, observed))


def declaration_contains(declared: str, observed: str) -> bool:
    """One-way containment: every row ``observed`` reaches, ``declared`` reaches too.

    An observed write is accepted only when a declaration fully contains it, so
    a narrow declaration (``double_block/3``) never vouches for a broader write
    (``dit``). Conflicts keep the symmetric :func:`surfaces_overlap`.
    """
    if declared == observed:
        return True
    declared_kind, _, declared_path = _surface_parts(declared)
    observed_kind, _, observed_path = _surface_parts(observed)
    return declared_kind == observed_kind and _path_contains(declared_path, observed_path)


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


def _attention_rows(surface: str) -> tuple[str, ...]:
    """The softmax rows an ``attention`` surface reaches, as an overlap path.

    Empty means all of them. A block index names the rows whatever the spelling
    around it; without one, the target's own path does.
    """
    kind, block, path = _surface_parts(surface)
    if kind == ATTENTION or block == '*':
        return ()  # the override setter, or every block
    if block is not None:
        return ('', block)  # no parsed path has an empty segment to collide with
    return path


def _competes(first: str, second: str) -> bool:
    """Two declared writes reach the same rows.

    The ``attention`` resource decides first, by the rows a spelling reaches.
    Then a wrapper entry: a wrapper's declared key names the entry it installs,
    and :func:`enforcement_plan` orders the entries of one call by that
    declaration -- exactly as it orders wrappers on different calls -- so two
    wrappers on one call with different keys are two ordered entries, never a
    tie on the pack name. Every other write is decided by the one resource it
    reaches.
    """
    if resource_of(first) == ATTENTION and resource_of(second) == ATTENTION:
        return _path_overlap(_attention_rows(first), _attention_rows(second))
    if _surface_parts(first)[0] == 'wrapper' or _surface_parts(second)[0] == 'wrapper':
        return surfaces_overlap(first, second)
    if resource_of(first) == resource_of(second):
        return True  # one key, one override slot: the resource decides
    return surfaces_overlap(first, second)


def _conflict(writer: str, owner: str, first: tuple, second: tuple, ordered: bool = False) -> None:
    """Refuse two writes reaching the same rows without a provable order.

    A write is ``(origin, surface, mode, may_skip_inner)``. The host fixes the
    order: exclusion first, then the pulls sum, then the one share applies, so
    the composable verbs on the ``attention`` resource are ``pull``, ``share``
    and ``exclusive``. A ``chain`` needs the manifest to say which writer sits
    outside, so a tie refuses unless ``dependencies`` orders the two writers —
    and when it does, that declared order is the one the host honours.
    """
    origin, surface, mode, skip_inner = first
    other_origin, other_surface, other_mode, other_skip = second
    if {mode, other_mode} == {'pull', 'share'} or mode == other_mode == 'pull':
        return  # Sum the pulls, then apply the one share; nothing is guessed.
    if mode != other_mode or mode in ('exclusive', 'single'):
        _refuse(writer, owner, f'{origin} and {other_origin} have incompatible writes to {surface} and {other_surface}')
    if mode == 'share':
        _refuse(writer, owner, f'{origin} and {other_origin} both share the {ATTENTION} rows')
    if mode == 'chain':
        if skip_inner != other_skip:
            forecasting, every_step = (origin, other_origin) if skip_inner else (other_origin, origin)
            _refuse(writer, owner,
                    f'{forecasting} declares may_skip_inner, so it can skip evaluations inside {every_step}')
        if ordered:
            return  # The dependency decides which writer sits outside the other.
        if _surface_parts(surface)[0] == 'wrapper':
            call = resource_of(surface).partition(':')[2]
            _refuse(writer, owner, f'{origin} and {other_origin} wrap {call} without a declared order')
        _refuse(writer, owner, f'{origin} and {other_origin} chain {surface} without a declared order')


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


SOCKET_OUTPUTS = {'model': 'MODEL', 'conditioning': 'CONDITIONING', 'conditioning_pair': 'CONDITIONING',
                  'guider': 'GUIDER', 'sampler_wrap': 'SAMPLER', 'loop': 'LATENT'}
SOCKET_INPUTS = {'model': {'model'}, 'conditioning': {'conditioning'},
                 'conditioning_pair': {'conditioning_a', 'conditioning_b'},
                 'guider': {'model', 'conditioning'}, 'sampler_wrap': {'sampler'},
                 'loop': {'guider', 'sampler', 'latent', 'sigmas', 'noise'}}
COMPILER_PORTS = {'model': 'MODEL', 'conditioning': 'CONDITIONING',
                  'conditioning_a': 'CONDITIONING', 'conditioning_b': 'CONDITIONING', 'guider': 'GUIDER',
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


# --- Projection-sourced input bindings ---------------------------------------
#
# 149 `MOD-5b` absorbs the projection half of Steerable-Motion's reference
# contract here, beside the port tables it is bound to: one projection feeds one
# input port, so its representation and that port's wire type are compared where
# the port itself is declared. The occurrence-side contract
# (``astrid.packs.h3_av.shared.references``) keeps its own, different notion of a
# typed projection — a mechanism placement — and neither re-spells the other.

#: The representations a projection lowers into. A port's wire type decides
#: which of them it can carry.
PROJECTION_OUTPUTS = ('scalar', 'string', 'asset')
#: The whole of a projection declaration: one signal, exactly one primary
#: reference (``follow`` or ``pinned``), the preset that lowers it and the
#: representation it lowers into.
PROJECTION_FIELDS = frozenset({'signal', 'follow', 'pinned', 'preset', 'output', 'asset_type'})
#: The closed set of lowerings a projection preset may name.
LOWERING_PRESETS = ('scalar_per_frame', 'scalar_per_group', 'constant_only', 'events_per_frame', 'custom')
#: The frozen shape of the projected action result the host returns for a port.
PROJECTION_RESULT_FIELDS = frozenset({'signal', 'preset', 'source_digest', 'handle', 'value'})
#: A pinned primary reference is the source digest, never a positional index.
_PINNED = re.compile(r'^[0-9a-f]{64}$')
#: A typed asset names its wire type in the port vocabulary's own spelling.
_ASSET_TYPE = re.compile(r'^[A-Z][A-Z0-9_]{0,63}$')

# The refusal codes a projection binding is refused by name with.
MALFORMED_BINDING = 'malformed_input_binding'
MISSING_PRIMARY_REFERENCE = 'missing_primary_reference'
POSITIONAL_OCCURRENCE_ID = 'positional_occurrence_id'
UNKNOWN_LOWERING_PRESET = 'unknown_lowering_preset'
UNKNOWN_PROJECTION_OUTPUT = 'unknown_projection_output'
MISSING_ASSET_TYPE = 'missing_asset_type'
UNEXPECTED_ASSET_TYPE = 'unexpected_asset_type'
MISMATCHED_PROJECTION_PORT = 'mismatched_projection_port'
DYNAMIC_BINDING_ON_SCALAR = 'dynamic_binding_on_scalar'


def _refuse_projection(code: str, detail: str, remedy: str) -> None:
    """One named projection refusal: its stable code, the detail, one remedy."""
    raise ValueError(f'{code}: {detail}; {remedy}')


def require_static_target(operation_key: str, row: Mapping[str, Any], *, is_dynamic: bool) -> dict[str, Any]:
    """A dynamic binding sent to a scalar-only operation is refused by name (T14).

    Scalar-only means a numeric value with no media components on the
    declaration or on any provider choice of the indexed operation.
    """
    if (is_dynamic and row.get('schema', {}).get('type') == 'number' and not row.get('components')
            and not any(choice['components'] for choice in row.get('choices', ()))):
        _refuse_projection(DYNAMIC_BINDING_ON_SCALAR,
                           f'dynamic binding sent to the scalar-only operation {operation_key}',
                           'bind a static value, or target an operation that declares a sampling spec')
    return {'status': 'accepted', 'operation': operation_key}


def admit_projection_binding(owner: str, binding: Any, *, target: Mapping[str, Any] | None = None,
                             is_dynamic: bool = False) -> dict[str, Any]:
    """Admit a ``projection``-sourced input binding.

    A projection binding is exactly ``{"projection": {...}}``. Its inner object
    names one ``signal`` and exactly one primary reference — ``follow`` (the
    occurrence it tracks, the default) or ``pinned`` (the source digest it is
    frozen to) — plus the ``preset`` that lowers it and the ``output`` the preset
    lowers into. When the caller has already resolved the operation this port
    feeds (``target``), a dynamic binding sent to a scalar-only target is refused
    by name (``T14``).
    """
    if not isinstance(binding, Mapping) or set(binding) != {'projection'}:
        _refuse_projection(MALFORMED_BINDING, f"{owner}: a projection source is exactly {{'projection': {{...}}}}",
                           "wrap the projection in a single 'projection' key")
    projection = binding['projection']
    if not isinstance(projection, Mapping):
        _refuse_projection(MALFORMED_BINDING, f'{owner}: projection must be an object',
                           'declare the projection as an object')
    projection = thaw(projection)
    unknown = sorted(set(projection) - PROJECTION_FIELDS)
    if unknown:
        _refuse_projection(MALFORMED_BINDING, f'{owner}: projection has unknown fields {unknown}',
                           f'use only {sorted(PROJECTION_FIELDS)}')

    signal = projection.get('signal')
    if not isinstance(signal, str) or not signal.strip():
        _refuse_projection(MISSING_PRIMARY_REFERENCE, f'{owner}: projection must name its signal',
                           'name the signal this port is projected from')
    if ('follow' in projection) == ('pinned' in projection):
        _refuse_projection(MISSING_PRIMARY_REFERENCE,
                           f'{owner}: projection {signal} must carry exactly one primary reference, a follow or a pinned digest',
                           'follow the song by default, or pin the source digest explicitly')
    if 'follow' in projection:
        follow = projection['follow']
        if not isinstance(follow, str) or not follow.strip() or follow.lstrip('+-').isdigit():
            _refuse_projection(POSITIONAL_OCCURRENCE_ID,
                               f'{owner}: projection {signal} follows {follow!r}, which is not a durable occurrence id',
                               'name the occurrence with a durable identity, not a positional index')
    else:
        pinned = projection['pinned']
        if not isinstance(pinned, str) or not _PINNED.fullmatch(pinned):
            _refuse_projection(MISSING_PRIMARY_REFERENCE, f'{owner}: projection {signal} is not pinned to a sha256 digest',
                               'pin the source digest as 64 lowercase hex characters')

    preset = projection.get('preset')
    if preset not in LOWERING_PRESETS:
        _refuse_projection(UNKNOWN_LOWERING_PRESET,
                           f'{owner}: projection {signal} declares unknown lowering preset {preset!r}',
                           f'use one of {list(LOWERING_PRESETS)}')
    output = projection.get('output')
    if output not in PROJECTION_OUTPUTS:
        _refuse_projection(UNKNOWN_PROJECTION_OUTPUT,
                           f'{owner}: projection {signal} lowers to unknown representation {output!r}',
                           f'use one of {list(PROJECTION_OUTPUTS)}')
    asset_type = projection.get('asset_type')
    if output == 'asset':
        if not isinstance(asset_type, str) or not _ASSET_TYPE.fullmatch(asset_type):
            _refuse_projection(MISSING_ASSET_TYPE,
                               f'{owner}: projection {signal} lowers to a typed asset, but declares no asset_type',
                               "name the asset's wire type, e.g. CURVE")
    elif asset_type is not None:
        _refuse_projection(UNEXPECTED_ASSET_TYPE,
                           f'{owner}: projection {signal} declares asset_type {asset_type!r} but lowers to {output}',
                           'drop asset_type, or lower to an asset')

    if target is not None:
        require_static_target(f'{target["operation"]}@{target["version"]}', target, is_dynamic=is_dynamic)
    return {'status': 'accepted', 'binding': {'projection': projection}, 'output': output}


def mismatched_projection_port(owner: str, projection: Mapping[str, Any], port_wire: str) -> dict[str, Any]:
    """A projection must lower into a representation its port's wire type carries."""
    output = projection['output']
    if output == 'scalar':
        matches = port_wire in ('FLOAT', 'INT')
    elif output == 'string':
        matches = port_wire == 'STRING'
    else:
        matches = projection.get('asset_type') == port_wire
    if not matches:
        _refuse_projection(MISMATCHED_PROJECTION_PORT,
                           f'{owner}: a {output} projection cannot feed a {port_wire} port',
                           "lower the projection into the port's declared representation")
    return {'status': 'accepted', 'output': output, 'port': port_wire}


def _validate_pair_record(label: str, row: Mapping[str, Any], ports: Mapping[str, str]) -> None:
    """One reducer takes exactly A and B, each once, from two distinct named branches."""
    pair = row.get('pair')
    if (not isinstance(pair, Mapping) or set(pair) != {'a', 'b'}
            or not all(isinstance(pair[key], str) and pair[key].strip() for key in ('a', 'b'))):
        raise ValueError(f'{label}: conditioning_pair requires pair.a and pair.b branch ids')
    if pair['a'] == pair['b']:
        raise ValueError(f"{label}: duplicate pair target {pair['a']}; the pair needs two distinct branches")
    sources = [binding['source'] for binding in row['inputs'].values() if 'source' in binding]
    if len(row['inputs']) != 2 or sorted(sources) != ['conditioning_a', 'conditioning_b']:
        raise ValueError(f'{label}: conditioning_pair binds conditioning_a and conditioning_b once each, on two ports')
    report = row.get('report')
    if report is not None and (report not in row['outputs'] or report == row['output']
                               or ports[report] != 'STRING'):
        raise ValueError(f'{label}: report must name one declared STRING output other than the joined conditioning')


def pair_lowering(fields: Mapping[str, Any]) -> Mapping[str, Any] | None:
    """The one data-only pair reducer a provider declares, or ``None``."""
    rows = [row for row in fields.get('lowerings', ()) if row['socket'] == 'conditioning_pair']
    if len(rows) > 1:
        raise ValueError('two conditioning_pair lowerings in one pass')
    return rows[0] if rows else None


def validate_lowering_records(owner: str, fields: Mapping[str, Any]) -> None:
    """Reconcile data-only node calls with the provider's pinned typed surface.

    One rule, stated once: a lowering declares its output slots and returns
    exactly those, all-or-nothing, and an asset binds to a lowering of **any**
    declared kind. ``RS1.9`` deletes the wire format's ``model``-only asset rule
    rather than keeping it beside ``references.admit_lowering``, which is the
    contract of record for both halves.
    """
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
                if parameter not in parameters:
                    raise ValueError(f'{label}.{port}: asset input requires a declared parameter')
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
            elif 'projection' in binding:
                admit_projection_binding(f'{label}.{port}', binding)
                mismatched_projection_port(f'{label}.{port}', binding['projection'], ports[port])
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
        if socket == 'conditioning_pair':
            _validate_pair_record(label, row, ports)
        elif 'pair' in row or 'report' in row:
            raise ValueError(f'{label}: only a conditioning_pair lowering names a pair or report')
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
    selected: Sequence[str] = (), used_kinds: Sequence[str] = (),
    job_facts: Mapping[str, Any] | None = None,
    available_requirements: Sequence[str] = (), admitted_actions: Sequence[str] = (),
    requirement_conditions: Sequence[str] = (), native_models: Sequence[Mapping[str, Any]] = (),
    native_host_lock_identity: Mapping[str, Any] | None = None,
    native_runtime: Mapping[str, Any] | None = None, native_workflow_sources: Mapping[str, str] | None = None,
    libraries: Sequence[Mapping[str, Any]] = (),
    operations_hook: Callable[[Mapping[str, Any]], Mapping[str, Any]] | None = None,
    native_pack_id: str = 'h3_av', point_dir: str | Path,
) -> ContributionSnapshot:
    """Admit once before claim; unused providers add no job requirements or cost.

    ``selected`` identifies requested providers, while discovery retains all
    admitted metadata. Requirement conditions are explicit facts from H3's
    existing arrangement analysis, not inferred from a kind's mere presence.

    ``native_pack_id`` names the pack whose native capabilities ``limits``
    carries, so a pack other than ``h3_av`` admits its own inventory
    (``steerable_motion.settings``) through this one module; the default leaves
    every existing caller byte-identical. ``operations_hook`` is the pack's
    occurrence index — the adapter that owns the occurrence contract passes
    ``operation_index`` — and the returned document then carries the
    ``operations`` key this module cannot build for itself. Both are optional:
    with neither, admission is exactly as before.
    """
    if not PACK_ID.fullmatch(native_pack_id):
        raise ValueError(f'native_pack_id must name a pack: {native_pack_id!r}')
    facts = freeze(job_facts or {})
    steps = facts.get('steps', 1)
    if isinstance(steps, bool) or not isinstance(steps, int) or steps < 1:
        raise ValueError('job.steps must be a positive integer')
    for name, fingerprint in facts.get('core_functions', {}).items():
        if not isinstance(name, str) or not name or not isinstance(fingerprint, str) or not fingerprint:
            raise ValueError('job.core_functions must name each boundary function and its fingerprint')
    for identifier, surfaces in (facts.get('observed_writes') or {}).items():
        if (not isinstance(identifier, str) or not identifier or isinstance(surfaces, (str, bytes))
                or any(not isinstance(surface, str) or not surface for surface in surfaces)):
            raise ValueError('job.observed_writes must name each contribution and the surfaces it touched')
    rows = thaw(freeze(limits))
    schema = load_provider_schema(Path(point_dir) / PROVIDER_SCHEMA)
    surface_pattern, write_modes = write_grammar(schema)
    inventory: dict[str, ProviderContribution] = {
        f'{native_pack_id}.{kind.lower()}': ProviderContribution(f'{native_pack_id}.{kind.lower()}', API_VERSION,
            {'pack': native_pack_id, 'version': '1', 'digest': hashlib.sha256(json.dumps(row, sort_keys=True).encode()).hexdigest()},
            {'sockets': [], 'footprint': {'writes': [], 'requirements': [], 'refuses': [], 'cost': 0},
             'capabilities': {kind: row},
             **({'models': native_models, 'runtime': native_runtime or {}, 'host_lock_identity': native_host_lock_identity or {}, 'workflow_sources': native_workflow_sources or {}} if kind == 'settings' else {})})
        for kind, row in rows.items()
    }
    kinds: dict[str, str] = {k: f'{native_pack_id}.{k.lower()}' for k in rows}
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
    writes: dict[str, list[tuple[str, str, str, str, bool]]] = {}
    # The host's own observation of what executed, never the manifest's claim.
    observed: dict[str, set[str]] = {}
    for identifier, surfaces in (facts.get('observed_writes') or {}).items():
        owner = kinds.get(identifier, identifier)
        if owner not in inventory:
            _refuse(identifier, 'provider inventory', 'observed writes name an absent contribution')
        if owner not in requested:
            _refuse(identifier, 'job', 'observed writes come from outside this pass')
        observed.setdefault(owner, set()).update(surfaces)
    sockets_used: dict[str, str] = {}
    requirements: set[str] = set()
    total = [0.0] * steps
    effective: dict[str, dict[str, Any]] = {}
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
        for origin, footprint in contexts:
            if not isinstance(footprint, Mapping):
                raise ValueError(f'{origin}: footprint required')
            for banned in ('module_patches', 'class_patches', 'outside_scratch', 'http_dependency', 'environment_reads', 'user_folder_reads', 'noise_mask'):
                if footprint.get(banned):
                    _refuse(origin, banned, 'H3 forbids this patch or dependency')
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
                if not surface_pattern.fullmatch(surface) or mode not in write_modes:
                    raise ValueError(f'{origin}: invalid footprint write {surface}')
                skip_inner = write.get('may_skip_inner', False)
                if not isinstance(skip_inner, bool):
                    raise ValueError(f'{origin}: may_skip_inner must be a boolean')
                if skip_inner and mode != 'chain':
                    raise ValueError(f'{origin}: may_skip_inner requires a chain wrapper')
                if mode in ATTENTION_MODES and resource_of(surface) != ATTENTION:
                    raise ValueError(f'{origin}: {mode} requires the canonical {ATTENTION} resource')
                if _surface_parts(surface)[0] == ATTENTION and surface != ATTENTION_SURFACE:
                    # ``object_patch:`` names a dotted model path; the override
                    # slot is a transformer_options key with a truthful name.
                    _refuse(origin, ATTENTION_SURFACE,
                            f'{surface} labels the {ATTENTION} override slot as a model path')
                if scope != 'global' and scope not in {branch['id'] for branch in facts.get('branches', ())}:
                    _refuse(origin, scope, 'footprint branch is absent from the job')
                identity = (surface, mode, scope, skip_inner)
                if identity in owned_writes:
                    continue
                for other_surface, claims in writes.items():
                    if not _competes(surface, other_surface):
                        continue
                    for owner, other_origin, other_mode, other_scope, other_skip in claims:
                        if not (scope == 'global' or other_scope == 'global' or scope == other_scope):
                            continue
                        if owner == p.id:
                            # One share per row is the row's rule, not the pack's.
                            if mode == other_mode == 'share':
                                _refuse(surface, other_surface,
                                        f'{p.id} declares two shares over the {ATTENTION} rows')
                            continue
                        ordered = (owner in f.get('dependencies', ())
                                   or p.id in inventory[owner].fields.get('dependencies', ()))
                        _conflict(p.id, owner, (origin, surface, mode, skip_inner),
                                  (other_origin, other_surface, other_mode, other_skip), ordered)
                writes.setdefault(surface, []).append((p.id, origin, mode, scope, skip_inner))
                owned_writes.add(identity)
            cost = _cost(footprint.get('cost', 0), steps, origin)
            own_limit = footprint.get('cost_limit')
            if own_limit is not None and any(a > b for a, b in zip(cost, _cost(own_limit, steps, origin))):
                _refuse(origin, f'{origin}.footprint.cost_limit', 'evaluations per step exceed footprint cost limit')
            if footprint.get('aggregate_cost_limit') is not None:
                aggregate_limits.append((origin, _cost(footprint['aggregate_cost_limit'], steps, origin)))
            provider_cost = [a + b for a, b in zip(provider_cost, cost)]
            hooks.update(footprint.get('runtime_hooks', ()))
            classes.update(footprint.get('node_classes', ()))
            self_clocking = self_clocking or footprint.get('self_clocking', False)
        declared = {write[0] for write in owned_writes}
        for surface in sorted(observed.get(p.id, ())):
            if not surface_pattern.fullmatch(surface):
                raise ValueError(f'{p.id}: invalid observed write {surface}')
            if not any(declaration_contains(claim, surface) for claim in declared):
                # A narrowing declaration does not vouch for a broader write;
                # a transient ``mutate -> restore`` patch and a persistent
                # mutation are both writes the host saw, so both are caught.
                _refuse(p.id, surface, 'undeclared mutating capability observed at execution')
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
        effective[p.id] = {'writes': [{'surface': surface, 'mode': mode, 'scope': scope,
                                       **({'may_skip_inner': True} if skip_inner else {})}
                                      for surface, mode, scope, skip_inner in sorted(owned_writes)],
                           'requirements': sorted(owned_requirements), 'refuses': sorted(owned_refusals),
                           'cost': provider_cost, 'runtime_hooks': sorted(hooks),
                           'node_classes': sorted(classes), 'self_clocking': self_clocking}
    # The two claims no manifest can declare its way out of. A pack that ships
    # raw node code and declares no write is not declaring nothing: nothing in
    # its manifest bounds that code, so its claim is exclusive over the whole
    # model — marked for isolation when it is alone in the pass, refused beside
    # another writer. A wrapper that may skip its inner evaluations refuses
    # beside any other per-step write, because no consumer can declare yet that
    # it tolerates a skipped step.
    for p in active:
        if p.fields.get('nodes') and not effective[p.id]['writes']:
            effective[p.id]['raw_exclusive'] = True
    for owner in sorted(effective):
        rival = next((other for other in sorted(effective)
                      if other != owner and effective[other]['writes']), None)
        if rival is None:
            continue
        if effective[owner].get('raw_exclusive'):
            _refuse(owner, rival, f'{owner} declares raw node code with no write footprint, '
                                  'which is exclusive over the whole model')
        if any(write.get('may_skip_inner') for write in effective[owner]['writes']):
            _refuse(owner, rival, f'{owner} declares may_skip_inner, so it can skip evaluations inside {rival}')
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
        library_schema = load_provider_schema(Path(point_dir) / LIBRARY_SCHEMA)
        validator = jsonschema.Draft202012Validator(library_schema)
        for library in libraries:
            try:
                validator.validate(thaw(library['fields']))
            except jsonschema.ValidationError as exc:
                raise ValueError(f"{library['id']}: invalid library metadata: {exc.message}") from None
    providers_document = [{'id': p.id, 'api': p.api, 'provenance': p.provenance, 'fields': p.fields}
                          for p in sorted(inventory.values(), key=lambda p: p.id)]
    document = freeze({'api': API_VERSION, 'capabilities': rows,
        **({'operations': operations_hook({'providers': providers_document, 'capabilities': rows})}
           if operations_hook is not None else {}),
        **({'libraries': sorted(libraries, key=lambda row: row['id'])} if libraries else {}),
        'providers': providers_document,
        'selected': sorted(requested), 'used_kinds': sorted(set(used_kinds)),
        'job_facts': facts, 'requirement_conditions': sorted(set(requirement_conditions)),
        'requirements': sorted(requirements), 'node_requirements': sorted(nodes, key=lambda r: json.dumps(r, sort_keys=True)),
        'model_requirements': [model for p in active for model in p.fields.get('models', ())],
        'cost': total, 'footprints': effective, 'combination_status': 'untested'})
    encoded = json.dumps(thaw(document), sort_keys=True, separators=(',', ':'), allow_nan=False).encode()
    return ContributionSnapshot(document, hashlib.sha256(encoded).hexdigest())


def core_function_identity(snapshot: ContributionSnapshot) -> Mapping[str, str]:
    """Boundary core-function fingerprints the host recorded at admission."""
    return freeze(snapshot.document['job_facts'].get('core_functions', {}))


def verify_core_function_identity(snapshot: ContributionSnapshot, observed: Mapping[str, Any]) -> None:
    """Backstop: a boundary core function that moved under a live job refuses."""
    for name, fingerprint in core_function_identity(snapshot).items():
        if observed.get(name) != fingerprint:
            raise ValueError(f'{name}: boundary core function changed under the admitted job; '
                             'remove one contribution or change the request.')


def enforcement_plan(snapshot: ContributionSnapshot) -> dict[str, Any]:
    """What admission decided, for a host that must instrument it.

    A pure projection of the frozen document, never of the manifest's claims:
    one canonical entry per resource, the host-fixed operation order by resource
    type, every protected surface, the isolated raw nodes and the boundary
    identity backstop.
    """
    document = snapshot.as_dict()
    depths = _dependency_depths(document)
    operations, resources, protected = [], {}, []
    for owner in document['selected']:
        for write in document['footprints'][owner]['writes']:
            resource = resource_of(write['surface'])
            operations.append({'order': 0, 'owner': owner, 'surface': write['surface'],
                               'resource': resource, 'mode': write['mode'], 'scope': write['scope'],
                               'may_skip_inner': bool(write.get('may_skip_inner'))})
            entry = resources.setdefault(resource, {'resource': resource, 'owners': [], 'surfaces': []})
            entry['owners'].append(owner)
            entry['surfaces'].append(write['surface'])
            protected.append({'owner': owner, 'surface': write['surface'], 'resource': resource})
    # Host-fixed order by resource type, never alphabetical by pack id; within one
    # type the declared dependency chain decides, so the host instruments the
    # nesting the manifest asked for.
    ordered = sorted(operations, key=lambda row: (_resource_rank(row['surface']), depths.get(row['owner'], 0),
                                                  row['surface'], row['owner']))
    for position, row in enumerate(ordered):
        row['order'] = position
    for entry in resources.values():
        entry['owners'] = sorted(set(entry['owners']))
        entry['surfaces'] = sorted(set(entry['surfaces']))
    raw_nodes = [{'owner': row['id'], 'repository': node['repository'], 'commit': node['commit'],
                  'classes': list(node['classes'])}
                 for row in document['providers'] if row['id'] in document['selected']
                 for node in row['fields'].get('nodes', ())]
    return {'operations': ordered, 'resources': resources,
            'protected': sorted(protected, key=lambda row: (row['surface'], row['owner'])),
            'raw_nodes': sorted(raw_nodes, key=lambda row: (row['repository'], row['commit'], row['classes'])),
            'isolated': sorted(owner for owner in document['selected']
                               if document['footprints'][owner].get('raw_exclusive')),
            'identity': dict(core_function_identity(snapshot))}


def _dependency_depths(document: Mapping[str, Any]) -> dict[str, int]:
    """Longest declared dependency chain per provider: the manifest's own order.

    Only pairs ``dependencies`` already separates reach this; an ordered pair is
    admitted, so the plan must report the order the manifest declared rather than
    falling back to the pack name. A cycle is bounded here instead of followed.
    """
    required = {row['id']: tuple(row['fields'].get('dependencies', ())) for row in document['providers']}
    depths = dict.fromkeys(required, 0)
    for _ in range(len(required)):
        grown = {owner: max((depths[name] + 1 for name in names if name in depths), default=0)
                 for owner, names in required.items()}
        if grown == depths:
            break
        depths = grown
    return depths


def resource_rank(surface: str) -> int:
    """Public name for the host-fixed resource order key."""
    return _resource_rank(surface)


def wrapper_order(claimed: Mapping[str, Sequence[str]]) -> tuple[str, ...]:
    """Host-fixed wrapper order: by resource type first, never by pack id alone.

    Renaming a pack cannot move a wrapper past a pack that owns a different
    resource type, which is what an alphabetical default silently allowed.
    """
    def key(item: tuple[str, Sequence[str]]):
        provider, surfaces = item
        return (min((resource_rank(surface) for surface in surfaces), default=len(RESOURCE_ORDER)), provider)
    return tuple(provider for provider, _ in sorted(claimed.items(), key=key))


def core_function_findings(expected: Mapping[str, Any], observed: Mapping[str, Any]) -> tuple[str, ...]:
    """Boundary backstop over live objects: the host's core functions by identity.

    :func:`verify_core_function_identity` checks the fingerprints admission
    recorded; this compares the functions themselves, so a swap is visible even
    where the host never reported a fingerprint at all.
    """
    findings = [f'core function missing: {name}' for name in expected if name not in observed]
    findings += [f'core function replaced: {name}' for name, function in expected.items()
                 if name in observed and observed[name] is not function]
    findings += [f'unexpected core function: {name}' for name in observed if name not in expected]
    return tuple(sorted(findings))


# --------------------------------------------------------------- observation
# The bans above are declarations. These record what execution actually does, so
# an empty footprint cannot pass by staying quiet. A transient patch is a write
# that is undone before the scope closes: an identity diff is blind to it, the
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
        """Surfaces written without a declaration, plus patches that never ran.

        A declaration reaches an observed write when the two name one resource,
        so a block path covers the same rows as the override slot beside it
        rather than only a byte-identical string.
        """
        declared_surfaces = self._declared if declared is None else tuple(declared)
        findings = [f'undeclared surface: {surface}' for surface in self.observed
                    if not any(_competes(surface, claim) for claim in declared_surfaces)]
        findings.extend(f'patch installed but never ran: {surface}'
                        for surface in sorted(self._installed) if not self._fire[surface])
        return tuple(sorted(findings))


class ExecutionCounters(ProtectedWrites):
    """Every write the admitted plan protects, counted per owner and surface.

    :func:`enforcement_plan` names each protected write with its owner, and the
    host reports each execution back through :meth:`record`. Keying by owner and
    surface keeps two owners' writes on one surface apart, so a write that
    installed and never ran keeps a zero count even when its neighbour fired —
    which is what a per-control receipt has to name.
    """

    def __init__(self, protected: Iterable[tuple[str, str]] = ()):
        pairs = tuple(sorted({(owner, surface) for owner, surface in protected}))
        super().__init__(tuple(sorted({surface for _, surface in pairs})))
        self._protected = pairs
        self._runs = Counter()

    @property
    def installed(self) -> tuple[tuple[str, str], ...]:
        """Every ``(owner, surface)`` write the admitted plan protects."""
        return self._protected

    def record(self, owner: str, surface: str) -> None:
        """Report one execution of ``owner``'s protected write to ``surface``."""
        if (owner, surface) not in self._protected:
            raise ValueError(f'{owner} {surface}: admission did not instrument this surface')
        self._runs[(owner, surface)] += 1

    def report(self) -> dict[str, Any]:
        fired = [{'owner': owner, 'surface': surface, 'count': self._runs[(owner, surface)]}
                 for owner, surface in self._protected if self._runs[(owner, surface)]]
        never_ran = [{'owner': owner, 'surface': surface}
                      for owner, surface in self._protected if not self._runs[(owner, surface)]]
        return {'installed': [{'owner': owner, 'surface': surface} for owner, surface in self._protected],
                'fired': fired, 'never_ran': never_ran,
                'findings': [f"{row['owner']} {row['surface']}: installed but never ran" for row in never_ran]}


def execution_counters(snapshot: ContributionSnapshot) -> ExecutionCounters:
    """Instrument every protected write the admitted document names, by owner."""
    return ExecutionCounters((row['owner'], row['surface'])
                             for row in enforcement_plan(snapshot)['protected'])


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


def observed_write_findings(snapshot: ContributionSnapshot, observed: Iterable[str]) -> tuple[str, ...]:
    """Undeclared writes: the host's observation against the sealed footprint.

    A host that watches execution (``pack_testkit._Observer`` records the real
    surfaces a pack touches, transient writes included) reports them here rather
    than re-deciding what a declaration covers, so the comparison has one home
    and the sealed document, not the manifest's claim, is what it is read from.
    """
    declared = tuple(sorted({write['surface'] for owner in snapshot.document['selected']
                             for write in snapshot.document['footprints'][owner]['writes']}))
    journal = ProtectedWrites(declared)
    for surface in observed:
        journal.record_write(surface, surface)
    return journal.findings()

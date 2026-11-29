"""H3-owned contribution admission. Inputs are explicit host values, never discovery.

This module imports neither Astrid nor provider code. The extension host supplies
metadata and, when present, an already resolved pure admission function.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
from dataclasses import dataclass
from types import MappingProxyType
from pathlib import Path

import jsonschema
from typing import Any, Callable, Mapping, Sequence

API_VERSION = 1
SOCKETS = ('actions', 'conditioning', 'model', 'guider', 'sampler_wrap', 'loop', 'media')
EXCLUSIVE_SOCKETS = ('guider', 'loop')
SURFACE = re.compile(r'^(wrapper:[^/]+/.+|object_patch:.+|patch_replace:.+|weights:.+|denoise_mask_fn|forward_hook:.+)$')
QUALIFIED = re.compile(r'^[a-z][a-z0-9_-]*\.[a-z][a-z0-9_-]*$')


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


def surfaces_overlap(first: str, second: str) -> bool:
    """weights:* is a conservative declaration, not an actual Patcher key."""
    return first == second or (
        first.startswith('weights:') and second.startswith('weights:')
        and (first == 'weights:*' or second == 'weights:*'))


def _local_schema(value: Any, owner: str) -> None:
    """A manifest must never cause admission to retrieve an external schema."""
    if isinstance(value, Mapping):
        if '$ref' in value and (not isinstance(value['$ref'], str) or not value['$ref'].startswith('#')):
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


def assemble_snapshot(
    limits: Mapping[str, Any], providers: Sequence[ProviderContribution] = (), *,
    selected: Sequence[str] = (), used_kinds: Sequence[str] = (),
    job_facts: Mapping[str, Any] | None = None,
    available_requirements: Sequence[str] = (), admitted_actions: Sequence[str] = (),
    requirement_conditions: Sequence[str] = (),
) -> ContributionSnapshot:
    """Admit once before claim; unused providers add no job requirements or cost.

    ``selected`` identifies requested providers, while discovery retains all
    admitted metadata. Requirement conditions are explicit facts from H3's
    existing arrangement analysis, not inferred from a kind's mere presence.
    """
    facts = freeze(job_facts or {})
    steps = facts.get('steps', 1)
    if isinstance(steps, bool) or not isinstance(steps, int) or steps < 1:
        raise ValueError('job.steps must be a positive integer')
    rows = thaw(freeze(limits))
    schema = json.loads((Path(__file__).resolve().parents[1] / 'extensions/points/provider.schema.json').read_text())
    inventory: dict[str, ProviderContribution] = {
        f'h3_av.{kind.lower()}': ProviderContribution(f'h3_av.{kind.lower()}', API_VERSION,
            {'pack': 'h3_av', 'version': '1', 'digest': hashlib.sha256(json.dumps(row, sort_keys=True).encode()).hexdigest()},
            {'sockets': [], 'footprint': row['footprint'], 'capabilities': {kind: row}})
        for kind, row in rows.items()
    }
    kinds: dict[str, str] = {k: f'h3_av.{k.lower()}' for k in rows}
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
            jsonschema.Draft202012Validator.check_schema(thaw(p.fields['parameters_schema']))
        except (jsonschema.ValidationError, jsonschema.SchemaError) as exc:
            raise ValueError(f'{p.id}: invalid H3 contribution: {exc.message}') from None
        _local_schema(p.fields['parameters_schema'], p.id)
        sockets = p.fields.get('sockets', ())
        if len(set(sockets)) != len(sockets) or any(s not in SOCKETS for s in sockets):
            raise ValueError(f'{p.id}: invalid sockets')
        for action in p.fields.get('actions', ()):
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
    writes: dict[str, list[tuple[str, str, str]]] = {}
    sockets_used: dict[str, str] = {}
    requirements: set[str] = set()
    total = [0.0] * steps
    for p in active:
        f = p.fields
        footprint = f.get('footprint')
        if not isinstance(footprint, Mapping):
            raise ValueError(f'{p.id}: footprint required')
        for banned in ('module_patches', 'class_patches', 'outside_scratch', 'http_dependency', 'environment_reads', 'user_folder_reads', 'noise_mask'):
            if footprint.get(banned):
                _refuse(p.id, banned, 'H3 forbids this patch or dependency')
        for dependency in f.get('dependencies', ()):
            if dependency not in requested:
                _refuse(p.id, dependency, 'required contribution is absent')
        for feature in footprint.get('refuses', ()):
            if feature in requested or feature in facts.get('features', ()):
                _refuse(p.id, feature, 'declared footprint refusal')
        for requirement in footprint.get('requirements', ()):
            if requirement not in available_requirements:
                _refuse(p.id, requirement, 'requirement is missing')
            requirements.add(requirement)
        for socket in f.get('sockets', ()):
            if socket in EXCLUSIVE_SOCKETS:
                if socket in sockets_used:
                    _refuse(p.id, sockets_used[socket], f'two {socket} writers in one pass')
                sockets_used[socket] = p.id
        for write in footprint.get('writes', ()):
            surface, mode, scope = write['surface'], write['mode'], write.get('scope', 'global')
            if not SURFACE.fullmatch(surface) or mode not in ('exclusive', 'additive', 'chain', 'single'):
                raise ValueError(f'{p.id}: invalid footprint write {surface}')
            for other_surface, claims in writes.items():
                if not surfaces_overlap(surface, other_surface):
                    continue
                for owner, other_mode, other_scope in claims:
                    if (scope == 'global' or other_scope == 'global' or scope == other_scope) and (mode != other_mode or mode in ('exclusive', 'single')):
                        _refuse(p.id, owner, f'incompatible writes to {surface} and {other_surface}')
            writes.setdefault(surface, []).append((p.id, mode, scope))
        parameters = facts.get('parameters', {}).get(p.id, {})
        try:
            jsonschema.Draft202012Validator(thaw(f.get('parameters_schema', {}))).validate(thaw(parameters))
        except jsonschema.ValidationError as exc:
            _refuse(p.id, 'job parameters', exc.message)
        if f.get('admit') and p.admit is None:
            _refuse(p.id, f['admit'], 'host has not resolved declared admit function')
        if p.admit is not None:
            reason = p.admit(facts)
            if reason is not None:
                _refuse(p.id, 'job', f'admit refused: {reason}')
        cost = _cost(footprint.get('cost', 0), steps, p.id)
        total = [a + b for a, b in zip(total, cost)]
    for kind in sorted(set(used_kinds)):
        row = rows[kind]
        limit = row.get('footprint', {}).get('cost_limit')
        if limit is not None:
            ceiling = _cost(limit, steps, kind)
            if any(a > b for a, b in zip(total, ceiling)):
                _refuse(', '.join(p.id for p in active), kind, 'evaluations per step exceed capability cost limit')
    # Native node rows retain pins and conditions, rather than conflating discovery
    # with requirements of an actual emitted graph.
    nodes = [thaw(node) for p in active for node in p.fields.get('nodes', ())]
    for kind in sorted(set(used_kinds)):
        for requirement in rows[kind].get('node_requirements', ()):
            if requirement.get('when') is None or requirement['when'] in requirement_conditions:
                if requirement not in nodes:
                    nodes.append(requirement)
    document = freeze({'api': API_VERSION, 'capabilities': rows,
        'providers': [{'id': p.id, 'api': p.api, 'provenance': p.provenance, 'fields': p.fields} for p in sorted(inventory.values(), key=lambda p: p.id)],
        'selected': sorted(requested), 'used_kinds': sorted(set(used_kinds)),
        'job_facts': facts, 'requirement_conditions': sorted(set(requirement_conditions)),
        'requirements': sorted(requirements), 'node_requirements': sorted(nodes, key=lambda r: json.dumps(r, sort_keys=True)),
        'model_requirements': [model for p in active for model in p.fields.get('models', ())],
        'cost': total, 'combination_status': 'untested'})
    encoded = json.dumps(thaw(document), sort_keys=True, separators=(',', ':'), allow_nan=False).encode()
    return ContributionSnapshot(document, hashlib.sha256(encoded).hexdigest())

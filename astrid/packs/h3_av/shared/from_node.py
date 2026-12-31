"""Draft an H3 provider manifest from an external ComfyUI node — Plan 151 ``OH3-5``.

Tier 2 brings genuinely new maths: a class from another repository. ``pack
from-node <repo>@<commit> <Class>`` reads the node's **sample ``INPUT_TYPES``**
(the author hands over the declared inputs, so nothing is cloned and no code is
imported) and drafts the three things a manifest needs:

* **pins** — the ``nodes`` row: the repository, the full 40-hex commit and the
  class, exactly the pin the point schema requires;
* **ports** — one ``PORT: WIRE`` per handle the node reads or returns;
* **parameters** — a ``parameters_schema`` for the node's scalar widgets.

The draft declares **no writes**, so admission marks the node raw-exclusive over
the whole model: it may only run alone, as a draft, until a human reads its
footprint. The drafter therefore never invents a write.

**The generic ``draft`` lifecycle is Plan 149 ``MOD-2b``'s, and it is not in
this tree.** Rather than ship a second one, :func:`draft_from_node` produces a
:class:`DraftRecord` — the narrow shape a generic lifecycle consumes — and says
so at the seam: ``status`` is ``'draft'``, ``verified`` is ``False`` and
:meth:`DraftRecord.promote` refuses. When ``MOD-2b`` lands it can adopt
``DraftRecord`` unchanged; nothing here promotes, publishes or persists one.

The wiring tables (which ComfyUI handle belongs to which H3 socket) are read from
the frozen provider point through ``contributions`` — ``SOCKET_OUTPUTS`` and
``COMPILER_PORTS`` — so a handle is never mapped twice. CPU only: the draft is a
pure function over the supplied ``INPUT_TYPES``; nothing is rendered or loaded.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from .conformance import DEFAULT_LIMITS, admit, load_pack
from .contributions import COMPILER_PORTS, SOCKET_OUTPUTS

#: A node source pins one full commit: the point schema requires 40 lowercase hex.
COMMIT = re.compile(r'^[0-9a-f]{40}$')
#: A ComfyUI node class is an ordinary Python class name.
CLASS = re.compile(r'^[A-Za-z_][A-Za-z0-9_]*$')


def _wire_sockets(outputs: Mapping[str, str]) -> dict[str, str]:
    """ComfyUI handle type -> the first H3 socket the point declares it on.

    Two sockets may name one wire — the ``conditioning`` socket and the
    ``conditioning_pair`` reducer both carry ``CONDITIONING`` — and a drafted
    handle is the generic one, so the earliest declaration owns the wire type
    rather than whichever happens to be written last.
    """
    resolved: dict[str, str] = {}
    for socket, wire in outputs.items():
        resolved.setdefault(wire, socket)
    return resolved


#: The wiring table, read from the frozen point rather than re-spelled. The two
#: media handles have their own socket the point names.
WIRE_SOCKETS: dict[str, str] = _wire_sockets(SOCKET_OUTPUTS)
WIRE_SOCKETS.update({'IMAGE': 'media', 'AUDIO': 'media'})

#: ComfyUI widget type -> the JSON Schema type its parameter gets.
SCALAR_TYPES = {'INT': 'integer', 'FLOAT': 'number', 'NUMBER': 'number',
                'STRING': 'string', 'BOOLEAN': 'boolean'}

#: The default a scalar widget gets when the node declares none, so a draft admits
#: on its own; the author replaces it with a real value.
_ZERO = {'integer': 0, 'number': 0.0, 'string': '', 'boolean': False}

#: The compiler ports the point names, so a declared port uses one spelling.
WIRE_TYPES = frozenset(COMPILER_PORTS.values()) | frozenset(WIRE_SOCKETS)


class DraftError(ValueError):
    """A node source or its ``INPUT_TYPES`` cannot be drafted."""


class DraftPromotionError(RuntimeError):
    """Only the generic ``draft`` lifecycle (Plan 149 ``MOD-2b``) may promote a draft."""


@dataclass(frozen=True)
class NodeSpec:
    """``<repo>@<commit>``: where a node comes from, pinned to one commit."""

    repository: str
    commit: str

    def __str__(self) -> str:
        return f'{self.repository}@{self.commit}'


def parse_spec(text: str) -> NodeSpec:
    """``<repo>@<commit>`` with a full 40-hex commit, or a precise refusal."""
    repository, separator, commit = str(text).rpartition('@')
    if not separator or not repository or not commit:
        raise DraftError(f'{text!r}: a node source is <repo>@<commit>; '
                         'give the repository and the commit it was read at')
    if COMMIT.fullmatch(commit) is None:
        raise DraftError(f'{commit!r}: the commit must be the full 40-hex SHA-1 the point pins, '
                         f'not a branch or a short ref; run `git rev-parse HEAD` in {repository!r} '
                         'and pass that')
    return NodeSpec(repository, commit)


def _class_name(text: str) -> str:
    if CLASS.fullmatch(str(text)) is None:
        raise DraftError(f'{text!r}: a node class is a Python class name, e.g. MMH3CarryAttention')
    return str(text)


def _specification(raw: Any) -> tuple[str, dict[str, Any]]:
    """``(type, options)`` from one ComfyUI ``INPUT_TYPES`` value."""
    if isinstance(raw, (list, tuple)):
        first = raw[0] if raw else 'STRING'
        options = raw[1] if len(raw) > 1 and isinstance(raw[1], Mapping) else {}
        if isinstance(first, (list, tuple)):
            return 'STRING', {**options, 'enum': [str(value) for value in first]}
        return str(first), dict(options)
    return str(raw), {}


def _named(input_types: Mapping[str, Any]) -> list[tuple[str, Any]]:
    rows: list[tuple[str, Any]] = []
    for section in ('required', 'optional'):
        block = input_types.get(section) or {}
        if not isinstance(block, Mapping):
            raise DraftError(f'INPUT_TYPES.{section} must be a mapping of input names to types')
        rows.extend(block.items())
    return rows


def _parameter(type_name: str, options: Mapping[str, Any]) -> dict[str, Any]:
    """One property of ``parameters_schema``, with a default so a draft admits alone."""
    schema: dict[str, Any] = {'type': SCALAR_TYPES[type_name]}
    if options.get('enum'):
        schema['enum'] = list(options['enum'])
    if 'default' in options:
        schema['default'] = options['default']
    elif 'enum' in schema:
        schema['default'] = schema['enum'][0]
    else:
        schema['default'] = _ZERO[SCALAR_TYPES[type_name]]
    if 'min' in options:
        schema['minimum'] = options['min']
    if 'max' in options:
        schema['maximum'] = options['max']
    return schema


def _ports_parameters_sockets(input_types: Mapping[str, Any], return_types: Sequence[Any],
                              return_names: Sequence[str]) -> tuple[dict[str, str], dict[str, Any], list[str]]:
    """``(ports, parameters_schema, sockets)`` for one node's sample ``INPUT_TYPES``."""
    ports: dict[str, str] = {}
    properties: dict[str, Any] = {}
    sockets: set[str] = set()
    for name, raw in _named(input_types):
        type_name, options = _specification(raw)
        key = str(name).upper()
        if type_name in WIRE_TYPES:
            ports[key] = type_name
            if type_name in WIRE_SOCKETS:
                sockets.add(WIRE_SOCKETS[type_name])
        elif type_name in SCALAR_TYPES:
            properties[key] = _parameter(type_name, options)
        else:
            raise DraftError(f'{name}: unknown ComfyUI input type {type_name!r}; '
                             'add it to the draft by hand rather than guess a port')
    for index, type_name in enumerate(return_types):
        name = return_names[index] if index < len(return_names) else f'output_{index}'
        ports[str(name).upper()] = str(type_name)
        if str(type_name) in WIRE_SOCKETS:
            sockets.add(WIRE_SOCKETS[str(type_name)])
    parameters_schema: dict[str, Any] = {'type': 'object', 'additionalProperties': False,
                                         'properties': properties}
    return ports, parameters_schema, sorted(sockets)


def _pack_id(repository: str, class_name: str) -> str:
    """A qualified provider id from the repository's last segment and the class."""
    slug = re.sub(r'[^a-z0-9]+', '_', repository.rstrip('/').rsplit('/', 1)[-1].lower()).strip('_')
    snake = re.sub(r'(?<=[a-z0-9])(?=[A-Z])', '_', class_name).lower()
    return f'{slug or "node"}.{re.sub(r"[^a-z0-9]+", "_", snake).strip("_") or "node"}'


@dataclass(frozen=True)
class DraftRecord:
    """One drafted node, labelled ``draft`` until a human reads its footprint.

    The narrow shape Plan 149 ``MOD-2b``'s generic ``draft`` lifecycle is expected
    to consume: the pinned :class:`NodeSpec`, the ``pack_id`` and the full
    ``manifest`` mapping. Nothing here promotes, persists or publishes it.
    """

    spec: NodeSpec
    pack_id: str
    manifest: Mapping[str, Any]
    status: str = 'draft'
    verified: bool = False
    publishable: bool = False

    def snapshot(self, *, limits: Mapping[str, Any] | None = None):
        """Admit the draft on CPU, so the drafter and observer read one snapshot."""
        return admit([load_pack(dict(self.manifest))],
                     limits=limits if limits is not None else DEFAULT_LIMITS)

    def promote(self) -> None:
        """Refuse: only the generic ``draft`` lifecycle (Plan 149 ``MOD-2b``) promotes."""
        raise DraftPromotionError(
            f'{self.pack_id}: a drafted node is never promoted by H3; a clean run proves nothing, '
            'so promotion belongs to the generic draft lifecycle (Plan 149 MOD-2b)')

    def render(self) -> str:
        """A one-screen summary: what was pinned, which ports and how many parameters."""
        fields = self.manifest
        ports = ', '.join(f'{name}={wire}' for name, wire in sorted(fields['ports'].items())) or 'none'
        return (f'drafted {self.pack_id} from {self.spec} ({self.status}, '
                f'ports: {ports}; parameters: {len(fields["parameters_schema"].get("properties", {}))})')


def draft_from_node(spec: str | NodeSpec, class_name: str, input_types: Mapping[str, Any], *,
                    return_types: Sequence[Any] = (), return_names: Sequence[str] = (),
                    pack_id: str | None = None) -> DraftRecord:
    """Draft one manifest from a pinned node's sample ``INPUT_TYPES``.

    The draft declares no write footprint, so admission marks the node raw
    exclusive and it can only run alone. The draft is admitted once here, so a
    malformed source refuses immediately with the contract's own reason instead of
    producing a manifest that will not admit.
    """
    node = spec if isinstance(spec, NodeSpec) else parse_spec(spec)
    cls = _class_name(class_name)
    if not isinstance(input_types, Mapping):
        raise DraftError('INPUT_TYPES must be a mapping of required/optional inputs')
    ports, parameters_schema, sockets = _ports_parameters_sockets(input_types, return_types, return_names)
    identifier = pack_id or _pack_id(node.repository, cls)
    manifest = {
        'id': identifier,
        'sockets': sockets,
        'nodes': [{'repository': node.repository, 'commit': node.commit, 'classes': [cls]}],
        'ports': ports,
        'parameters_schema': parameters_schema,
        'clocks': {},
        'footprint': {'writes': [], 'requirements': [], 'refuses': [], 'cost': 1},
        'dependencies': [],
        'capabilities': {},
        'actions': [],
        'intent': {'line': f'Bring {cls} from {node.repository} as a draft.',
                   'choose_when': 'This node is the only writer in the pass.',
                   'gives_up': 'Makes no quality claim; runs alone until its footprint is reviewed.'},
        'templates': [f'{identifier}-example'],
        'skill_section': 'docs/tier1.md',
    }
    record = DraftRecord(node, identifier, manifest)
    record.snapshot()  # admit once: a malformed draft refuses here, not at run time
    return record


def load_input_types(path: str) -> tuple[Mapping[str, Any], tuple[Any, ...], tuple[str, ...]]:
    """Read a node's sample ``INPUT_TYPES`` and ``RETURN_TYPES`` from one JSON file.

    The file is either a bare ``INPUT_TYPES`` mapping or ``{"input_types": …,
    "return_types": …, "return_names": …}``. It carries the declarations only, so
    ``pack from-node`` never clones the repository or imports the node.
    """
    import json
    from pathlib import Path

    raw = json.loads(Path(path).read_text(encoding='utf-8'))
    if not isinstance(raw, Mapping):
        raise DraftError(f'{path}: expected a JSON object')
    if 'input_types' in raw:
        return (raw['input_types'], tuple(raw.get('return_types', ())),
                tuple(raw.get('return_names', ())))
    return raw, tuple(raw.get('return_types', ())), tuple(raw.get('return_names', ()))


__all__ = ['CLASS', 'COMMIT', 'DraftError', 'DraftPromotionError', 'DraftRecord', 'NodeSpec',
           'SCALAR_TYPES', 'WIRE_SOCKETS', 'WIRE_TYPES', 'draft_from_node', 'load_input_types',
           'parse_spec']

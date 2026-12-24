"""Host-neutral reference contract: sources, lowerings, occurrences and holds.

Plan 151 ``OH3-2`` — *Flexible handles, ``clip`` socket and the reference
occurrence registry*. Evidence class: **before the wire freeze** (disposable CPU
contract fixtures, no installed primitives). This module imports neither Astrid
nor provider code: it is the pure contract the fixtures import, so the fixtures
prove the contract rather than a test-local copy of it.

Four things live here, and nothing else:

* **Source admission.** A host handle is admitted when it is valid *at the stage
  it is read*. ``CLIP``, ``VAE`` and ``VIDEO`` are **read-only** sources: a
  lowering may read them and may never write them, because a reference observes
  a handle and never produces one.
* **Lowering slots, all-or-nothing.** A lowering declares its output slots up
  front and returns exactly those: a missing slot refuses the whole lowering and
  an undeclared slot is refused as an arbitrary latent output. An asset may be
  bound to **any** lowering kind, not only ``model``.
* **The occurrence registry with typed projections.** Identity and
  representation are separate. One occurrence has one stable identity, owned by
  the pack that declares it, and projects into the tokenizer, conditioning,
  packed layout and host continuation; each projection declares its coordinate
  system, placement, ordering, token cost and collision domain. Timed edits run
  **before encode**, the layout is packed
  **once and frozen**, and nothing rebuilds it later. Equal timestamps in
  unrelated collision domains are never collapsed, and duplicate declarations are
  retained as takes rather than silently truncated.
* **The ``hold`` rule.** A ``mask_claim`` holds a region
  (``{domain: video, hold: $region}``). Claims combine with an elementwise
  ``min``, so a hard zero stays zero and no pack can un-hold another's region;
  video and audio are held separately.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Iterable, Mapping, Sequence

API_VERSION = 1

# The host pipeline, in order. A reference is collected, its timed edits run
# before encode, its layout is packed once, and the sample stage only reads the
# frozen layout.
STAGES = ('collect', 'encode', 'pack', 'sample')

# Host handle kinds. The last three are the **read-only** sources this card adds:
# a reference reads a clip/vae/video handle; no lowerer writes one.
HANDLE_KINDS = ('model', 'video', 'image', 'audio', 'conditioning', 'clip', 'vae')
READ_ONLY_SOURCES = ('clip', 'vae', 'video')

# The stage at which a handle becomes valid. A handle read earlier than this is
# refused, naming the handle and the stage.
SOURCE_AVAILABILITY = {
    'model': 'collect',
    'video': 'collect',
    'image': 'collect',
    'audio': 'collect',
    'vae': 'collect',
    'clip': 'encode',
    'conditioning': 'encode',
}

# A lowering may carry any of these kinds, and an asset binds to a lowering of
# any of them: this is the one admission rule for a lowering's asset and its
# slots, frozen by ``RS1.9``. The wire format's ``model``-only asset rule was
# deleted rather than kept beside it, so a reference is bound where it is
# consumed rather than where it is loaded.
LOWERING_KINDS = ('model', 'conditioning', 'reference', 'clip', 'vae', 'video')

# The four mechanisms one occurrence projects into, in the host-fixed order the
# plan fixes: tokenizer edits run before encode, the layout packs next, and host
# continuation is read last.
MECHANISMS = ('tokenizer', 'conditioning', 'packed_layout', 'host_continuation')
MECHANISM_ORDER = MECHANISMS

# One canonical coordinate system per mechanism. A projection must declare the
# one its mechanism uses, so "declared" is checked rather than assumed.
COORDINATE_SYSTEMS = {
    'tokenizer': 'clip_time',
    'conditioning': 'latent_index',
    'packed_layout': 'token_index',
    'host_continuation': 'frame',
}

# Collision domains. Two occurrences in unrelated domains never collapse, even
# when their timestamps are equal.
DOMAINS = ('video', 'audio', 'text')

# Only video and audio carry holds, and they are held separately.
HOLD_DOMAINS = ('video', 'audio')

_NAME = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]*$')


class ReferenceContractError(ValueError):
    """A reference declaration cannot be admitted."""


def _refuse(subject: str, detail: str, remedy: str) -> None:
    raise ReferenceContractError(f'{subject}: {detail}; {remedy}')


def _stage_rank(stage: str) -> int:
    if stage not in STAGES:
        _refuse('stage', f'unknown stage {stage!r}', f'use one of {STAGES}')
    return STAGES.index(stage)


def _name(value: Any, what: str) -> str:
    if not isinstance(value, str) or not _NAME.match(value):
        _refuse(what, f'{value!r} is not a name', 'use letters, digits, dot, dash or underscore')
    return value

def _text(value: Any, what: str) -> str:
    if not isinstance(value, str) or not value:
        _refuse(what, f'{value!r} is not a name', 'declare a non-empty name')
    return value


def _finite(value: Any, what: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        _refuse(what, f'{value!r} is not a number', 'declare a finite float')
    if not math.isfinite(value):
        _refuse(what, f'{value!r} is not finite', 'declare a finite float')
    return float(value)


# --- Sources -----------------------------------------------------------------

def admit_source(kind: str, stage: str) -> str:
    """Admit a host handle valid *at that stage*, or refuse it by name.

    Read-only sources (``clip``, ``vae``, ``video``) are admitted exactly like
    any other handle here; "read-only" constrains what a lowering may *write*,
    not what it may read.
    """
    if kind not in SOURCE_AVAILABILITY:
        _refuse('source', f'unknown handle kind {kind!r}', f'use one of {HANDLE_KINDS}')
    available = SOURCE_AVAILABILITY[kind]
    if _stage_rank(stage) < _stage_rank(available):
        _refuse('source', f'{kind!r} is not valid at stage {stage!r}',
                f'read it at stage {available!r} or later')
    return kind


# --- Lowering slots, all-or-nothing ------------------------------------------

@dataclass(frozen=True)
class Lowering:
    """A declared lowering: what it reads, what assets it binds, what it returns.

    ``slots`` are the declared outputs. They are returned in declaration order,
    all-or-nothing; nothing else may come back.
    """

    id: str
    kind: str
    reads: tuple[str, ...] = ()
    assets: tuple[str, ...] = ()
    slots: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, 'reads', tuple(self.reads))
        object.__setattr__(self, 'assets', tuple(self.assets))
        object.__setattr__(self, 'slots', tuple(self.slots))


@dataclass(frozen=True)
class Admission:
    """The admitted shape of a lowering: its declared slots, in order."""

    id: str
    kind: str
    reads: tuple[str, ...]
    reads_at: str
    assets: tuple[str, ...]
    slots: tuple[str, ...]


def admit_lowering(lowering: Lowering, stage: str) -> Admission:
    """Admit a lowering at *stage*, returning its declared slots.

    An asset may be bound to a lowering of **any** kind — the ``model``-only
    restriction is not part of this contract — while every handle it reads must
    be valid at *stage*. A read-only source may never appear among the declared
    slots.
    """
    _name(lowering.id, 'lowering')
    if lowering.kind not in LOWERING_KINDS:
        _refuse(lowering.id, f'unknown lowering kind {lowering.kind!r}',
                f'use one of {LOWERING_KINDS}')
    for slot in lowering.slots:
        _name(slot, f'{lowering.id} slot')
        if slot in READ_ONLY_SOURCES:
            _refuse(lowering.id, f'read-only source {slot!r} is declared as an output',
                    'a read-only source may be read, never written')
    if not lowering.slots:
        _refuse(lowering.id, 'declares no output slot', 'declare at least one slot')
    if len(set(lowering.slots)) != len(lowering.slots):
        _refuse(lowering.id, 'declares a slot twice', 'name each declared slot once')
    for asset in lowering.assets:
        _name(asset, f'{lowering.id} asset')
    for handle in lowering.reads:
        admit_source(handle, stage)
    return Admission(lowering.id, lowering.kind, tuple(lowering.reads), stage,
                     tuple(lowering.assets), tuple(lowering.slots))


def lower(lowering: Lowering, produced: Mapping[str, Any], stage: str) -> Mapping[str, Any]:
    """Return **exactly** the declared slots, all-or-nothing.

    A declared slot the lowering did not produce refuses the whole lowering; a
    produced value that was not declared is refused as an arbitrary latent
    output. There is no partial result and no silent drop.
    """
    admitted = admit_lowering(lowering, stage)
    missing = [slot for slot in admitted.slots if slot not in produced]
    if missing:
        _refuse(admitted.id, f'declared slot(s) {missing} were not produced',
                'produce every declared slot or refuse the lowering')
    extra = [key for key in produced if key not in admitted.slots]
    if extra:
        _refuse(admitted.id, f'undeclared output(s) {sorted(extra)} were produced',
                'declare every output slot; undeclared latent outputs are refused')
    return MappingProxyType({slot: produced[slot] for slot in admitted.slots})


# --- Occurrence registry and typed projections -------------------------------

@dataclass(frozen=True)
class Projection:
    """One typed projection of an occurrence into one host mechanism.

    Everything the host needs to place the projection is declared, never
    inferred: the coordinate system it speaks, where it is placed, its
    deterministic ordering, the tokens it costs and the domain it collides in.
    """

    mechanism: str
    placement: str
    order: int
    token_cost: int
    collision_domain: str
    coordinate_system: str | None = None

    def __post_init__(self) -> None:
        if self.mechanism not in MECHANISMS:
            _refuse('projection', f'unknown mechanism {self.mechanism!r}',
                    f'use one of {MECHANISMS}')
        canonical = COORDINATE_SYSTEMS[self.mechanism]
        if self.coordinate_system is None:
            object.__setattr__(self, 'coordinate_system', canonical)
        elif self.coordinate_system != canonical:
            _refuse(f'{self.mechanism} projection',
                    f'declares coordinate system {self.coordinate_system!r}',
                    f'declare the {canonical!r} coordinate system this mechanism speaks')
        if self.collision_domain not in DOMAINS:
            _refuse('projection', f'unknown collision domain {self.collision_domain!r}',
                    f'use one of {DOMAINS}')
        if isinstance(self.order, bool) or not isinstance(self.order, int) or self.order < 0:
            _refuse('projection', f'order {self.order!r} is not a non-negative integer',
                    'declare a deterministic integer order')
        if isinstance(self.token_cost, bool) or not isinstance(self.token_cost, int) \
                or self.token_cost < 0:
            _refuse('projection', f'token cost {self.token_cost!r} is not a non-negative integer',
                    'declare the tokens this projection costs')
        _text(self.placement, 'projection placement')


@dataclass(frozen=True)
class ReferenceOccurrence:
    """One declared reference occurrence: its declaring pack, asset, label and projections.

    The occurrence label is the author's name for *this* use of the asset, so the
    same asset declared under two labels is two identities and never one. The
    name is the declaring pack's own: two packs using the same asset and label
    are two identities as well.
    """

    pack: str
    asset: str
    occurrence: str
    source: str
    projections: tuple[Projection, ...]
    at_seconds: float | None = None

    def __post_init__(self) -> None:
        _name(self.pack, 'occurrence pack')
        _name(self.asset, 'occurrence asset')
        _name(self.occurrence, 'occurrence label')
        object.__setattr__(self, 'projections', tuple(self.projections))
        if self.at_seconds is not None:
            object.__setattr__(self, 'at_seconds', _finite(self.at_seconds, 'occurrence time'))


@dataclass(frozen=True)
class Take:
    """One retained declaration of an occurrence. A retry appends a take."""

    occurrence_id: str
    ordinal: int
    occurrence: ReferenceOccurrence


@dataclass(frozen=True)
class PlacedProjection:
    """A projection resolved against its owning occurrence identity."""

    occurrence_id: str
    mechanism: str
    coordinate_system: str
    placement: str
    order: int
    token_cost: int
    collision_domain: str
    at_seconds: float | None


@dataclass(frozen=True)
class MaskClaim:
    """``{domain: video, hold: $region}`` — a per-tick hold over one domain.

    A hold of ``1.0`` leaves a tick untouched and ``0.0`` holds it hard. Claims
    combine with an elementwise ``min``, so a claim can only ever restrict.
    """

    domain: str
    hold: tuple[float, ...]

    def __post_init__(self) -> None:
        if self.domain not in HOLD_DOMAINS:
            _refuse('mask_claim', f'unknown hold domain {self.domain!r}',
                    f'hold one of {HOLD_DOMAINS}')
        object.__setattr__(self, 'hold', tuple(_bounded(value, f'{self.domain} hold')
                                              for value in self.hold))
        if not self.hold:
            _refuse('mask_claim', 'holds no ticks',
                    'declare at least one tick; a claim that covers nothing is not a claim')


def _bounded(value: Any, what: str) -> float:
    number = _finite(value, what)
    if not 0.0 <= number <= 1.0:
        _refuse('mask_claim', f'{what} {number!r} is outside [0, 1]',
                'declare a hold in [0, 1]; 1 leaves a tick untouched and 0 holds it hard')
    return number


def region(domain: str, length: int, spans: Iterable[tuple[int, int, float]] = ()) -> MaskClaim:
    """Build the dense ``$region`` for a domain: 1.0 everywhere, ``spans`` set.

    Each span is a half-open ``(start, stop, value)`` tick range, so an author
    declares the region they mean and the host gets the per-tick hold the ``min``
    combines.
    """
    if domain not in HOLD_DOMAINS:
        _refuse('mask_claim', f'unknown hold domain {domain!r}', f'hold one of {HOLD_DOMAINS}')
    if isinstance(length, bool) or not isinstance(length, int) or length < 1:
        _refuse('mask_claim', f'length {length!r} is not a positive integer',
                'declare the sampler tick count this hold covers')
    hold = [1.0] * length
    for start, stop, value in spans:
        if not (0 <= start < stop <= length):
            _refuse('mask_claim', f'span ({start}, {stop}) is outside 0..{length}',
                    'keep every span inside the covered ticks')
        for tick in range(start, stop):
            hold[tick] = value
    return MaskClaim(domain, tuple(hold))


def combine_holds(claims: Sequence[MaskClaim], length: int) -> Mapping[str, tuple[float, ...]]:
    """Combine claims by **elementwise ``min``**, per domain.

    A hard zero stays zero, a partly covered tick rounds toward protection and no
    claim can raise another's hold, because ``min`` can only lower. Video and
    audio are combined separately: a video claim never touches an audio region.
    """
    if isinstance(length, bool) or not isinstance(length, int) or length < 1:
        _refuse('mask_claim', f'length {length!r} is not a positive integer',
                'declare the sampler tick count the holds cover')
    combined: dict[str, list[float]] = {domain: [1.0] * length for domain in HOLD_DOMAINS}
    for claim in claims:
        if len(claim.hold) != length:
            _refuse(f'{claim.domain} hold', f'covers {len(claim.hold)} ticks, not {length}',
                    'hold exactly the sampler tick count, one value per tick')
        for tick, value in enumerate(claim.hold):
            combined[claim.domain][tick] = min(combined[claim.domain][tick], value)
    return MappingProxyType({domain: tuple(values) for domain, values in combined.items()})


@dataclass(frozen=True)
class PackedLayout:
    """The layout, packed once. Nothing rebuilds it after this."""

    references: tuple[PlacedProjection, ...]
    cost: Mapping[str, int]
    packed_tokens: int
    holds: Mapping[str, tuple[float, ...]]
    digest: str


class ReferenceOccurrenceRegistry:
    """The occurrence registry: identity, typed projections and holds.

    Identity and representation are separate. An occurrence's identity is derived
    from its declaring pack, its asset and its occurrence label and nothing else
    — never from its position — so it survives declaration reorder, removal and
    retry. Each projection carries its own representation. The layout is packed
    once and frozen; a declaration after that is refused rather than silently
    rebuilt.
    """

    def __init__(self, *, stage: str = 'pack', hold_ticks: int | None = None) -> None:
        _stage_rank(stage)
        self._stage = stage
        self._hold_ticks = hold_ticks
        self._takes: dict[str, list[Take]] = {}
        self._order: list[str] = []
        self._claims: list[MaskClaim] = []
        self._packed: PackedLayout | None = None

    # -- identity --

    @staticmethod
    def identity(pack: str, asset: str, occurrence: str) -> str:
        """The stable occurrence id: pack, asset and occurrence label, never an index."""
        _name(pack, 'occurrence pack')
        _name(asset, 'occurrence asset')
        _name(occurrence, 'occurrence label')
        return f'{pack}/{asset}~{occurrence}'

    @property
    def stage(self) -> str:
        return self._stage

    def _frozen(self) -> None:
        if self._packed is not None:
            _refuse('registry', 'the layout is packed and frozen',
                    'declare before packing; nothing rebuilds the layout later')

    def declare(self, occurrence: ReferenceOccurrence) -> str:
        """Declare an occurrence and return its stable identity.

        The same pack declaring the same asset and label again is a **retry**: the
        identity is unchanged and the prior take is retained rather than
        truncated. Another pack's declaration is a separate identity.
        """
        self._frozen()
        admit_source(occurrence.source, self._stage)
        identity = self.identity(occurrence.pack, occurrence.asset, occurrence.occurrence)
        takes = self._takes.setdefault(identity, [])
        takes.append(Take(identity, len(takes) + 1, occurrence))
        if identity not in self._order:
            self._order.append(identity)
        return identity

    def remove(self, occurrence_id: str) -> None:
        """Remove an occurrence. Its takes are retained and other identities are untouched."""
        self._frozen()
        if occurrence_id not in self._takes:
            _refuse('registry', f'{occurrence_id!r} is not declared',
                    'remove an occurrence that was declared')
        self._order.remove(occurrence_id)

    def identities(self) -> tuple[str, ...]:
        """The active identities, in declaration order."""
        return tuple(self._order)

    def takes(self, occurrence_id: str) -> tuple[Take, ...]:
        """Every retained take for an identity, removal included."""
        if occurrence_id not in self._takes:
            _refuse('registry', f'{occurrence_id!r} has no takes',
                    'ask for an identity this registry declared')
        return tuple(self._takes[occurrence_id])

    def history(self) -> tuple[Take, ...]:
        """Every take ever declared, in order: nothing is silently truncated."""
        return tuple(take for identity in self._takes for take in self._takes[identity])

    # -- typed projections --

    def projections(self, mechanism: str | None = None) -> tuple[PlacedProjection, ...]:
        """Resolve each active occurrence's projections in host-fixed order.

        The order is by mechanism, then the projection's declared order, then the
        identity — never by declaration order, so reordering declarations cannot
        change the result.
        """
        if mechanism is not None and mechanism not in MECHANISMS:
            _refuse('projection', f'unknown mechanism {mechanism!r}', f'use one of {MECHANISMS}')
        placed: list[PlacedProjection] = []
        for identity in self._order:
            occurrence = self._takes[identity][-1].occurrence
            for projection in occurrence.projections:
                placed.append(PlacedProjection(
                    identity, projection.mechanism, projection.coordinate_system or '',
                    projection.placement, projection.order, projection.token_cost,
                    projection.collision_domain, occurrence.at_seconds))
        placed.sort(key=lambda row: (MECHANISM_ORDER.index(row.mechanism), row.order,
                                     row.collision_domain, row.occurrence_id, row.placement))
        if mechanism is not None:
            return tuple(row for row in placed if row.mechanism == mechanism)
        return tuple(placed)

    def groups(self) -> tuple[tuple[str, float | None, tuple[str, ...]], ...]:
        """Temporal groups of **active** identities, keyed by domain and time.

        The collision domain is part of the key, so two references at the same
        timestamp in unrelated domains are two groups, never one.
        """
        buckets: dict[tuple[str, float | None], list[str]] = {}
        for row in self.projections():
            key = (row.collision_domain, row.at_seconds)
            bucket = buckets.setdefault(key, [])
            if row.occurrence_id not in bucket:
                bucket.append(row.occurrence_id)
        return tuple((domain, at, tuple(buckets[(domain, at)]))
                     for domain, at in sorted(buckets, key=lambda key: (key[0], key[1] is None,
                                                                        key[1] or 0.0)))

    # -- holds --

    def claim(self, mask_claim: MaskClaim) -> None:
        """Add a mask claim. Claims accumulate; they never replace one another."""
        self._frozen()
        self._claims.append(mask_claim)

    def holds(self, length: int | None = None) -> Mapping[str, tuple[float, ...]]:
        """The combined holds, elementwise ``min`` per domain."""
        ticks = length if length is not None else self._hold_ticks
        if ticks is None:
            ticks = max((len(claim.hold) for claim in self._claims), default=1)
        return combine_holds(self._claims, ticks)

    # -- pack once and freeze --

    def pack(self) -> PackedLayout:
        """Pack the layout once and freeze it for the rest of the pass.

        Packing is idempotent: the frozen layout is returned unchanged, because
        nothing rebuilds it later.
        """
        if self._packed is not None:
            return self._packed
        references = self.projections()
        cost: dict[str, int] = {mechanism: 0 for mechanism in MECHANISMS}
        for row in references:
            cost[row.mechanism] += row.token_cost
        ticks = self._hold_ticks
        if ticks is None:
            ticks = max((len(claim.hold) for claim in self._claims), default=1)
        holds = combine_holds(self._claims, ticks)
        payload = {
            'references': [[row.occurrence_id, row.mechanism, row.coordinate_system, row.placement,
                            row.order, row.token_cost, row.collision_domain, row.at_seconds]
                           for row in references],
            'cost': cost,
            'holds': {domain: list(values) for domain, values in holds.items()},
        }
        digest = hashlib.sha256(json.dumps(payload, sort_keys=True,
                                           separators=(',', ':')).encode()).hexdigest()
        layout = PackedLayout(references, MappingProxyType(cost), sum(cost.values()),
                              MappingProxyType(holds), digest)
        self._packed = layout
        return layout

    @property
    def packed(self) -> bool:
        return self._packed is not None


__all__ = [
    'API_VERSION',
    'COORDINATE_SYSTEMS',
    'DOMAINS',
    'HANDLE_KINDS',
    'HOLD_DOMAINS',
    'LOWERING_KINDS',
    'MECHANISMS',
    'MECHANISM_ORDER',
    'READ_ONLY_SOURCES',
    'SOURCE_AVAILABILITY',
    'STAGES',
    'Admission',
    'Lowering',
    'MaskClaim',
    'PackedLayout',
    'PlacedProjection',
    'Projection',
    'ReferenceContractError',
    'ReferenceOccurrence',
    'ReferenceOccurrenceRegistry',
    'Take',
    'admit_lowering',
    'admit_source',
    'combine_holds',
    'lower',
    'region',
]

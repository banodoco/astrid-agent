"""The host attention broker and its refusal gate — Plan 151 ``OH3-3``, CPU half.

Admission decides *whether* two declarations may coexist
(``astrid/core/pack/provider_admission.py``); this module is the execution half
of the same rule. It resolves the packed-layout selectors of the admitted
writes, composes them on the one canonical ``attention`` resource in the
host-fixed order, and refuses exactly what admission refuses — a second
``share`` on intersecting softmax rows — before a single row is loaded.

The order lives here, once:

    resolve packed-layout selectors -> apply the hard exclusions on top of the
    existing mask -> sum the pulls -> apply the one share -> normalize once

Two verbs on one resource, mirroring ``provider_admission.ATTENTION_MODES``: a
``pull`` adds to its rows' logits and may be stacked; a ``share`` moves mass, so
at most one share owns a row. A hard zero stays zero — neither verb can
resurrect a row the mask or the exclusions already hold down.

Nothing here names a curve (the pack owns the curve that supplies a gain) and
nothing here derives a ceiling from the sequence (the pack owns that reading
too). A ceiling arrives as a constructor parameter, so the finally agreed
numbers drop in with no rework: :class:`AttentionGuard`.

The one ``share`` redistribution is computed by a kernel the capability matrix
carries (:data:`KERNELS`): ``dense-bias`` is the materialised ``[B,H,Q,K]`` path
kept exactly as it was, and ``fused-span-mass`` computes the same row from the
resolved spans without ever building that bias. The frozen ``inputs.md`` D5
budget refuses a dense bias at :data:`D5_DENSE_TOKEN_CEILING` tokens and above,
and refuses any kernel declaring a peak VRAM delta or a step-time overhead past
its own ceiling — before the sampling step, never absorbed.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Callable, Iterable, Mapping, NoReturn, Sequence

from .engine_facts import admission
from .errors import PreparationError
from .request import H3RequestError

#: The one ``attention`` resource and the two verbs the canonical vocabulary does not
#: have, read from the single admission authority the host handed over.
ATTENTION, ATTENTION_MODES = admission().ATTENTION, admission().ATTENTION_MODES


__all__ = [
    'ALL_ROWS',
    'AttentionGuard',
    'AttentionPlan',
    'AttentionRefusal',
    'AttentionTerm',
    'D5_DENSE_TOKEN_CEILING',
    'D5_PEAK_VRAM_DELTA_BYTES',
    'D5_STEP_TIME_OVERHEAD',
    'DENSE_KERNEL',
    'FUSED_KERNEL',
    'KERNELS',
    'KernelEntry',
    'KernelSpec',
    'PackedLayout',
    'REMEDY',
    'admit_kernel',
    'compose',
    'plan_attention',
    'redistribute',
    'resolve',
    'sample_under_guard',
    'select_kernel',
]

#: The contract's own closing clause, verbatim from the admission module's
#: ``_refuse`` and from ``conformance.CONTRACT_REMEDY``: one refusal, one
#: remedy, whichever side of the load raised it. The broker's tests pin the
#: spellings together, so the clause cannot drift apart here.
REMEDY = 'remove one contribution or change the request.'

#: The selector that reaches every row of a packed layout.
ALL_ROWS = '*'

#: A packed-layout selector: a block name, one row, explicit rows, or every row.
Selector = str | int | Sequence[int]


def _refuse(subject: str, detail: str) -> NoReturn:
    """Refuse one declared control by name, with the contract's one remedy."""
    raise PreparationError(f'{subject}: {detail}; {REMEDY}')


def _refuse_pair(first: str, second: str, reason: str) -> NoReturn:
    """Refuse two controls in the ``<writer> and <writer>: <reason>`` spelling.

    That is the spelling the conformance runner reads back, so a refusal raised
    here is explained by the same :func:`conformance.remedy_for` table that
    explains admission's.
    """
    raise PreparationError(f'{first} and {second}: {reason}; {REMEDY}')


def _mib(value: int) -> str:
    """Bytes as the host states a peak: whole mebibytes where the value is one."""
    mebibytes = value / (1 << 20)
    return f'{mebibytes:.0f}' if mebibytes == int(mebibytes) else f'{mebibytes:.1f}'


def _rows(length: int, keys: Iterable[int], what: str) -> tuple[int, ...]:
    """``keys`` as row indices of a ``length``-row layout, refused row by row."""
    values = tuple(keys)
    for key in values:
        if isinstance(key, bool) or not isinstance(key, int) or not 0 <= key < length:
            raise PreparationError(f'{what}: {key!r} is not a row of a {length}-row layout')
    return values


def _numbers(length: int, values: Sequence[float], what: str) -> tuple[float, ...]:
    """``values`` as one finite number per layout row, refused when the count is wrong."""
    numbers = tuple(values)
    if len(numbers) != length:
        raise PreparationError(f'{what}: covers {len(numbers)} rows, not the layout\u2019s {length}')
    for value in numbers:
        if isinstance(value, bool) or not isinstance(value, (int, float)) or math.isnan(value):
            raise PreparationError(f'{what}: {value!r} is not a number')
    return tuple(float(value) for value in numbers)


def _mask(length: int, values: Sequence[float]) -> tuple[float, ...]:
    """An additive mask, refused unless every row is held down or left alone.

    ``0`` leaves a row alone and ``-inf`` holds it hard, so a mask can only ever
    lower a row and a hard zero stays zero.
    """
    numbers = _numbers(length, values, 'mask')
    for value in numbers:
        if value != 0.0 and value != -math.inf:
            raise PreparationError(f'mask: {value!r} is not 0 or -inf; a mask can only hold a row down')
    return numbers


@dataclass(frozen=True)
class PackedLayout:
    """The softmax rows a packed sequence exposes, named the way a write names them.

    ``rows`` is the sequence length; ``blocks`` maps a block name — the spelling
    a declaration already uses, such as ``'double_block/3'`` — to the row
    indices it occupies. The layout is packed once and frozen: a selector
    resolves against it before anything is loaded, and nothing rebuilds it.
    """

    rows: int
    blocks: Mapping[str, Sequence[int]] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if isinstance(self.rows, bool) or not isinstance(self.rows, int) or self.rows < 1:
            raise PreparationError(f'packed layout: {self.rows!r} is not a positive row count')
        blocks: dict[str, tuple[int, ...]] = {}
        for name, keys in self.blocks.items():
            if not isinstance(name, str) or not name:
                raise PreparationError('packed layout: every block needs a name')
            blocks[name] = _rows(self.rows, keys, f'packed layout block {name!r}')
        object.__setattr__(self, 'blocks', MappingProxyType(blocks))


def resolve(layout: PackedLayout, selector: Selector) -> frozenset[int]:
    """The rows one declared selector reaches, resolved against the packed layout."""
    if selector == ALL_ROWS:
        return frozenset(range(layout.rows))
    if isinstance(selector, str):
        if selector not in layout.blocks:
            raise PreparationError(f'{selector}: no such block in the packed layout')
        return frozenset(layout.blocks[selector])
    if isinstance(selector, bool) or not isinstance(selector, (int, Sequence)):
        raise PreparationError(f'{selector!r}: not a packed-layout selector')
    keys = (selector,) if isinstance(selector, int) else tuple(selector)
    return frozenset(_rows(layout.rows, keys, f'{selector!r}'))


@dataclass(frozen=True)
class AttentionTerm:
    """One declared write on the canonical ``attention`` resource.

    ``control`` is the contribution that declares it. ``mode`` is one of
    ``provider_admission.ATTENTION_MODES``: a ``pull`` adds ``amount`` to its
    rows' logits and may be stacked; a ``share`` scales the mass of its rows by
    ``amount`` and moves the remainder off them, so at most one share owns a
    row. Two shares whose rows intersect are two competing redistributions of
    one mass and are refused; declaring both under one ``joint`` id at one
    ``amount`` says they are one redistribution, which is admitted.

    A control that needs disjoint groups to retain different fractions of
    their original mass may explicitly mark every share ``partitioned=True``.
    The freed mass goes only to unheld rows. Other controls can still add
    pulls, but no other share may compete for this redistribution.

    A control whose gains may include a full-strength ``1`` beside fractional
    ones may instead mark every share ``weighted_partition=True``: the same
    single redistribution, but each reduction is held against one baseline and
    the residual is split between the remaining recipients by their weighted
    baseline — the allocation a standalone ``merge_weights`` computes. One term
    carries one opt-in, never both.
    """

    control: str
    mode: str
    rows: Selector
    amount: float = 0.0
    joint: str | None = None
    # Opt in to a single redistribution over one control's disjoint groups.
    # Independent controls keep their existing host-ordered composition.
    partitioned: bool = field(default=False, kw_only=True)

    # Opt in to the owner's *weighted* partition: one redistribution over one
    # control's disjoint groups where a full-strength gain may stand beside
    # fractional ones; each reduction is held against one baseline and the
    # residual is split between the remaining recipients by their weighted baseline.
    weighted_partition: bool = field(default=False, kw_only=True)

    def __post_init__(self) -> None:
        if not isinstance(self.control, str) or not self.control:
            raise PreparationError('an attention term needs the control that declares it')
        if isinstance(self.amount, bool) or not isinstance(self.amount, (int, float)) \
                or not math.isfinite(self.amount):
            _refuse(self.control, f'amount {self.amount!r} is not a finite number')
        object.__setattr__(self, 'amount', float(self.amount))
        if type(self.partitioned) is not bool or self.partitioned and (
                self.mode != 'share' or self.joint is not None or not 0 <= self.amount < 1):
            _refuse(self.control, 'a partition requires disjoint shares with gains in [0, 1)')
        if type(self.weighted_partition) is not bool or self.weighted_partition and (
                self.partitioned or self.mode != 'share' or self.joint is not None or self.amount < 0):
            _refuse(self.control,
                    'a weighted partition requires disjoint shares with non-negative gains')


@dataclass(frozen=True)
class ResolvedTerm:
    """One admitted write with its selector already resolved to rows."""

    control: str
    mode: str
    rows: frozenset[int]
    amount: float
    joint: str | None = None


@dataclass(frozen=True)
class AttentionPlan:
    """The admitted writes, every selector resolved before anything is loaded.

    ``pulls`` may be stacked and ``shares`` is one redistribution per set of
    rows: a jointly declared group becomes one, and the group order is the
    host's — by rows, never by pack id or declaration order — so a rename or a
    reorder cannot move the compiled result. ``partitioned`` says one control
    owns that redistribution under the single-owner opt-in; ``weighted_partition``
    says the same redistribution admits a full-strength gain, held against the one
    baseline and split into its residual recipients by their weighted baseline.
    """

    pulls: tuple[tuple[frozenset[int], float], ...]
    shares: tuple[tuple[frozenset[int], float], ...]
    partitioned: bool = False
    weighted_partition: bool = False


def _one_redistribution_per_row(shares: Sequence[ResolvedTerm]) -> tuple[tuple[frozenset[int], float], ...]:
    """One redistribution per set of rows, in the host's own order."""
    groups: dict[str, tuple[frozenset[int], float]] = {}
    standalone: list[tuple[frozenset[int], float]] = []
    for term in shares:
        if term.joint is None:
            standalone.append((term.rows, term.amount))
            continue
        rows, amount = groups.get(term.joint, (frozenset(), term.amount))
        groups[term.joint] = (rows | term.rows, amount)
    return tuple(sorted(standalone + list(groups.values()),
                        key=lambda row: tuple(sorted(row[0]))))


def plan_attention(layout: PackedLayout, terms: Sequence[AttentionTerm]) -> AttentionPlan:
    """Resolve every selector, then refuse what the canonical rule refuses.

    Nothing is loaded to reach this decision: a second ``share`` on intersecting
    rows refuses here, in either declaration order, naming both controls and the
    one remedy. The plan is finished before the first row is read, which is what
    makes the refusal a refusal *before loading*.
    """
    terms = tuple(terms)
    resolved: list[ResolvedTerm] = []
    for term in terms:
        if term.mode not in ATTENTION_MODES:
            _refuse(term.control, f'{term.mode!r} is not a write on the {ATTENTION} resource; '
                                  f'the canonical resource carries {ATTENTION_MODES}')
        resolved.append(ResolvedTerm(term.control, term.mode, resolve(layout, term.rows),
                                     term.amount, term.joint))
    shares = [term for term in resolved if term.mode == 'share']
    partitioned = any(term.partitioned for term in terms)
    weighted_partition = any(term.weighted_partition for term in terms)
    if partitioned or weighted_partition:
        if partitioned and weighted_partition:
            partition_control = next(term.control for term in terms if term.partitioned)
            weighted_control = next(term.control for term in terms if term.weighted_partition)
            if partition_control == weighted_control:
                _refuse(partition_control, 'one declaration cannot mix the two partition opt-ins')
            _refuse_pair(partition_control, weighted_control,
                         'one declaration cannot mix the two partition opt-ins')
        owner = next(term.control for term in terms if term.partitioned or term.weighted_partition)
        for term in terms:
            if term.mode == 'share' and (
                    not (term.partitioned or term.weighted_partition) or term.control != owner):
                _refuse_pair(owner, term.control,
                             'one partition cannot include a competing redistribution')
        if any(not term.rows for term in shares):
            _refuse(owner, 'an empty share does not select a packed row')
    for index, first in enumerate(shares):
        for second in shares[index + 1:]:
            if not first.rows & second.rows:
                continue  # disjoint rows: both redistributions have their own mass
            if first.joint is not None and first.joint == second.joint:
                if first.amount != second.amount:
                    _refuse_pair(first.control, second.control,
                                 f'one joint redistribution of the {ATTENTION} rows declares two amounts')
                continue
            _refuse_pair(first.control, second.control,
                         f'{first.control} and {second.control} both share the {ATTENTION} rows')
    return AttentionPlan(tuple((term.rows, term.amount) for term in resolved if term.mode == 'pull'),
                         _one_redistribution_per_row(shares), partitioned, weighted_partition)


def _partition_weights(weights: list[float], shares: tuple[tuple[frozenset[int], float], ...]) -> list[float]:
    """Scale held groups against one baseline and distribute only to unheld rows."""
    gain = {row: value for rows, value in shares for row in rows}
    held = math.fsum(weights[i] * value for i, value in gain.items())
    free = math.fsum(weight for i, weight in enumerate(weights) if i not in gain)
    # If all live rows are held, final normalization renormalizes those rows.
    remaining = max(0.0, math.fsum(weights) - held)
    result = []
    for i, weight in enumerate(weights):
        if i in gain:
            result.append(weight * gain[i])
        else:
            result.append((weight / free) * remaining if free else 0.0)
    return result


def _weighted_partition_weights(weights: list[float],
                                shares: tuple[tuple[frozenset[int], float], ...]) -> list[float]:
    """The owner's weighted partition: hold each reduction against one baseline.

    Every covered row keeps ``natural * gain`` of the *natural* (softmax) mass
    while its gain is below one; a gain of one or more, and every row no share
    reaches, is a recipient. The held mass comes off the one baseline and the
    residual is split between recipients in proportion to their weighted
    baseline ``natural * gain`` — the allocation RAMP's standalone
    ``merge_weights`` computes. When nothing is free, only the held mass
    renormalizes.
    """
    gain = {row: value for rows, value in shares for row in rows}
    total = math.fsum(weights)
    natural = [weight / total if total else 0.0 for weight in weights]
    weighted = [value * gain.get(index, 1.0) for index, value in enumerate(natural)]
    held = [value if gain.get(index, 1.0) < 1.0 else 0.0 for index, value in enumerate(weighted)]
    free = [value - keep for value, keep in zip(weighted, held)]
    free_total = math.fsum(free)
    if not free_total:
        held_total = math.fsum(held)
        return [value / held_total if held_total else 0.0 for value in held]
    spread = max(0.0, 1.0 - math.fsum(held)) / free_total
    return [keep + value * spread for keep, value in zip(held, free)]


#: The frozen ``inputs.md`` D5 budget (owner, 26 December 2026): the ceilings a
#: kernel must meet before the broker will run it. A kernel declaring a peak VRAM
#: delta or a step-time overhead past either figure is refused, never absorbed,
#: and a dense ``[B,H,Q,K]`` attention bias is refused outright at
#: ``D5_DENSE_TOKEN_CEILING`` tokens and above.
D5_PEAK_VRAM_DELTA_BYTES = 256 << 20
D5_STEP_TIME_OVERHEAD = 0.05
D5_DENSE_TOKEN_CEILING = 12_288

#: The two kernels the capability matrix carries, by name.
DENSE_KERNEL = 'dense-bias'
FUSED_KERNEL = 'fused-span-mass'


def _dense_redistribution(weights: Sequence[float],
                          shares: tuple[tuple[frozenset[int], float], ...]) -> list[float]:
    """The one ``share`` over a materialised ``[B,H,Q,K]`` bias.

    The broker's original single path, unchanged: every share in the host's
    order, each share's held and remaining mass computed by scanning the whole
    row, and the row scaled in place.
    """
    weights = list(weights)
    for rows, gain in shares:
        held = math.fsum(weight for row, weight in enumerate(weights) if row in rows)
        rest = math.fsum(weight for row, weight in enumerate(weights) if row not in rows)
        if not rest:
            continue  # no mass outside the shared rows: there is nothing to move
        other = (held + rest - gain * held) / rest if gain < 1 else 1.0
        weights = [weight * (gain if row in rows else other) for row, weight in enumerate(weights)]
    return weights


def _fused_redistribution(weights: Sequence[float],
                          shares: tuple[tuple[frozenset[int], float], ...]) -> list[float]:
    """The same ``share``, fused from the resolved spans and never materialised.

    The dense kernel asks, per share, for the mass held inside the share and the
    mass left outside it, over a full ``[B,H,Q,K]`` bias. This kernel folds each
    span to two scalars instead — the mass the span owns and the one factor every
    row outside it picks up — so each row's final scale is read off the span that
    owns it and no dense bias is ever built. Row for row it agrees with
    :func:`_dense_redistribution`.
    """
    spans = tuple(shares)
    if not spans:
        return list(weights)
    total = math.fsum(weights)
    steps: list[tuple[frozenset[int], float, float, float, bool]] = []
    outside = 1.0
    for rows, gain in spans:
        held = outside * math.fsum(weights[row] for row in sorted(rows))
        rest = total - held
        moved = bool(rest)
        other = (total - gain * held) / rest if moved and gain < 1 else 1.0
        steps.append((rows, gain, outside, other, moved))
        if moved:
            total = held * gain + rest * other
        outside *= other
    scale = dict.fromkeys(range(len(weights)), outside)
    suffix = 1.0
    for rows, gain, before, other, moved in reversed(steps):
        factor = before * (gain if moved else 1.0) * suffix
        for row in rows:
            scale[row] = factor
        suffix *= other
    return [weight * scale[row] for row, weight in enumerate(weights)]


@dataclass(frozen=True)
class KernelSpec:
    """What one row-redistribution kernel may serve, and what it declares it costs.

    ``operators`` are the ``attention`` verbs the kernel serves — today the one
    ``share`` redistribution; ``token_ceiling`` is the longest request it may
    serve. ``peak_vram_delta_bytes`` and ``step_time_overhead`` are the two costs
    it declares against standalone RAMP, the figures the frozen D5 budget caps.
    """

    name: str
    operators: frozenset[str]
    token_ceiling: int
    peak_vram_delta_bytes: int
    step_time_overhead: float


@dataclass(frozen=True)
class KernelEntry:
    """One row of the capability matrix: a kernel's declared spec and the kernel."""

    spec: KernelSpec
    redistribute: Callable[[Sequence[float], tuple[tuple[frozenset[int], float], ...]], list[float]]


#: The capability matrix, in the order selection reads it. ``dense-bias`` is the
#: broker's original materialised path, kept exactly as it was and admitted only
#: below ``D5_DENSE_TOKEN_CEILING``; ``fused-span-mass`` computes the same
#: redistribution from the resolved spans and carries no dense ``[B,H,Q,K]``, so
#: it serves the lengths the dense kernel may not.
KERNELS: Mapping[str, KernelEntry] = MappingProxyType({
    DENSE_KERNEL: KernelEntry(
        KernelSpec(DENSE_KERNEL, frozenset({'share'}), D5_DENSE_TOKEN_CEILING - 1,
                   peak_vram_delta_bytes=256 << 20, step_time_overhead=0.05),
        _dense_redistribution),
    FUSED_KERNEL: KernelEntry(
        KernelSpec(FUSED_KERNEL, frozenset({'share'}), 1 << 20,
                   peak_vram_delta_bytes=24 << 20, step_time_overhead=0.01),
        _fused_redistribution),
})


def _matrix_spec(name: str) -> KernelSpec:
    """The spec the matrix carries under ``name``, refused when it carries none."""
    entry = KERNELS.get(name)
    if entry is None:
        _refuse_guard(f'{name!r} is not a kernel the capability matrix carries',
                      f'name one of {", ".join(sorted(KERNELS))}')
    return entry.spec


def admit_kernel(spec: KernelSpec, *, token_length: int, operator: str = 'share') -> KernelSpec:
    """Admit one kernel for one request, or refuse it before the sampling step.

    A combination the frozen D5 budget cannot meet is refused rather than
    absorbed: a declared peak VRAM delta over ``D5_PEAK_VRAM_DELTA_BYTES``, a
    declared step-time overhead over ``D5_STEP_TIME_OVERHEAD``, an operator the
    kernel does not serve, or a token length past the kernel's ceiling. Every
    refusal names the ceiling it exceeded and the one fix.
    """
    if spec.peak_vram_delta_bytes > D5_PEAK_VRAM_DELTA_BYTES:
        _refuse_guard(
            f'the {spec.name!r} kernel declares a peak VRAM delta of '
            f'{_mib(spec.peak_vram_delta_bytes)} MiB, over the D5 budget of '
            f'{_mib(D5_PEAK_VRAM_DELTA_BYTES)} MiB',
            f'run a kernel that declares at most {_mib(D5_PEAK_VRAM_DELTA_BYTES)} MiB')
    if spec.step_time_overhead > D5_STEP_TIME_OVERHEAD:
        _refuse_guard(
            f'the {spec.name!r} kernel declares a step-time overhead of '
            f'{spec.step_time_overhead:.0%}, over the D5 budget of {D5_STEP_TIME_OVERHEAD:.0%}',
            f'run a kernel that declares at most {D5_STEP_TIME_OVERHEAD:.0%} overhead')
    if operator not in spec.operators:
        _refuse_guard(
            f'the {spec.name!r} kernel does not serve the {operator!r} redistribution, only '
            f'{sorted(spec.operators)}',
            f'run a kernel that serves the {operator!r} redistribution')
    if token_length > spec.token_ceiling:
        _refuse_guard(
            f'the {spec.name!r} kernel serves at most {spec.token_ceiling} tokens, not {token_length}',
            f'run a kernel that reaches {token_length} tokens, or lower the token length to '
            f'{spec.token_ceiling}')
    return spec


def select_kernel(*, token_length: int, operator: str = 'share') -> KernelEntry:
    """The first kernel the matrix offers for this operator and length.

    Selection reads the matrix in its declared order — the dense path first, the
    fused kernel behind it — so a length the dense kernel may serve keeps the
    original path, and a longer one moves to the fused kernel instead of being
    absorbed. A request no kernel may serve is refused, naming the furthest
    ceiling the matrix reaches.
    """
    for entry in KERNELS.values():
        try:
            admit_kernel(entry.spec, token_length=token_length, operator=operator)
        except AttentionRefusal:
            continue
        return entry
    reach = max(entry.spec.token_ceiling for entry in KERNELS.values())
    _refuse_guard(
        f'no kernel in the capability matrix serves the {operator!r} redistribution at '
        f'{token_length} tokens',
        f'lower the token length to {reach} or fewer, or add a kernel that reaches further')


def redistribute(weights: Sequence[float], shares: tuple[tuple[frozenset[int], float], ...], *,
                 kernel: str = DENSE_KERNEL) -> list[float]:
    """The one ``share`` redistribution, computed by the kernel named in ``kernel``.

    The kernel is read from the capability matrix: ``dense-bias`` is the
    broker's original materialised ``[B,H,Q,K]`` path, so a caller that names
    nothing gets exactly the row it always got, and ``fused-span-mass`` computes
    the same row from the resolved spans.
    """
    entry = KERNELS.get(kernel)
    if entry is None:
        _refuse_guard(f'{kernel!r} is not a kernel the capability matrix carries',
                      f'name one of {", ".join(sorted(KERNELS))}')
    return entry.redistribute(weights, shares)


def compose(layout: PackedLayout, terms: Sequence[AttentionTerm], *, logits: Sequence[float],
            mask: Sequence[float] = (), excluded: Iterable[int] = (),
            kernel: str = DENSE_KERNEL) -> tuple[float, ...]:
    """Compose admitted writes over one row of logits: the host-fixed order, once.

    Resolve the packed-layout selectors, apply the hard exclusions on top of the
    existing mask, sum the pulls, apply the one share, then normalize once. A
    hard zero stays zero: an excluded or masked row is left at zero and neither
    verb can bring it back. The pulls sum with :func:`math.fsum`, whose result
    does not depend on the order the amounts arrive in. The one ``share`` is
    computed by the kernel named in ``kernel``, ``dense-bias`` by default.
    """
    plan = plan_attention(layout, terms)
    values = _numbers(layout.rows, logits, 'logits')
    biases = _mask(layout.rows, mask) if mask else (0.0,) * layout.rows
    hard = frozenset(_rows(layout.rows, excluded, 'excluded rows'))

    weights = []
    for row in range(layout.rows):
        if row in hard or biases[row] == -math.inf:
            weights.append(0.0)
            continue
        weights.append(math.exp(values[row] + biases[row]
                                + math.fsum(amount for rows, amount in plan.pulls if row in rows)))

    if plan.weighted_partition:
        weights = _weighted_partition_weights(weights, plan.shares)
    elif plan.partitioned:
        weights = _partition_weights(weights, plan.shares)
    else:
        weights = redistribute(weights, plan.shares, kernel=kernel)

    total = math.fsum(weights)
    if not total:
        raise PreparationError(f'every row of the {ATTENTION} resource is masked or excluded: '
                               'nothing to normalize')
    return tuple(weight / total for weight in weights)


class AttentionRefusal(H3RequestError, PreparationError):
    """A request refused before the sampling step it would have entered.

    Carries the one plain remedy twice over: in ``str``, so a caller that only
    prints the exception still names the ceiling it exceeded and the fix, and in
    ``fix``, so the host's error envelope carries it too.
    """


def _refuse_guard(detail: str, fix: str) -> NoReturn:
    """Refuse a measured request, the message and the fix both naming the ceiling."""
    raise AttentionRefusal(f'{detail}; {fix}', code='h3.attention.guard',
                           field=ATTENTION, fix=fix)


@dataclass(frozen=True)
class AttentionGuard:
    """Refuse a request before the sampling step, on ceilings the host supplies.

    Both ceilings are constructor parameters, so the finally agreed peak and
    token-length numbers drop in here with no rework: nothing in this module
    derives either one from the sequence or from a curve, and the pack that owns
    that reading passes its own number in.
    """

    peak_vram_bytes: int
    token_length: int

    def __post_init__(self) -> None:
        for value, what in ((self.peak_vram_bytes, 'peak VRAM ceiling'),
                            (self.token_length, 'token-length ceiling')):
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise PreparationError(f'{what}: {value!r} is not a non-negative integer')

    def check(self, *, peak_vram_bytes: int, token_length: int) -> None:
        """Refuse a measured request, naming the ceiling it exceeded and the fix."""
        if peak_vram_bytes > self.peak_vram_bytes:
            _refuse_guard(
                f'the request peaks at {_mib(peak_vram_bytes)} MiB of {ATTENTION} VRAM, over the '
                f'guard ceiling of {_mib(self.peak_vram_bytes)} MiB',
                f'lower the peak below {_mib(self.peak_vram_bytes)} MiB, or raise the guard ceiling')
        if token_length > self.token_length:
            _refuse_guard(
                f'the request runs {token_length} tokens, over the guard ceiling of '
                f'{self.token_length} tokens',
                f'lower the token length below {self.token_length}, or raise the guard ceiling')


def sample_under_guard(guard: AttentionGuard, sample: Callable[[], Any], *, peak_vram_bytes: int,
                       token_length: int, kernel: str | KernelSpec | None = None) -> Any:
    """Run ``sample``, but only inside every one of the guard's ceilings.

    The guard is checked first, so a request over a ceiling is refused before
    the sampling step is entered at all: ``sample`` is never called.

    ``kernel`` names the row-redistribution kernel the step would run, or hands
    its :class:`KernelSpec` over directly. When it is given the kernel is
    admitted against the frozen D5 budget first, so a kernel that cannot serve
    this token length — the dense ``[B,H,Q,K]`` kernel at
    ``D5_DENSE_TOKEN_CEILING`` tokens and above, or any kernel declaring a peak
    VRAM delta or a step-time overhead over the budget — is refused before
    ``sample`` too, rather than silently absorbed.
    """
    if kernel is not None:
        spec = kernel if isinstance(kernel, KernelSpec) else _matrix_spec(kernel)
        admit_kernel(spec, token_length=token_length)
    guard.check(peak_vram_bytes=peak_vram_bytes, token_length=token_length)
    return sample()

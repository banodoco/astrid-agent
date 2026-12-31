"""Bounded work for declared passes: ceilings, consent and actions after a pass.

A pass can grow after it is claimed: an action that reads pass 1 may emit a
hold map that stretches pass 2 (one documented clip went from 124 to 345
frames). So every bound is computed from declarations before claim, and every
measured value is compared with the same ceilings before the next sampler runs.

``plan_pass_budgets`` is the dry run: per pass, the most frames and model calls
a pass may use (its consented ceiling), what the admitted providers' workload
declarations add to it, and the extra models they need. A model call is one
model evaluation: a sampler run makes one per step, and each provider named by
the pass adds its declared ``footprint.cost`` evaluations per step on top.
``run_pass_actions`` and ``guard_pass_start`` are its run-time halves.
"""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass
from typing import Any, Callable, Mapping, Sequence

from .spec import DeclaredPass
from .timing import SampledClock, hold_map_frame_map
from .windows import plan_windows

WORK_KEYS = ('frames', 'windows', 'model_calls', 'pixels', 'tiles', 'scratch_bytes')
WORK_LOAD_KEYS = ('windows', 'model_calls', 'pixels', 'tiles', 'scratch_bytes')


def _workload(owner: str, fields: Mapping[str, Any], what: str) -> Mapping[str, int]:
    workload = fields.get('workload')
    if workload is None:
        raise ValueError(f'{what}: {owner} declares no workload, so its work is unbounded; '
                         'declare windows, model_calls, pixels, tiles and scratch_bytes')
    return workload


def _extra_evaluations(owner: str, footprints: Mapping[str, Any], steps: int) -> int:
    """Evaluations a provider's declared footprint cost adds to a pass of ``steps`` steps.

    Cost is declared per step of the job, as one scalar or one value per job
    step; a pass with another step count reads the value at the same point of
    the schedule. A fractional total rounds up, so the bound never undercounts.
    """
    if owner not in footprints:
        raise ValueError(f'{owner}: the admitted snapshot records no footprint, so its model evaluations are unbounded')
    cost = footprints[owner]['cost']
    return math.ceil(sum(cost[index * len(cost) // steps] for index in range(steps)))


def plan_pass_budgets(passes: Sequence[DeclaredPass], document: Mapping[str, Any], *, frames: int) -> dict[str, Any]:
    """Bound each declared pass before claim, or refuse the job.

    ``document`` is the admitted contribution snapshot; ``frames`` is the sampled
    frame count of an ordinary pass. A pass that consumes an action's hold map
    cannot know its length until the action has run, so it must declare
    ``budget.max_frames`` and is planned at that ceiling.

    A pass's model calls are counted as evaluations: one per sampler step
    (``sampling.steps``), plus the extra evaluations the footprint cost of each
    provider the pass names adds per step, plus each action's declared calls.
    Raising a pass's steps therefore raises its planned calls and can push it
    past ``budget.max_model_calls``, which refuses the job before claim.

    A pass that declares ``repeat`` runs ``count`` windows of ``frames`` each, so
    its own work and every workload it pulls in are multiplied by ``count``
    (scratch memory is a peak, not a sum, and is not). The returned consent
    covers each repeated pass's window count and carry, so a different count is
    a different consent even when the ceilings are unchanged.
    """
    providers = {row['id']: row['fields'] for row in document['providers']}
    selected = set(document['selected'])
    footprints = document.get('footprints', {})
    owners: dict[str, str] = {}
    for identifier in sorted(selected):
        for action in providers.get(identifier, {}).get('actions', ()):
            owners.setdefault(action, identifier)
    media = {identifier: fields['media'] for identifier in sorted(selected)
             if 'media' in (fields := providers.get(identifier, {})).get('sockets', ()) and fields.get('media') is not None}
    named = {owner for declared in passes for owner in declared.providers}
    planned_frames: dict[str, int] = {}
    stretched: set[str] = set()
    rows = []
    for index, declared in enumerate(passes):
        # A transform no pass names is shared: it runs at the init of every pass that starts from decoded
        # media, and once after the final decode. A named one runs only in the pass that names it.
        shared = [owner for owner, declaration in media.items() if owner not in named and (
            (declaration['at'] == 'init' and declared.init is not None and declared.init.output == 'decoded')
            or (declaration['at'] == 'after_decode' and index == len(passes) - 1))]
        retiming = [owner for owner in (*declared.providers, *shared)
                    if media.get(owner, {}).get('at') == 'init' and media[owner]['time_map'] == 'emits']
        stretching = [action for action in declared.actions if action.emits == 'hold_map']
        inherited = declared.init is not None and declared.init.pass_id in stretched
        if stretching and declared.budget is None:
            raise ValueError(f"{declared.id}: action {stretching[0].id} emits a hold map, so the pass length is unbounded; "
                             'declare budget.max_frames and budget.max_model_calls')
        if retiming and declared.budget is None:
            raise ValueError(f"{declared.id}: media transform {retiming[0]} emits a time map, so the pass length is "
                             'unbounded; declare budget.max_frames and budget.max_model_calls')
        if inherited and declared.budget is None:
            raise ValueError(f"{declared.id}: pass reads {declared.init.pass_id}, whose length is stretched, so the pass "
                             'length is unbounded; declare budget.max_frames and budget.max_model_calls')
        if stretching or retiming:
            size = declared.budget['max_frames']
        else:
            size = planned_frames[declared.init.pass_id] if inherited else frames
        if stretching or retiming or inherited:
            stretched.add(declared.id)
        planned_frames[declared.id] = size
        repeat = None
        if declared.repeat is not None:
            if declared.budget is None:
                raise ValueError(f'{declared.id}: repeat is unconsented; declare budget.max_frames and budget.max_model_calls')
            repeat = plan_windows(declared.repeat.count, declared.repeat.carry, size, declared.sampling['seed'],
                                  path=f'pass {declared.id}.repeat')
        work = dict.fromkeys(WORK_KEYS, 0)
        steps = declared.sampling['steps']  # one model evaluation per step of the pass's own sampler run
        extra = 0
        for owner in declared.providers:
            if owner not in selected:
                raise ValueError(f'{declared.id}: provider {owner} is not selected')
            extra += _extra_evaluations(owner, footprints, steps)
        sampler = {'steps': steps, 'extra_evaluations': extra, 'model_calls': steps + extra}
        work['frames'], work['model_calls'] = size, sampler['model_calls']
        models: dict[str, Any] = {}
        sources = []

        def add(owner: str, over: int, what: str, *, bounded: bool) -> None:
            fields = providers[owner]
            if bounded and 'workload' not in fields and 'loop' not in fields.get('sockets', ()):
                return  # an ordinary socket fill adds no declared work
            load = _workload(owner, fields, what)
            work['windows'] += load['windows']
            work['model_calls'] += load['model_calls'] * load['windows']
            work['pixels'] += over * load['pixels'] * load['windows']
            work['tiles'] += over * load['tiles'] * load['windows']
            work['scratch_bytes'] += load['scratch_bytes']
            for model in load.get('models', ()):
                models[model['id']] = model
            sources.append({'provider': owner, 'for': what, 'workload': {key: load[key] for key in WORK_LOAD_KEYS}})

        for owner in (*declared.providers, *shared):
            add(owner, size, f'pass {declared.id}', bounded=True)
        resolved = []
        for action in declared.actions:
            owner = owners.get(action.action)
            if owner is None:
                raise ValueError(f'{declared.id}: action {action.id} names {action.action}, which no selected provider declares')
            add(owner, planned_frames[action.after], f'action {action.id}', bounded=False)
            resolved.append({**action.record(), 'provider': owner})
        if repeat is not None:
            # Every window repeats the pass and the work it pulls in; scratch
            # memory is a peak because the windows run one after another.
            for key in ('frames', 'windows', 'model_calls', 'pixels', 'tiles'):
                work[key] *= repeat.count
        if declared.budget is None:
            ceiling, declared_ceiling = {'max_frames': size, 'max_model_calls': work['model_calls']}, False
        else:
            ceiling, declared_ceiling = dict(declared.budget), True
        if work['frames'] > ceiling['max_frames']:
            if repeat is not None:
                raise ValueError(f"{declared.id}: repeat of {repeat.count} windows plans {work['frames']} frames "
                                 f"({size} each), exceeding the consented ceiling of {ceiling['max_frames']}")
            raise ValueError(f"{declared.id}: planned {work['frames']} frames exceed the consented ceiling of {ceiling['max_frames']}")
        if work['model_calls'] > ceiling['max_model_calls']:
            each = work['model_calls'] // (repeat.count if repeat is not None else 1)
            parts = (f"{steps} sampler steps + {extra} provider evaluations + "
                     f"{each - sampler['model_calls']} declared workload calls")
            if repeat is not None:
                raise ValueError(f"{declared.id}: repeat of {repeat.count} windows plans {work['model_calls']} model "
                                 f"calls ({each} each: {parts}), exceeding the consented ceiling "
                                 f"of {ceiling['max_model_calls']}")
            raise ValueError(f"{declared.id}: planned {work['model_calls']} model calls exceed the consented ceiling of "
                             f"{ceiling['max_model_calls']} ({parts})")
        row = {'pass': declared.id, 'declared': declared_ceiling, 'ceiling': ceiling, 'planned': work,
               'sampler': sampler, 'actions': resolved, 'sources': sources,
               'models': [models[key] for key in sorted(models)]}
        if repeat is not None:
            row['repeat'] = repeat.record()
        rows.append(row)
    totals = {key: sum(row['planned'][key] for row in rows) for key in WORK_KEYS}
    models = {model['id']: model for row in rows for model in row['models']}
    ceilings = {row['pass']: row['ceiling'] for row in rows}
    # Consent covers the window count too, but only once a pass repeats: a job
    # without repeat keeps the digest its existing consents were issued under.
    repeats = {row['pass']: {'count': row['repeat']['count'], 'carry': row['repeat']['carry']}
               for row in rows if 'repeat' in row}
    covered = {'ceilings': ceilings, 'repeats': repeats} if repeats else ceilings
    digest = hashlib.sha256(json.dumps(covered, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
    consent = {'covers': 'the declared pass budgets', 'ceilings': ceilings, 'digest': digest}
    if repeats:
        consent['repeats'] = repeats
    return {'passes': rows, 'totals': totals, 'models': [models[key] for key in sorted(models)],
            'consent': consent}


def _ceiling(budget: Mapping[str, Any], pass_id: str) -> Mapping[str, int]:
    for row in budget['passes']:
        if row['pass'] == pass_id:
            return row['ceiling']
    raise ValueError(f'{pass_id}: pass has no budget')


def guard_pass_start(budget: Mapping[str, Any], pass_id: str, *, frames: int | None = None,
                     model_calls: int | None = None) -> None:
    """Refuse a measured pass that exceeds its consented ceiling, before it is dispatched."""
    ceiling = _ceiling(budget, pass_id)
    if frames is not None and (type(frames) is not int or frames < 1):
        raise ValueError(f'{pass_id}: measured frame count must be a positive integer')
    if frames is not None and frames > ceiling['max_frames']:
        raise ValueError(f"{pass_id}: measured stretch of {frames} frames exceeds the accepted ceiling of "
                         f"{ceiling['max_frames']}; the pass is not dispatched")
    if model_calls is not None and model_calls > ceiling['max_model_calls']:
        raise ValueError(f"{pass_id}: {model_calls} model calls exceed the accepted ceiling of {ceiling['max_model_calls']}; "
                         'the pass is not dispatched')


@dataclass(frozen=True)
class ActionEmission:
    """What an action after a pass hands back: a hold map or other data."""
    kind: str
    data: Any
    model_calls: int = 0
    windows: int = 1


@dataclass(frozen=True)
class ActionResult:
    """A checked emission; a hold map is already a sampled clock for the consuming pass."""
    id: str
    kind: str
    data: Any
    clock: SampledClock | None = None

    @property
    def frames(self) -> int | None:
        return None if self.clock is None else len(self.clock.reads)


def run_pass_actions(budget: Mapping[str, Any], declared: DeclaredPass, outputs: Mapping[str, Any],
                     runners: Mapping[str, Callable[[Any, Mapping[str, Any]], ActionEmission]], *,
                     parameters: Mapping[str, Any] | None = None,
                     grid: Callable[[int], int] | None = None) -> dict[str, ActionResult]:
    """Run the actions that feed ``declared``, then bound the pass they shape.

    Each action reads the output of the pass it names and must emit what it
    declared, within its provider's workload. A hold map becomes the pass's
    sampled clock, and its measured length is compared with the ceiling here,
    so an over-budget stretch is stopped before the pass's sampler is dispatched.
    """
    plan = next((row for row in budget['passes'] if row['pass'] == declared.id), None)
    if plan is None:
        raise ValueError(f'{declared.id}: pass has no budget')
    loads = {row['id']: row for row in plan['actions']}
    sources = {row['for']: row['workload'] for row in plan['sources']}
    # The pass's own evaluations, every window of it: sampler steps plus provider cost.
    own = plan['sampler']['model_calls'] * (plan['repeat']['count'] if 'repeat' in plan else 1)
    results: dict[str, ActionResult] = {}
    calls = 0
    for action in declared.actions:
        if action.after not in outputs:
            raise ValueError(f'{declared.id}: action {action.id} reads {action.after}, which has produced no output')
        runner = runners.get(action.action)
        if runner is None:
            raise ValueError(f'{declared.id}: action {action.id} has no runner for {action.action}')
        provider = loads[action.id]['provider']
        emitted = runner(outputs[action.after], (parameters or {}).get(provider, {}))
        if not isinstance(emitted, ActionEmission):
            raise ValueError(f'{action.id}: an action must return an ActionEmission')
        if emitted.kind != action.emits:
            raise ValueError(f'{action.id}: action emitted {emitted.kind} but declared {action.emits}')
        load = sources[f'action {action.id}']
        if type(emitted.windows) is not int or not 1 <= emitted.windows <= load['windows']:
            raise ValueError(f"{action.id}: {emitted.windows} windows exceed the declared bound of {load['windows']}")
        if type(emitted.model_calls) is not int or not 0 <= emitted.model_calls <= load['model_calls'] * emitted.windows:
            raise ValueError(f"{action.id}: {emitted.model_calls} model calls exceed the declared bound of "
                             f"{load['model_calls'] * emitted.windows} for {emitted.windows} windows")
        calls += emitted.model_calls
        clock = None
        if emitted.kind == 'hold_map':
            world = hold_map_frame_map(emitted.data, path=action.id)
            clock = SampledClock.padded(world, canvas_frames=world[-1] + 1, path=action.id, grid=grid)
            guard_pass_start(budget, declared.id, frames=len(clock.reads), model_calls=own + calls)
        results[action.id] = ActionResult(action.id, emitted.kind, emitted.data, clock)
    guard_pass_start(budget, declared.id, model_calls=own + calls)
    return results

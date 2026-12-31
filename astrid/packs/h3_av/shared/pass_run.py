"""Run a declared multi-pass job whose passes depend on steps that run between them.

A compiled graph cannot run an action after a pass, a media transform at a
pass's ``init`` or after its decode: each step needs a measured output that
exists only once the earlier pass has sampled. ``run_declared_passes`` is that
run-time half. In declared order it runs each pass's actions on the earlier
pass's output, passes the earlier output through the pass's ``init``
transforms, stops a measured stretch over the consented ceiling before the
pass is dispatched, writes each retimed pass's curve on its composed clock and
binds it as that pass's run input, samples the pass through the host's stage
executor at the measured length, and finally inverts the delivered pass back
to the world clock and refuses a wrong recovered length before publication.

H3 loads no provider code and submits no graph here: the host supplies the
step runners (``PassSteps``) and the stage executor (``sample``), as it supplies
admitted provider facts. ``compile_job`` lists the steps a job needs in
``capabilities['run_time_steps']``; an engine that submits one graph refuses
such a job before claim (``hooks.build``).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping

from .budget import ActionEmission, ActionResult, guard_pass_start, run_pass_actions
from .generation import MediaValue, pass_audio_input, run_media_socket, write_curve_audio
from .spec import resolve_declared_passes
from .timing import SampledClock, job_clock, pass_clocks


@dataclass(frozen=True)
class PassOutput:
    """What one pass hands on: its latent and decoded picture and sound.

    The stage executor returns them on the pass's sampled run. A pass that is
    not retimed hands on its picture on the world clock (grid padding dropped);
    a retimed pass keeps its sampled length and carries its time map.
    """
    latent: Any
    images: MediaValue
    audio: MediaValue | None = None


@dataclass(frozen=True)
class PassStage:
    """One pass for the stage executor to sample.

    ``frames`` is the length the pass samples: the job's sampled run, or the
    measured stretch of a retimed pass. ``init`` is the earlier output after
    this pass's ``init`` transforms (``None`` for a pass without ``init``), and
    ``run_inputs`` binds the inputs only run time can write, by name.
    """
    pass_id: str
    record: Mapping[str, Any]
    frames: int
    init: PassOutput | None
    run_inputs: Mapping[str, Path] = field(default_factory=dict)


@dataclass(frozen=True)
class PassSteps:
    """The host's runners for the steps between passes.

    ``actions`` maps an action id to ``runner(earlier output, parameters) ->
    ActionEmission``. ``transforms(pass_id, actions)`` returns the media
    transforms for one pass by provider id, given that pass's checked action
    results (a stretch reads the hold map its action emitted).
    """
    actions: Mapping[str, Callable[[PassOutput, Mapping[str, Any]], ActionEmission]]
    transforms: Callable[[str, Mapping[str, ActionResult]],
                         Mapping[str, Callable[[MediaValue, Mapping[str, Any]], MediaValue]]]


@dataclass(frozen=True)
class PassRun:
    """The delivered media on the world clock and what each pass ran with."""
    images: MediaValue
    audio: MediaValue | None
    clocks: Mapping[str, SampledClock]
    stages: tuple[PassStage, ...]
    actions: Mapping[str, Mapping[str, ActionResult]]


def _select(value: MediaValue, picks: tuple[int, ...]) -> MediaValue:
    """The picture frames at ``picks``, by index; identity when nothing is dropped."""
    if picks == tuple(range(value.properties['frames'])):
        return value
    return MediaValue(value.wire_type, {**value.properties, 'frames': len(picks)}, data=value.data[list(picks)])


def _with_clock(value: MediaValue | None, clock: SampledClock) -> MediaValue | None:
    return None if value is None else MediaValue(value.wire_type, value.properties, data=value.data, clock=clock)


def _curve_inputs(pid: str, record: Mapping[str, Any], clock: SampledClock, preparation: Mapping[str, Any],
                  out_dir: Path) -> dict[str, Path]:
    """Write each curve the pass carries as audio on its own composed clock."""
    names = (record.get('clock') or {}).get('run_inputs', ())
    if not names:
        return {}
    bindings = preparation['job']['contribution_snapshot']['document'].get('asset_bindings', {})
    assets = {row['asset']: row for row in preparation.get('assets', ())}
    written: dict[str, Path] = {}
    for name in names:
        binding = name.removesuffix(f'::{pid}')
        receipt = bindings.get(binding)
        if pass_audio_input(binding, pid) != name or receipt is None or receipt['kind'] != 'audio':
            raise ValueError(f'{pid}: run input {name!r} names no admitted curve audio of this pass')
        source = (assets.get(receipt['asset']) or {}).get('path')
        if not source:
            raise ValueError(f"{pid}: curve audio {receipt['asset']!r} has no prepared file to write {name!r} from")
        out_dir.mkdir(parents=True, exist_ok=True)
        written[name] = write_curve_audio(Path(source), receipt, clock.delivered,
                                          out_dir / f"{binding}.{pid}.wav")
    return written


def run_declared_passes(compilation: Mapping[str, Any], preparation: Mapping[str, Any], *,
                        sample: Callable[[PassStage], PassOutput], steps: PassSteps,
                        out_dir: Path) -> PassRun:
    """Run every declared pass in order with its steps between, then deliver on the world clock."""
    job = preparation['job']
    declared = resolve_declared_passes(job.get('passes'), job['sampling'])
    capabilities = compilation['capabilities']
    if 'budget' not in capabilities or len(declared) < 2:
        raise ValueError('run-time pass steps need a compiled job of two or more declared passes')
    budget, assembly = capabilities['budget'], compilation['socket_assembly']
    records = {row['id']: row for row in capabilities['passes']}
    parameters = assembly.get('parameters', {})
    sampled_frames = len(assembly['frame_map'])
    base = job_clock(assembly['frame_map'], canvas_frames=assembly['canvas_frames'], path='job')
    world = base.recovery(path='job')
    outputs: dict[str, PassOutput] = {}
    retimes: dict[str, SampledClock] = {}
    emitted: dict[str, Mapping[str, ActionResult]] = {}
    stages: list[PassStage] = []
    clocks: dict[str, SampledClock] = {}
    for index, item in enumerate(declared):
        pid = item.id
        results = run_pass_actions(budget, item, outputs, steps.actions, parameters=parameters)
        emitted[pid] = results
        transforms = steps.transforms(pid, results)
        init, frames = None, sampled_frames
        if item.init is not None:
            earlier = outputs[item.init.pass_id]
            if item.init.output == 'latent':
                init = PassOutput(earlier.latent, earlier.images, earlier.audio)
            else:
                images = run_media_socket(assembly, at='init', value=earlier.images, transforms=transforms, pass_id=pid)
                audio = None if earlier.audio is None else run_media_socket(
                    assembly, at='init', value=earlier.audio, transforms=transforms, pass_id=pid)
                init = PassOutput(earlier.latent, images, audio)
            if init.images.clock is not None:
                if init.images.clock is not earlier.images.clock:
                    if init.images.clock.padding_frames:
                        raise ValueError(f'{pid}: the init stretch declares {init.images.clock.padding_frames} '
                                         'padding frames; a retimed pass samples exactly the frames it returns, '
                                         'so the stretch must reach the model grid by its holds')
                    retimes[pid] = init.images.clock
                frames = init.images.properties['frames']
        held = next((row.id for row in results.values() if row.kind == 'hold_map'), None)
        if held is not None and pid not in retimes:
            raise ValueError(f'{pid}: action {held} emitted a hold map, but no media transform at the pass init '
                             'retimed it; the pass is not dispatched')
        # The measured length, not the planned one, is held to the consented ceiling.
        guard_pass_start(budget, pid, frames=frames)
        clocks = pass_clocks(declared[:index + 1], base=base, retimes=retimes)
        stage = PassStage(pid, records[pid], frames, init,
                          _curve_inputs(pid, records[pid], clocks[pid], preparation, Path(out_dir)))
        stages.append(stage)
        produced = sample(stage)
        if not isinstance(produced, PassOutput) or not isinstance(produced.images, MediaValue):
            raise ValueError(f'{pid}: the stage executor must return a PassOutput with decoded images')
        if produced.images.properties['frames'] != frames:
            raise ValueError(f"{pid}: the pass sampled {produced.images.properties['frames']} frames, not the "
                             f"{frames} it was dispatched with")
        carried = None if init is None else init.images.clock
        if carried is None:
            outputs[pid] = PassOutput(produced.latent, _select(produced.images, world), produced.audio)
        else:
            outputs[pid] = PassOutput(produced.latent, _with_clock(produced.images, carried),
                                      _with_clock(produced.audio, carried))
    final = declared[-1].id
    delivered = outputs[final]
    transforms = steps.transforms(final, emitted[final])
    images = run_media_socket(assembly, at='after_decode', value=delivered.images, transforms=transforms, pass_id=final)
    audio = None if delivered.audio is None else run_media_socket(
        assembly, at='after_decode', value=delivered.audio, transforms=transforms, pass_id=final)
    length = clocks[final].delivered_length
    if images.clock is not None or (audio is not None and audio.clock is not None):
        raise ValueError(f'{final}: the delivered pass still carries its time map; no transform inverted it, '
                         'so nothing is published')
    if images.properties['frames'] != length:
        raise ValueError(f"{final}: recovered {images.properties['frames']} frames but the world clock delivers "
                         f'{length}; nothing is published')
    return PassRun(images, audio, clocks, tuple(stages), emitted)


__all__ = ['PassOutput', 'PassRun', 'PassStage', 'PassSteps', 'run_declared_passes']

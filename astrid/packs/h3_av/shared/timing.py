"""Exact MiniMax H3 continuation timing.

The Seitanism continuation graph preserves a 39-frame audiovisual prefix in
each sampled extension.  The model's raw video runs are ``5 + 17*k`` frames,
so the user-visible suffix is ``raw_frames - context_frames``.  Treating the
requested suffix duration as the raw run duration can therefore produce a
fully preserved, zero-generation latent.
"""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass
from fractions import Fraction
from typing import Any, Mapping, Sequence


H3_FPS = 24
H3_FIRST_RUN_FRAMES = 5
H3_RUN_STRIDE_FRAMES = 17
H3_DEFAULT_CONTEXT_FRAMES = 39
H3_AV_CONTEXT_STRIDE_FRAMES = 51


class ContinuationTimingError(ValueError):
    """A continuation cannot be represented by the pinned H3 graph."""


def frame_index(seconds: Fraction | int | float | str, path: str, *, fps: int = H3_FPS) -> int:
    """Convert frame-aligned seconds to an integer frame index."""

    # Exact request times never pass through the legacy float projection used
    # by media coverage and v1 callers.
    if not isinstance(seconds, float):
        frame = Fraction(seconds) * fps
        if frame.denominator == 1:
            return frame.numerator
    else:
        frame = round(seconds * fps)
        if abs(frame / fps - seconds) <= 1e-6:
            return frame
    raise ContinuationTimingError(f"{path} must be aligned to the selected graph's {fps} fps frame grid")


def is_h3_run(frame_count: int) -> bool:
    return frame_count >= H3_FIRST_RUN_FRAMES and (frame_count - H3_FIRST_RUN_FRAMES) % H3_RUN_STRIDE_FRAMES == 0


def is_shared_av_context(frame_count: int) -> bool:
    return (
        frame_count >= H3_DEFAULT_CONTEXT_FRAMES
        and (frame_count - H3_DEFAULT_CONTEXT_FRAMES) % H3_AV_CONTEXT_STRIDE_FRAMES == 0
    )


def smallest_h3_run_at_least(frame_count: int) -> int:
    """Return the first native H3 video run at least ``frame_count`` long."""

    required = max(H3_FIRST_RUN_FRAMES, int(frame_count))
    steps = max(0, math.ceil((required - H3_FIRST_RUN_FRAMES) / H3_RUN_STRIDE_FRAMES))
    return H3_FIRST_RUN_FRAMES + steps * H3_RUN_STRIDE_FRAMES


def validate_loop_time_map(declaration: Mapping[str, Any], *,
                           frame_map: tuple[int, ...], arrangement: str,
                           path: str) -> tuple[int, ...]:
    """Check a loop against the arrangement chosen by the compiler.

    Both maps run from sampled-frame index to canvas-frame index. The caller
    supplies the expected map and arrangement from its existing lowering;
    this helper neither classifies a job nor chooses a different arrangement.
    """
    if not isinstance(declaration, Mapping):
        raise ValueError(f"{path}: loop declaration must be an object")
    length, declared_map = declaration.get('length'), declaration.get('time_map')
    if type(length) is not int or length < 1:
        raise ValueError(f"{path}: declared loop length must be a positive integer")
    if (not isinstance(declared_map, (list, tuple)) or not declared_map
            or any(type(frame) is not int or frame < 0 for frame in declared_map)):
        raise ValueError(f"{path}: declared loop time map must contain nonnegative integer frames")
    if length != len(declared_map):
        raise ValueError(f"{path}: declared loop length {length} differs from time-map length {len(declared_map)}")
    if not frame_map or any(type(frame) is not int or frame < 0 for frame in frame_map):
        raise ValueError(f"{path}: compiler time map must contain nonnegative integer frames")
    if not isinstance(arrangement, str) or not arrangement:
        raise ValueError(f"{path}: compiler arrangement must be named")
    if declaration.get('arrangement') != arrangement:
        raise ValueError(f"{path}: declared loop arrangement differs from compiler arrangement {arrangement!r}")
    if length != len(frame_map):
        raise ValueError(f"{path}: declared loop length {length} differs from compiler length {len(frame_map)}")
    if tuple(declared_map) != tuple(frame_map):
        raise ValueError(f"{path}: declared loop time map differs from compiler arrangement")
    return tuple(declared_map)


def hold_map_frame_map(payload: Mapping[str, Any] | Sequence[int], *, path: str) -> tuple[int, ...]:
    """Expand a hold map (factor per world frame) into a sampled-to-world map.

    ``{"holds": [1, 2, 1], "world_len": 3}`` is the MAINodes Time Smear
    emission; a bare list is accepted. Frame ``i`` repeats ``holds[i]``
    times, so the map is many-to-one and its inverse must return the world
    length, which a declared ``world_len`` must equal.
    """
    holds = payload.get('holds') if isinstance(payload, Mapping) else payload
    if not isinstance(holds, (list, tuple)) or not holds:
        raise ValueError(f"{path}: hold map needs a non-empty 'holds' list")
    if any(type(value) is not int or value < 1 for value in holds):
        raise ValueError(f"{path}: hold factors must be positive integers")
    if isinstance(payload, Mapping) and payload.get('world_len') is not None:
        world_len = payload['world_len']
        if type(world_len) is not int or world_len != len(holds):
            raise ValueError(f"{path}: hold map world_len {world_len!r} does not match {len(holds)} holds")
    return tuple(frame for frame, factor in enumerate(holds) for _ in range(factor))


@dataclass(frozen=True)
class SampledClock:
    """One sampled run on the delivered clock, with holds and grid padding.

    A repeated final frame may be a hold or grid padding, and recovery alone
    cannot tell them apart, so padding is declared. Curves follow ``reads``;
    masks, audio, positions and recovery follow ``delivered``.
    """

    reads: tuple[int, ...]      # delivered frame each sampled slot reads; padding reads the last one
    canvas_frames: int
    padding_frames: int

    @classmethod
    def from_frame_map(cls, frame_map: Sequence[int], *, canvas_frames: int,
                       padding_frames: int, path: str) -> SampledClock:
        if type(canvas_frames) is not int or canvas_frames < 1:
            raise ValueError(f"{path}: canvas length must be a positive integer")
        if not frame_map or any(type(frame) is not int or frame < 0 for frame in frame_map):
            raise ValueError(f"{path}: sampled time map must contain nonnegative integer frames")
        if type(padding_frames) is not int or not 0 <= padding_frames < len(frame_map):
            raise ValueError(f"{path}: padding must leave a delivered frame in the sampled run")
        delivered_count = len(frame_map) - padding_frames
        for slot, frame in enumerate(frame_map[:delivered_count]):
            if frame >= canvas_frames:
                raise ValueError(f"{path}: slot {slot} reads frame {frame} beyond the canvas but is not declared padding")
        reads = list(frame_map)
        for slot in range(delivered_count, len(reads)):
            if reads[slot] < canvas_frames - 1:
                raise ValueError(f"{path}: slot {slot} is declared padding but reads frame {reads[slot]} before the final canvas frame")
            reads[slot] = canvas_frames - 1
        return cls(tuple(reads), canvas_frames, padding_frames)

    @classmethod
    def padded(cls, frame_map: Sequence[int], *, canvas_frames: int, path: str,
               grid: Any = None) -> SampledClock:
        """Pad a delivered map to the model grid by declared padding.

        ``grid`` maps a delivered length to the sampled run length (default:
        the smallest native H3 run). The pad repeats the final canvas frame
        and is declared, so recovery restores each delivered position once.
        """
        delivered = len(frame_map)
        if delivered < 1:
            raise ValueError(f"{path}: sampled time map must contain nonnegative integer frames")
        total = (grid or smallest_h3_run_at_least)(delivered)
        if type(total) is not int or total < delivered:
            raise ValueError(f"{path}: grid length {total!r} cannot hold {delivered} delivered frames")
        if type(canvas_frames) is not int or canvas_frames < 1:
            raise ValueError(f"{path}: canvas length must be a positive integer")
        padding = total - delivered
        return cls.from_frame_map([*frame_map, *([canvas_frames - 1] * padding)],
                                  canvas_frames=canvas_frames, padding_frames=padding, path=path)

    @property
    def delivered_length(self) -> int:
        """Frames an inverse must return: the canvas from its first sampled frame."""
        return self.canvas_frames - min(frame for frame in self.delivered if frame is not None)

    def real_time(self, slot: int, *, path: str, fps: int = H3_FPS) -> Fraction:
        """Real time, in seconds, that a sampled slot reads; padding reads the last frame."""
        if type(slot) is not int or not 0 <= slot < len(self.reads):
            raise ValueError(f"{path}: slot {slot!r} is outside the sampled run")
        return Fraction(self.reads[slot], fps)

    def evaluate_curve(self, keys: Sequence[Sequence[Any]], *, path: str) -> tuple[Fraction, ...]:
        """Evaluate a piecewise-linear curve keyed at delivered frames, once per sampled slot."""
        points = [(Fraction(x), Fraction(str(y))) for x, y in keys]
        if not points or any(a[0] >= b[0] for a, b in zip(points, points[1:])):
            raise ValueError(f"{path}: curve keys must be non-empty and strictly increasing in frame")

        def at(frame: int) -> Fraction:
            if frame <= points[0][0]:
                return points[0][1]
            for (x0, y0), (x1, y1) in zip(points, points[1:]):
                if frame <= x1:
                    return y0 + (frame - x0) * (y1 - y0) / (x1 - x0)
            return points[-1][1]
        return tuple(at(frame) for frame in self.reads)

    def compose(self, media: SampledClock, *, path: str) -> SampledClock:
        """Compose this earlier pass with a later media map into one clock.

        ``media`` maps its sampled slots to this pass's delivered slots, so
        its canvas must be exactly what this pass delivered; padding is
        trimmed between passes. The result maps the later pass's slots to
        the world canvas, so every clock-typed read goes through one table.
        """
        delivered = len(self.reads) - self.padding_frames
        if media.canvas_frames != delivered:
            raise ValueError(f"{path}: media map reads {media.canvas_frames} frames but the earlier pass delivered {delivered}")
        return SampledClock.from_frame_map([self.reads[read] for read in media.reads],
                                           canvas_frames=self.canvas_frames,
                                           padding_frames=media.padding_frames, path=path)

    def compose_inverse(self, media: SampledClock, *, earlier_picks: Sequence[int],
                        media_picks: Sequence[int], path: str) -> tuple[int, ...]:
        """Chain two checked inverses into picks on the later pass's slots.

        The result must return the composed clock's delivered length, so a
        pick that is wrong in either pass, or a map that drops a frame, is
        refused instead of recovering a shorter or shifted clip.
        """
        composed = self.compose(media, path=path)
        earlier = self.check_inverse(earlier_picks, path=f'{path}.earlier')
        later = media.check_inverse(media_picks, path=f'{path}.media')
        base = min(frame for frame in media.delivered if frame is not None)
        chained = []
        for slot in earlier:
            if slot < base:
                raise ValueError(f"{path}: slot {slot} of the earlier pass is outside the media map's sampled range")
            chained.append(later[slot - base])
        return composed.check_inverse(chained, path=path)

    @property
    def delivered(self) -> tuple[int | None, ...]:
        cut = len(self.reads) - self.padding_frames
        return tuple(None if slot >= cut else frame for slot, frame in enumerate(self.reads))

    def slot(self, frame: int, *, path: str, selector: int | None = None) -> int:
        if selector is not None:
            return self._check_pick(selector, frame, path)
        matches = [slot for slot, read in enumerate(self.delivered) if read == frame]
        if not matches:
            raise ValueError(f"{path}: canvas frame {frame} is unsampled")
        if len(matches) != 1:
            raise ValueError(f"{path}: canvas frame {frame} is ambiguous in the sampled time map; select one of slots {matches}")
        return matches[0]

    def interval(self, start: int, stop: int, *, path: str) -> tuple[int, int]:
        if stop <= start:
            raise ValueError(f"{path}: interval end must follow its start")
        covered = sorted((frame, slot) for slot, frame in enumerate(self.delivered)
                         if frame is not None and start <= frame < stop)
        sampled = {frame for frame, _ in covered}
        missing = next((frame for frame in range(start, stop) if frame not in sampled), None)
        if missing is not None:
            raise ValueError(f"{path}: canvas frame {missing} is unsampled")
        indices = [slot for _, slot in covered]
        if indices != list(range(indices[0], indices[0] + len(indices))):
            raise ValueError(f"{path}: interval is not contiguous in the sampled time map")
        return indices[0], indices[-1] + 1

    def recovery(self, *, path: str) -> tuple[int, ...]:
        first: dict[int, int] = {}
        for slot, frame in enumerate(self.delivered):
            if frame is not None:
                first.setdefault(frame, slot)
        lowest = min(first)
        missing = next((frame for frame in range(lowest, self.canvas_frames) if frame not in first), None)
        if missing is not None:
            raise ValueError(f"{path}: canvas frame {missing} is unsampled")
        return tuple(first[frame] for frame in range(lowest, self.canvas_frames))

    def check_inverse(self, picks: Sequence[int], *, path: str) -> tuple[int, ...]:
        expected = self.delivered_length
        lowest = self.canvas_frames - expected
        if len(picks) != expected:
            raise ValueError(f"{path}: inverse length {len(picks)} differs from the sampled frame range {expected}")
        for pick, frame in zip(picks, range(lowest, self.canvas_frames)):
            self._check_pick(pick, frame, path)
        return tuple(picks)

    def _check_pick(self, pick: int, frame: int, path: str) -> int:
        if type(pick) is not int:
            raise ValueError(f"{path}: sampled slot pick must be an integer")
        if not 0 <= pick < len(self.reads):
            raise ValueError(f"{path}: slot {pick} is outside the sampled run")
        if pick >= len(self.reads) - self.padding_frames:
            raise ValueError(f"{path}: slot {pick} is padding")
        if self.reads[pick] != frame:
            raise ValueError(f"{path}: slot {pick} reads frame {self.reads[pick]}, not {frame}")
        return pick


def job_clock(frame_map: Sequence[int], *, canvas_frames: int, path: str) -> SampledClock:
    """The job's own sampled run as a clock: raw slots past the canvas are declared padding."""
    padding = sum(1 for frame in frame_map if frame >= canvas_frames)
    return SampledClock.from_frame_map(frame_map, canvas_frames=canvas_frames, padding_frames=padding, path=path)


def pass_clocks(passes: Sequence[Any], *, base: SampledClock,
                retimes: Mapping[str, SampledClock] | None = None) -> dict[str, SampledClock]:
    """Each declared pass's clock on the world canvas.

    A pass without ``init`` samples the job's own clock ``base``. A pass that
    starts from an earlier pass's output samples that pass's clock, composed
    with the media map that retimes it (``retimes`` by pass id: the clock a
    hold-map action emitted). Every clock-typed read of a pass goes through its
    own entry, so a point keyed at delivered frame N reads the same real time
    in every pass. A retime is run-time data, so a pass absent from ``retimes``
    keeps its predecessor's clock.
    """
    retimes = dict(retimes or {})
    ids = [declared.id for declared in passes]
    if set(retimes) - set(ids):
        raise ValueError(f"retimed pass {sorted(set(retimes) - set(ids))[0]!r} is not declared")
    clocks: dict[str, SampledClock] = {}
    for declared in passes:
        if declared.init is None:
            if declared.id in retimes:
                raise ValueError(f"pass {declared.id!r} has no init, so nothing earlier can be retimed into it")
            clocks[declared.id] = base
            continue
        earlier = clocks[declared.init.pass_id]
        retime = retimes.get(declared.id)
        clocks[declared.id] = earlier if retime is None else earlier.compose(retime, path=f"pass {declared.id}")
    return clocks


def convert_clock_parameter(value: Any, declaration: Mapping[str, Any], *,
                            canvas_frames: int, frame_map: tuple[int, ...] | None = None,
                            path: str, kept_frames: tuple[int, ...] = (),
                            kept_audio_samples: tuple[tuple[int, int], ...] = (),
                            clock_map: SampledClock | None = None) -> Any:
    """Convert a declared clip clock through sampled-frame → canvas-frame data.

    The map is explicit input, not a second arrangement classifier: either a
    raw ``frame_map`` (a missing frame is unsampled, repeated targets are
    ambiguous even for ranges) or a composed ``clock_map`` carrying holds and
    declared padding (a hold stays ambiguous for a point, a range covers every
    copy, and padding is never a target). Keep exact rational request
    expressions until the final integer conversion.
    """
    from .request_v2 import _time_expression, resolve_time

    if type(canvas_frames) is not int or canvas_frames < 1:
        raise ValueError(f"{path}: canvas length must be a positive integer")
    if clock_map is not None:
        if frame_map is not None:
            raise ValueError(f"{path}: give either a frame map or a composed clock, not both")
        if clock_map.canvas_frames != canvas_frames:
            raise ValueError(f"{path}: canvas length {canvas_frames} differs from the composed clock's {clock_map.canvas_frames}")
    elif frame_map is None or not frame_map or any(type(frame) is not int or frame < 0 for frame in frame_map):
        raise ValueError(f"{path}: sampled time map must contain nonnegative integer frames")
    if declaration.get('kept_policy') not in ('allow', 'refuse'):
        raise ValueError(f"{path}: unsupported kept-span policy")
    if declaration.get('unsampled_policy') != 'refuse':
        raise ValueError(f"{path}: unsupported unsampled-span policy; use refuse")
    if declaration.get('space', 'frames') not in ('frames', 'latent'):
        raise ValueError(f"{path}: unsupported mask time space")
    clock = declaration.get('clock')

    def mapped(frame: int, *, check_picture_ownership: bool = True) -> int:
        if check_picture_ownership and frame in kept_frames and declaration['kept_policy'] == 'refuse':
            raise ValueError(f"{path}: canvas frame {frame} is kept by exact ownership")
        if clock_map is not None:
            return clock_map.slot(frame, path=path)
        matches = [index for index, target in enumerate(frame_map) if target == frame]
        if len(matches) != 1:
            reason = 'unsampled' if not matches else 'ambiguous in the sampled time map'
            raise ValueError(f"{path}: canvas frame {frame} is {reason}")
        return matches[0]

    def resolve(expression: Any, *, point: bool) -> int:
        return resolve_time(_time_expression(expression, path), clock=Fraction(H3_FPS),
                            end=canvas_frames, path=path, point=point)

    if clock == 'clip_time':
        return mapped(resolve(value, point=True))
    if clock in ('frame_range', 'mask_time'):
        if not isinstance(value, (list, tuple)) or len(value) != 2:
            raise ValueError(f"{path}: {clock} requires a half-open [start, end) pair")
        # Frame ranges use frame numbers; explicit unit objects remain typed.
        expressions = [item if isinstance(item, Mapping) or item == 'end' else {'frame': item}
                       for item in value]
        start, end = (resolve(expression, point=False) for expression in expressions)
        if end <= start:
            raise ValueError(f"{path}: interval end must follow its start")
        if clock_map is not None:
            for frame in range(start, end):
                if frame in kept_frames and declaration['kept_policy'] == 'refuse':
                    raise ValueError(f"{path}: canvas frame {frame} is kept by exact ownership")
            first, stop = clock_map.interval(start, end, path=path)
            indices = [first, stop - 1]
        else:
            indices = [mapped(frame) for frame in range(start, end)]
            if indices != list(range(indices[0], indices[0] + len(indices))):
                raise ValueError(f"{path}: interval is not contiguous in the sampled time map")
        if clock == 'mask_time' and declaration.get('space', 'frames') == 'latent':
            # H3 video chunks repeat 1,4,4,4,4 over every 17-frame block.
            def latent(frame: int) -> int:
                block, offset = divmod(frame, 17)
                return block * 5 + (0 if offset == 0 else 1 + (offset - 1) // 4)
            return [latent(indices[0]), latent(indices[-1]) + 1]
        return [indices[0], indices[-1] + 1]
    if clock == 'audio_time':
        sample = resolve_time(_time_expression(value, path), clock=Fraction(48000),
                              end=canvas_frames * 2000, path=path, point=True)
        if (declaration['kept_policy'] == 'refuse'
                and any(start <= sample < end for start, end in kept_audio_samples)):
            raise ValueError(f"{path}: audio sample {sample} is kept by exact ownership")
        frame, offset = divmod(sample, 2000)
        return mapped(frame, check_picture_ownership=False) * 2000 + offset
    if clock == 'denoising_progress':
        if isinstance(value, bool):
            raise ValueError(f"{path}: denoising progress must be between zero and one")
        progress = Fraction(str(value))
        if not 0 <= progress <= 1:
            raise ValueError(f"{path}: denoising progress must be between zero and one")
        return float(progress)
    if clock == 'block_depth':
        if type(value) is not int or value < 0:
            raise ValueError(f"{path}: block depth must be a nonnegative integer")
        return value
    raise ValueError(f"{path}: clock {clock!r} requires an explicit source or spatial map")


@dataclass(frozen=True)
class ContinuationTiming:
    fps: int
    source_frames: int
    requested_output_frames: int
    requested_new_frames: int
    context_frames: int
    raw_extension_frames: int
    generated_capacity_frames: int
    trim_tail_frames: int
    expected_graph_output_frames: int

    @property
    def workflow_duration(self) -> float:
        """Raw duration passed to the workflow's H3-length expression."""

        return self.raw_extension_frames / self.fps

    @property
    def requested_output_duration(self) -> float:
        return self.requested_output_frames / self.fps

    @property
    def expected_graph_output_duration(self) -> float:
        return self.expected_graph_output_frames / self.fps

    def to_dict(self) -> dict[str, int | float]:
        return {
            **asdict(self),
            "workflow_duration": self.workflow_duration,
            "requested_output_duration": self.requested_output_duration,
            "expected_graph_output_duration": self.expected_graph_output_duration,
        }


def plan_continuation(
    *,
    source_end: Fraction | int | float | str,
    output_duration: Fraction | int | float | str,
    context_frames: int = H3_DEFAULT_CONTEXT_FRAMES,
) -> ContinuationTiming:
    """Plan one full-timeline continuation for the pinned Seitanism graph."""

    context = int(context_frames)
    if not is_shared_av_context(context):
        raise ContinuationTimingError(
            "context_frames must be a shared H3 video/audio boundary (39, 90, 141, ...)"
        )
    source_frames = frame_index(source_end, "source.range[1]")
    if source_frames < context:
        raise ContinuationTimingError(
            f"continuation requires at least {context} source frames; received {source_frames}"
        )
    requested_output_frames = frame_index(output_duration, "output.duration")
    requested_new_frames = requested_output_frames - source_frames
    if requested_new_frames <= 0:
        raise ContinuationTimingError("continuation must request at least one net new frame")

    raw_extension_frames = smallest_h3_run_at_least(context + requested_new_frames)
    generated_capacity_frames = raw_extension_frames - context
    if generated_capacity_frames <= 0:
        raise ContinuationTimingError(
            "H3 extension would preserve its whole latent and generate zero new frames"
        )
    if generated_capacity_frames < requested_new_frames:
        raise ContinuationTimingError("H3 extension has insufficient net-new-frame capacity")
    trim_tail_frames = generated_capacity_frames - requested_new_frames
    return ContinuationTiming(
        fps=H3_FPS,
        source_frames=source_frames,
        requested_output_frames=requested_output_frames,
        requested_new_frames=requested_new_frames,
        context_frames=context,
        raw_extension_frames=raw_extension_frames,
        generated_capacity_frames=generated_capacity_frames,
        trim_tail_frames=trim_tail_frames,
        expected_graph_output_frames=source_frames + generated_capacity_frames,
    )


def plan_from_preparation(preparation: Mapping[str, Any]) -> ContinuationTiming | None:
    """Return timing for a continuation preparation, otherwise ``None``."""

    request = preparation.get("request")
    if not isinstance(request, Mapping) or request.get("operation") != "continue":
        return None
    source = request.get("source")
    output = request.get("output")
    if not isinstance(source, Mapping) or not isinstance(output, Mapping):
        raise ContinuationTimingError("continuation preparation is missing source/output timing")
    source_range = source.get("range")
    if not isinstance(source_range, (list, tuple)) or len(source_range) != 2:
        raise ContinuationTimingError("continuation preparation is missing source.range")
    if Fraction(str(source_range[0])) != 0:
        raise ContinuationTimingError("native continuation requires source.range to start at zero")
    if "duration" not in output:
        raise ContinuationTimingError("continuation preparation is missing output.duration")
    return plan_continuation(source_end=source_range[1], output_duration=output["duration"])


__all__ = [
    "ContinuationTiming",
    "ContinuationTimingError",
    "H3_DEFAULT_CONTEXT_FRAMES",
    "H3_FPS",
    "frame_index",
    "is_h3_run",
    "is_shared_av_context",
    "plan_continuation",
    "plan_from_preparation",
    "smallest_h3_run_at_least",
]

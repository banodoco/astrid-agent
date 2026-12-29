"""Bounded repeat: one pass sampled as overlapping windows of the same run.

A repeated pass runs ``count`` windows of ``W`` sampled frames each. Window
``i >= 1`` starts from the last ``carry`` frames of window ``i - 1``'s decoded
output, so its first ``carry`` frames are carried context that delivery must
not repeat. Windows therefore advance by ``W - carry`` clip frames and together
cover one contiguous clip: every window's reads are clip frames, so a clip-time
curve keeps running across windows instead of restarting in each one.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from .spec import MAX_REPEAT_COUNT
from .timing import SampledClock


@dataclass(frozen=True)
class Window:
    """One sampled run of a repeated pass, on the clip's frame clock."""

    index: int
    seed: int
    start: int  # first clip frame the window samples
    stop: int  # one past the last clip frame the window samples
    carry_in: int  # carried context frames that start this window
    trim: int  # leading sampled frames delivery skips (they were carried)
    delivered: tuple[int, int]  # clip-frame half-open range this window delivers

    @property
    def frames(self) -> int:
        return self.stop - self.start

    def record(self) -> dict[str, Any]:
        return {"index": self.index, "seed": self.seed, "start": self.start, "stop": self.stop,
                "carry_in": self.carry_in, "trim": self.trim, "delivered": list(self.delivered)}


@dataclass(frozen=True)
class WindowPlan:
    """The ordered windows of one repeated pass, on the clip's frame clock."""

    count: int
    carry: int
    window_frames: int
    windows: tuple[Window, ...]

    @property
    def delivered_frames(self) -> int:
        """Clip frames the windows deliver: carried context is counted once."""
        return self.count * self.window_frames - (self.count - 1) * self.carry

    def record(self) -> dict[str, Any]:
        return {"count": self.count, "carry": self.carry, "window_frames": self.window_frames,
                "delivered_frames": self.delivered_frames,
                "windows": [window.record() for window in self.windows]}

    def _window(self, index: int, path: str) -> Window:
        if type(index) is not int or not 0 <= index < self.count:
            raise ValueError(f"{path}: window {index!r} is outside the repeated pass")
        return self.windows[index]

    def clock(self, index: int, *, path: str) -> SampledClock:
        """The clip clock window ``index`` samples on: its reads are clip frames."""
        window = self._window(index, path)
        return SampledClock.from_frame_map(range(window.start, window.stop), canvas_frames=self.delivered_frames,
                                           padding_frames=0, path=path)

    def curve(self, index: int, keys: Sequence[Sequence[Any]], *, path: str) -> tuple[Any, ...]:
        """Evaluate a clip-keyed curve over window ``index`` without restarting the curve."""
        return self.clock(index, path=path).evaluate_curve(keys, path=path)

    def carry_source(self, index: int) -> tuple[int, int]:
        """Slot range ``(W - carry, W)`` of window ``index - 1``'s output that seeds window ``index``."""
        if type(index) is not int or not 0 <= index < self.count:
            raise ValueError(f"window {index!r} is outside the repeated pass")
        if index == 0:
            raise ValueError("window 0 starts from the pass's own start, so it has no carried context")
        if self.carry == 0:
            raise ValueError("carry is 0, so the windows are independent and carry no context")
        return self.window_frames - self.carry, self.window_frames

    def deliver(self, outputs: Sequence[Sequence]) -> list:
        """Trim each window's carried head and concatenate the delivered frames."""
        if len(outputs) != self.count:
            raise ValueError(f"deliver needs one output per window: {self.count} windows, {len(outputs)} outputs")
        for window, output in zip(self.windows, outputs):
            if len(output) != self.window_frames:
                raise ValueError(f"window {window.index} produced {len(output)} frames but sampled "
                                 f"{self.window_frames}")
            if window.index and self.carry:
                carried, tail = output[:self.carry], outputs[window.index - 1][self.carry_source(window.index)[0]:]
                equal = _equal(carried, tail)
                if equal is False:
                    raise ValueError(f"window {window.index} does not start with the carried context of window "
                                     f"{window.index - 1}")
        delivered = [item for window, output in zip(self.windows, outputs) for item in output[window.trim:]]
        if len(delivered) != self.delivered_frames:
            raise ValueError(f"windows deliver {len(delivered)} frames but the plan covers {self.delivered_frames}")
        return delivered


def _equal(left: Any, right: Any) -> bool | None:
    """Compare two carried slices; None when the items cannot be compared."""
    try:
        return bool(left == right)
    except (TypeError, ValueError):
        return None


def plan_windows(count: int, carry: int, window_frames: int, seed: int, *, path: str) -> WindowPlan:
    """Plan the ordered overlapping windows of one repeated pass, or refuse the plan."""
    if type(window_frames) is not int or window_frames < 1:
        raise ValueError(f"{path}: window length must be a positive integer, got {window_frames!r}")
    if type(count) is not int or not 2 <= count <= MAX_REPEAT_COUNT:
        raise ValueError(f"{path}: repeat count must be an integer from 2 to {MAX_REPEAT_COUNT}, got {count!r}")
    if type(carry) is not int or not 0 <= carry < window_frames:
        raise ValueError(f"{path}: carry must be an integer from 0 to {window_frames - 1}, got {carry!r}")
    if type(seed) is not int or seed < 0:
        raise ValueError(f"{path}: window seeds must start from a non-negative integer, got {seed!r}")
    stride = window_frames - carry
    windows = tuple(
        Window(index, seed + index, index * stride, index * stride + window_frames,
               0 if index == 0 else carry, 0 if index == 0 else carry,
               (index * stride + (0 if index == 0 else carry), index * stride + window_frames))
        for index in range(count))
    plan = WindowPlan(count, carry, window_frames, windows)
    covered = [frame for window in windows for frame in range(*window.delivered)]
    if covered != list(range(plan.delivered_frames)):
        raise ValueError(f"{path}: windows do not cover clip frames [0, {plan.delivered_frames}) exactly once")
    return plan


def delivery_timing(duration: Any, passes: Sequence[Any] | None) -> dict[str, Any]:
    """The generation timing of a job, following its final pass's repeat.

    Without a repeat this is ``generation_timing(duration)``. A repeated pass
    delivers ``WindowPlan.delivered_frames``, not the canvas: the sampled run
    is one window, so the generated clip, its composition and its verified
    coverage all have that length and nothing is trimmed. A repeat that does
    not plan is left to the compiler to refuse; it keeps the plain timing.
    """
    from .generation import generation_timing

    timing = generation_timing(duration)
    last = passes[-1] if passes else None
    repeat = last.get("repeat") if isinstance(last, Mapping) else None
    if not isinstance(repeat, Mapping):
        return timing
    try:
        plan = plan_windows(repeat.get("count"), repeat.get("carry"), timing["raw_frames"], 0, path="repeat")
    except ValueError:
        return timing
    frames = plan.delivered_frames
    return {**timing, "requested_frames": frames, "raw_frames": frames, "trim_tail_frames": 0,
            "duration": frames / timing["fps"],
            "repeat": {"count": plan.count, "carry": plan.carry, "window_frames": plan.window_frames,
                       "delivered_frames": frames}}

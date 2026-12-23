#!/usr/bin/env python3
"""T22 — nested-counting bound for a counting executor wrapped by timed Dials and Audio-CFG.

Plan 149 (Composable signals and modulation) · MOD-1 dependency ledger · case T22.

Reproduces the Plan 149 counterexample "Nested work" on a plain CPU host:
no GPU, no torch, no comfy, no rendering. Every value is deterministic.

Grounding, read at the pinned revisions recorded in ``../ledger.md``:

* Kent ``sampling/audio_cfg.py`` @ ``e5d518a8c27c945ec2995fa76873b1f7055cfe99``
  lines 113-166: the wrapper always runs one conditioned pass
  (``denoised_cond = executor(...)``, L121/L123), and when the branch is active
  (``active = abs(self.audio_cfg - 1.0) > 1e-6 and _sigma_in_window(...)``, L125)
  it runs a *second*, unconditioned pass on the same inner executor
  (``denoised_uncond = executor(...)``, L147). Inactive -> one inner call;
  active -> two. This is the ``1`` versus ``2`` audio branch factor.
* Kent ``sampling/audio_lora.py`` @ ``e5d518a8...`` lines 170-184: the per-H3-group
  ``1,4,4,4,4`` peak pool (``pool_envelope_to_latent``) — the grid the timed Dial
  groups are scheduled against.
* Steerable Motion ``providers/contributions.py`` @ ``b2ba1db1...`` lines 449-474:
  additive per-provider accounting (``provider_cost = [a + b ...]`` and
  ``total = [a + b ...]``). It sums a provider's per-step cost into the job total,
  so it cannot see an executor that is *nested* and then multiplied by an outer
  wrapper — which is what makes the additive number wrong here.
* Steerable Motion ``subpacks/ramp/ramp_paths.py`` @ ``6448b39b...`` ``is_neutral``:
  a neutral anchor is skipped and the step runs stock attention — the fast path a
  constant ("neutral") Dial group takes.

Expected bound (Plan 149 tasks.md T22): ``1, 2, 3`` without guidance, ``2, 4, 6``
with both audio branches active, for zero, one and two nontrivial active Dial groups.
"""
from __future__ import annotations

import json
import sys

FRAME_PER_TOKEN = (1, 4, 4, 4, 4)  # H3 frame grouping, as pinned in both repos


# --- the counting executor -------------------------------------------------
class CountingExecutor:
    """The innermost executor. One call is one network evaluation of the job step."""

    def __init__(self) -> None:
        self.calls = 0
        self.trace: list[str] = []

    def __call__(self, label: str) -> int:
        self.calls += 1
        self.trace.append(label)
        return self.calls


class DialGroup:
    """One timed Dial group: a curve sampled per H3 group.

    ``values`` is the curve's value at each scheduled group. A group whose values
    never leave the first one is *neutral*: ``ramp_paths.is_neutral`` skips it and
    the step runs stock attention, so it schedules no extra evaluation.
    """

    def __init__(self, name: str, values: tuple[float, ...]) -> None:
        self.name = name
        self.values = tuple(values)

    @property
    def nontrivial(self) -> bool:
        return any(value != self.values[0] for value in self.values)


# --- wrappers --------------------------------------------------------------
def dial_wrapper(inner, groups: tuple[DialGroup, ...]):
    """Stack the timed Dials around ``inner``.

    Worst case is one scheduled context evaluation per active (nontrivial) group
    plus the stock evaluation the job always performs.
    """

    def run(label: str = "stock") -> int:
        scheduled = 0
        for group in groups:
            if group.nontrivial:
                inner(f"dial:{group.name}")
                scheduled += 1
        inner(label)
        return scheduled + 1

    return run


def audio_cfg_wrapper(inner, active: bool):
    """Wrap ``inner`` as Kent's Audio-CFG does: cond always, uncond only when active."""

    def run() -> int:
        inner("cond")
        if active:
            inner("uncond")
        return 2 if active else 1

    return run


def worst_case(groups: tuple[DialGroup, ...], audio_cfg_active: bool) -> tuple[int, list[str]]:
    counter = CountingExecutor()
    wrapped = audio_cfg_wrapper(dial_wrapper(counter, groups), audio_cfg_active)
    wrapped()
    return counter.calls, counter.trace


def additive_accounting(groups: tuple[DialGroup, ...], audio_cfg_active: bool) -> int:
    """The Steerable Motion picture: base + each wrapper's own per-step cost, summed."""
    base = 1
    dial_cost = sum(1 for group in groups if group.nontrivial)
    audio_cost = 1 if audio_cfg_active else 0
    return base + dial_cost + audio_cost


# --- the H3 scheduling grid the Dials land on -------------------------------
def group_of(frame: int, groups: tuple[int, ...] = FRAME_PER_TOKEN) -> int:
    """Zero-based H3 group index containing a zero-based visible ``frame``."""
    index = 0
    cursor = 0
    while True:
        span = groups[index % len(groups)]
        if cursor + span > frame:
            return index
        cursor += span
        index += 1


def main() -> int:
    print("T22 nested-counting bound — Plan 149 MOD-1")
    print("python", sys.version.split()[0])
    print()

    print("H3 frame grouping (FRAME_PER_TOKEN):", FRAME_PER_TOKEN)
    print("group of visible frame 1:", group_of(1), "| frame 4:", group_of(4),
          "| frame 2:", group_of(2), "-> frames 1 and 4 share one group")
    print()

    rows = []
    groups_by_count = {
        0: (),
        1: (DialGroup("dial_a", (0.0, 0.5, 1.0, 0.5, 0.0)),),
        2: (DialGroup("dial_a", (0.0, 0.5, 1.0, 0.5, 0.0)),
            DialGroup("dial_b", (1.0, 0.0, 0.25, 1.0, 0.5))),
    }

    print("=== worst-case nested counts ===")
    print(f"{'dial groups':>12} | {'audio-cfg off':>13} | {'audio-cfg on':>12} | "
          f"{'additive off':>12} | {'additive on':>11}")
    for count, groups in groups_by_count.items():
        off, _ = worst_case(groups, audio_cfg_active=False)
        on, _ = worst_case(groups, audio_cfg_active=True)
        rows.append((count, off, on))
        print(f"{count:>12} | {off:>13} | {on:>12} | "
              f"{additive_accounting(groups, False):>12} | "
              f"{additive_accounting(groups, True):>11}")

    expected_off = [1, 2, 3]
    expected_on = [2, 4, 6]
    observed_off = [row[1] for row in rows]
    observed_on = [row[2] for row in rows]
    print()
    print("observed  off/on:", observed_off, observed_on)
    print("expected  off/on:", expected_off, expected_on)
    assert observed_off == expected_off, (observed_off, expected_off)
    assert observed_on == expected_on, (observed_on, expected_on)

    missed = []
    for count, groups in groups_by_count.items():
        for active in (False, True):
            additive = additive_accounting(groups, active)
            nested, _ = worst_case(groups, active)
            if additive != nested:
                missed.append({"groups": count, "audio_cfg_active": active,
                               "additive": additive, "nested": nested})
    print()
    print("additive accounting misses:", json.dumps(missed))
    assert missed, "additive accounting was expected to under-count nested work"
    for row in missed:
        assert row["additive"] < row["nested"]

    print()
    print("=== fast paths ===")
    neutral = (DialGroup("dial_neutral", (0.4, 0.4, 0.4, 0.4, 0.4)),)
    neutral_count, _ = worst_case(neutral, audio_cfg_active=False)
    print("one neutral Dial group, audio-cfg off ->", neutral_count, "(skipped, stock only)")
    assert neutral_count == 1
    active_count, _ = worst_case(neutral, audio_cfg_active=True)
    print("one neutral Dial group, audio-cfg on  ->", active_count, "(only the audio branch doubles)")
    assert active_count == 2
    inactive_audio, _ = worst_case(groups_by_count[2], audio_cfg_active=False)
    print("two active groups, audio-cfg inactive ->", inactive_audio, "(window closed: no second pass)")
    assert inactive_audio == 3

    print()
    print("=== raw trace, two active groups with both audio branches ===")
    calls, trace = worst_case(groups_by_count[2], audio_cfg_active=True)
    for index, label in enumerate(trace, 1):
        print(f"  {index:>2}. {label}")
    print("total inner executor calls:", calls)
    assert calls == 6

    print()
    print("T22 PASS: bounds 1,2,3 (off) and 2,4,6 (on); additive accounting under-counts")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

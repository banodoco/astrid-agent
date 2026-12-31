"""The private sequential capture is sent only for a batch Runtime cannot verify without it."""
from __future__ import annotations

import pytest

from astrid.sdk.timeline._commit_preview import capture_sequential_execution, private_capture_is_unnecessary

BASE = {"revision_id": "rev-1", "publication_id": "txn-1"}
MOVED = {"revision_id": "rev-2", "publication_id": "txn-2"}


def _binding(key, *, phase="input", ref="parent", physical="parent", ordinal=0, **extra):
    return {"key": key, "ref": ref, "physical_ref": physical, "path": [],
            "boundary": {"phase": phase, "command_ordinal": ordinal}, **extra}


def _effect(ordinal, *, physical="parent"):
    """The before/after output pins of one effect of step ``s<ordinal>``."""
    pins = [_binding("commit.effect", phase="effect", ref=physical, physical=physical, ordinal=ordinal,
                     step_id=f"s{ordinal}") for _ in range(2)]
    for pin, side in zip(pins, ("before", "after")):
        pin["boundary"]["side"] = side
    return pins


def _prepared(*bindings_by_command, head=BASE, **metadata):
    """One step per command, the way a caller that declares no steps records them."""
    return {"expected_head": head, "records": {
        "commands": [{"ordinal": ordinal, "bindings": bindings}
                     for ordinal, bindings in enumerate(bindings_by_command)],
        "steps": [{"id": f"s{ordinal}", "command_ordinals": [ordinal]}
                  for ordinal in range(len(bindings_by_command))],
        "undo_of": [], "undo_steps": None, "restored_from": None, **metadata}}


def _batch(*extra):
    """A parent-only batch whose second command also carries ``extra``."""
    return _prepared(_effect(0), [_binding("commit.input", ordinal=1), *extra, *_effect(1)])


@pytest.mark.parametrize("binding,expected", [
    (_binding("media.track", ref="parent/track:V2"), True),
    # The physical image decides. A whole-timeline scope over a closure without
    # shots, and an occurrence row, are both held by the parent image.
    (_binding("commit.read", ref="timeline"), True),
    (_binding("commit.atomic", ref="timeline"), True),
    (_binding("collection.owner:collection.clips", ref="occurrence:o"), True),
    # The same scope over a closure with shots binds each of their images.
    (_binding("commit.read", ref="timeline", physical="shot-revision:a"), False),
    (_binding("commit.atomic", ref="timeline", physical="internal-revision:a"), False),
    (_binding("fork.source", ref="occurrence:o/source", physical="internal-revision:a"), False),
    (_binding("commit.effect", phase="effect", ref="shot-revision:a", physical="shot-revision:a"), False),
    # A staged dependency is exactly what the proof is for.
    (_binding("commit.materialization", successor="shot-revision:b"), False),
    # Only a logical shot is recorded without its physical image.
    ({"key": "shot.owner", "ref": "shot:a", "dependencies": []}, False),
])
def test_physical_image_decides_whether_a_same_head_batch_keeps_the_capture(binding, expected):
    assert private_capture_is_unnecessary(_batch(binding), BASE, {}) is expected


@pytest.mark.parametrize("overrides", [
    {"head": MOVED},
    # The same bytes published again are still another head.
    {"head": {**BASE, "publication_id": "txn-2"}},
    {"undo_of": ["txn-0"]},
    {"undo_steps": {"txn-0": ["step-1"]}},
    {"restored_from": {"revision_id": "rev-0"}},
])
def test_moved_heads_inverses_and_restores_always_keep_the_capture(overrides):
    assert private_capture_is_unnecessary(_prepared(_effect(0), _effect(1)), BASE, {})
    assert not private_capture_is_unnecessary(_prepared(_effect(0), _effect(1), **overrides), BASE, {})


def test_a_replay_binding_keeps_the_capture():
    assert not private_capture_is_unnecessary(_batch(), BASE, {(0, 0): "parent"})


def test_a_step_without_an_output_pin_keeps_the_capture_unless_it_is_last():
    assert not private_capture_is_unnecessary(_prepared([], _effect(1)), BASE, {})
    assert private_capture_is_unnecessary(_prepared(_effect(0), []), BASE, {})


class _Port:
    """The Runtime side of the capture seam."""

    def __init__(self):
        self.captures = []

    def capture_sequential_execution(self, capture):
        self.captures.append(capture)


class _Plan:
    def __init__(self, boundary):
        self.records, self._sequential_execution, self.label = [], [boundary], "Move"


def _deliver(prepared):
    port = _Port()
    context = {"request": {"base_revision_id": BASE["revision_id"],
                           "base_publication_id": BASE["publication_id"]}}
    capture_sequential_execution(port, context, _Plan("original"), _Plan("landing"), {}, prepared)
    return port.captures


def test_same_head_parent_batch_delivers_nothing_to_the_port():
    assert _deliver(_batch()) == []


def test_moved_head_batch_delivers_the_complete_original_and_landing_execution():
    capture, = _deliver(_prepared(_effect(0), _effect(1), head=MOVED))

    assert capture["original"]["evaluated_head"] == BASE
    assert capture["original"]["commands"] == ["original"]
    assert capture["landing"]["evaluated_head"] == MOVED
    assert capture["landing"]["commands"] == ["landing"]
    assert capture["original"]["records"]["label"] == "Move"

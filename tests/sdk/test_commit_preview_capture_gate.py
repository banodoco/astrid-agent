"""The private sequential capture is sent only when Runtime can require it."""
from __future__ import annotations

import pytest

from astrid.sdk.timeline._commit_preview import capture_sequential_execution, private_capture_is_unnecessary

BASE = {"revision_id": "rev-1", "publication_id": "txn-1"}
MOVED = {"revision_id": "rev-2", "publication_id": "txn-2"}


def _binding(key, *, phase, physical=None, ref="parent"):
    binding = {"key": key, "ref": ref, "boundary": {"phase": phase, "command_ordinal": 0}}
    if physical is not None:
        binding["physical_ref"] = physical
    return binding


def _prepared(bindings, *, head=BASE, undo_of=(), undo_steps=(), restored_from=None):
    return {"expected_head": head,
            "records": {"commands": [{"ordinal": 0, "bindings": list(bindings)}],
                        "undo_of": list(undo_of), "undo_steps": list(undo_steps),
                        "restored_from": restored_from}}


@pytest.mark.parametrize("bindings,replay,expected", [
    # A parent-only first command on the evaluated head: Runtime cannot ask for a proof.
    ([_binding("commit.effect", phase="effect", physical="parent"),
      _binding("commit.input", phase="input", physical="parent")], {}, True),
    ([], {}, True),
    # A physical shot or internal revision outside the head images is the moved-head
    # staged-alias case Runtime demands a proof for.
    ([_binding("commit.read", phase="input", physical="shot-revision:abc")], {}, False),
    ([_binding("commit.read", phase="input", physical="internal-revision:abc")], {}, False),
    # Runtime inspects input-phase bindings on the first command only.
    ([_binding("commit.read", phase="effect", physical="shot-revision:abc")], {}, True),
    # Replay bindings index physical turnover even when the head did not move.
    ([_binding("commit.effect", phase="effect", physical="parent")], {("k",): "v"}, False),
    # A staged dependency can predate the command that consumes it.
    ([_binding("commit.materialization", phase="input", physical="shot-revision:a")], {}, False),
])
def test_capture_is_unnecessary_only_for_same_head_parent_only_batches(bindings, replay, expected):
    assert private_capture_is_unnecessary(_prepared(bindings), BASE, replay) is expected


@pytest.mark.parametrize("overrides", [
    {"head": MOVED},
    {"undo_of": ["txn-0"]},
    {"undo_steps": ["step-1"]},
    {"restored_from": {"revision_id": "rev-0"}},
])
def test_moved_heads_and_complex_batches_always_keep_the_capture(overrides):
    prepared = _prepared([_binding("commit.effect", phase="effect", physical="parent")], **overrides)
    assert private_capture_is_unnecessary(prepared, BASE, {}) is False


class _Port:
    """The Runtime side of the capture seam."""

    def __init__(self):
        self.captures = []

    def capture_sequential_execution(self, capture):
        self.captures.append(capture)


class _Plan:
    def __init__(self, records, boundaries, label=None):
        self.records = records
        self._sequential_execution = boundaries
        if label is not None:
            self.label = label


CONTEXT = {"request": {"base_revision_id": BASE["revision_id"],
                       "base_publication_id": BASE["publication_id"]}}


def _deliver(port, original, plan, prepared, replay=None):
    capture_sequential_execution(port, CONTEXT, original, plan, replay or {}, prepared)
    return port.captures


def test_same_head_parent_only_batch_delivers_nothing_to_the_port():
    port = _Port()
    plan = _Plan([], ["boundary"])
    prepared = _prepared([_binding("commit.effect", phase="effect", physical="parent")])

    assert _deliver(port, plan, plan, prepared) == []


def test_moved_head_plan_delivers_the_complete_original_and_landing_execution():
    port = _Port()
    original = _Plan([], ["original-boundary"], label="Move")
    landing = _Plan([], ["landing-boundary"], label="Move")
    prepared = _prepared([_binding("commit.effect", phase="effect", physical="parent")], head=MOVED)
    prepared["records"]["label"] = "Move"

    capture, = _deliver(port, original, landing, prepared)

    assert capture["original"]["evaluated_head"] == BASE
    assert capture["original"]["commands"] == ["original-boundary"]
    assert capture["landing"]["evaluated_head"] == MOVED
    assert capture["landing"]["commands"] == ["landing-boundary"]
    assert capture["original"]["records"]["label"] == "Move"

"""The private sequential capture is sent only when Runtime can require it."""
from __future__ import annotations

import pytest

from astrid.sdk.timeline._commit_preview import capture_sequential_execution, private_capture_is_unnecessary

BASE = {"revision_id": "rev-1", "publication_id": "txn-1"}
MOVED = {"revision_id": "rev-2", "publication_id": "txn-2"}

PARENT_EFFECT = {"key": "commit.effect", "ref": "parent", "physical_ref": "parent",
                 "boundary": {"phase": "effect", "command_ordinal": 0}, "path": ["config", "clips"]}
PARENT_INPUT = {"key": "commit.input", "ref": "parent", "physical_ref": "parent",
                "boundary": {"phase": "input", "command_ordinal": 1}, "path": []}
TRACK_READ = {"key": "media.track", "ref": "parent/track:V2", "physical_ref": "parent",
              "boundary": {"phase": "input", "command_ordinal": 1}, "path": ["config", "tracks", "id:V2"]}


def _binding(key, *, phase, ref, physical, ordinal=0, path=()):
    return {"key": key, "ref": ref, "physical_ref": physical,
            "boundary": {"phase": phase, "command_ordinal": ordinal}, "path": list(path)}


def _records(*bindings_by_ordinal):
    return [{"ordinal": ordinal, "bindings": list(bindings)}
            for ordinal, bindings in enumerate(bindings_by_ordinal)]


def _prepared(commands, *, head=BASE, undo_of=(), undo_steps=(), restored_from=None):
    return {"expected_head": head,
            "records": {"commands": commands, "undo_of": list(undo_of),
                        "undo_steps": list(undo_steps), "restored_from": restored_from}}


# The exact shapes a native two-command media batch records (probed against a real Runtime).
NATIVE_PARENT_ONLY = _records(
    [PARENT_EFFECT, PARENT_EFFECT],
    [PARENT_INPUT, dict(PARENT_INPUT, key="media.owner"), TRACK_READ, PARENT_EFFECT, PARENT_EFFECT],
)


@pytest.mark.parametrize("commands,replay,expected", [
    # A batch that only ever names the parent timeline: Runtime cannot ask for a proof.
    (NATIVE_PARENT_ONLY, {}, True),
    (_records([PARENT_EFFECT]), {}, True),
    (_records([], []), {}, True),
    # A shot or internal-timeline image, in EITHER phase and in ANY command: the
    # moved-head staged-alias case Runtime demands a proof for.
    (_records([_binding("commit.effect", phase="effect", ref="shot-revision:a",
                        physical="shot-revision:a")]), {}, False),
    (_records([PARENT_EFFECT], [_binding("commit.effect", phase="effect", ref="internal-revision:a",
                                         physical="internal-revision:a", ordinal=1)]), {}, False),
    (_records([_binding("commit.read", phase="input", ref="shot-revision:a",
                        physical="shot-revision:a")]), {}, False),
    (_records([PARENT_EFFECT], [_binding("fork.source", phase="input",
                                         ref="occurrence:f2-occurrence/source",
                                         physical="internal-revision:document-diff-e0", ordinal=1)]), {}, False),
    # A child address bound against the parent image is still a child dependency.
    (_records([_binding("collection.owner:collection.clips", phase="input",
                        ref="occurrence:f2-occurrence", physical="parent")]), {}, False),
    # A whole-timeline read can include every child image.
    (_records([_binding("commit.read", phase="input", ref="timeline", physical="parent")]), {}, False),
    # A staged dependency is exactly what the proof is for.
    (_records([_binding("commit.materialization", phase="input", ref="parent", physical="parent")]), {}, False),
    # Nothing is proven about a binding whose image is not recorded at all.
    (_records([{"key": "commit.effect", "ref": "parent", "boundary": {"phase": "effect"}}]), {}, False),
    # A replay binding indexes physical turnover even on the evaluated head.
    (NATIVE_PARENT_ONLY, {("k",): "v"}, False),
])
def test_capture_is_unnecessary_only_for_parent_only_batches(commands, replay, expected):
    assert private_capture_is_unnecessary(_prepared(commands), BASE, replay) is expected


@pytest.mark.parametrize("overrides", [
    {"head": MOVED},
    {"undo_of": ["txn-0"]},
    {"undo_steps": ["step-1"]},
    {"restored_from": {"revision_id": "rev-0"}},
])
def test_moved_heads_and_complex_batches_always_keep_the_capture(overrides):
    assert private_capture_is_unnecessary(_prepared(NATIVE_PARENT_ONLY, **overrides), BASE, {}) is False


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

    assert _deliver(port, plan, plan, _prepared(NATIVE_PARENT_ONLY)) == []


def test_moved_head_plan_delivers_the_complete_original_and_landing_execution():
    port = _Port()
    original = _Plan([], ["original-boundary"], label="Move")
    landing = _Plan([], ["landing-boundary"], label="Move")
    prepared = _prepared(NATIVE_PARENT_ONLY, head=MOVED)
    prepared["records"]["label"] = "Move"

    capture, = _deliver(port, original, landing, prepared)

    assert capture["original"]["evaluated_head"] == BASE
    assert capture["original"]["commands"] == ["original-boundary"]
    assert capture["landing"]["evaluated_head"] == MOVED
    assert capture["landing"]["commands"] == ["landing-boundary"]
    assert capture["original"]["records"]["label"] == "Move"

"""Plan 55 LS-15, the fast lane: a warm job with the same key recomputes nothing.

The VibeComfy pack's session holds, per target, the facts the first job with a
key verified. This proves the acceptance: on the second job with the same key
the fast lane is taken and no full-path preparation runs, the job still produces
its outputs and a record, a changed key / prepared identity / engine surface
falls back to the full path, and two concurrent jobs never share process state.
"""
from __future__ import annotations

import json
import os
import threading

import pytest

from astrid.packs.vibecomfy.fast_lane import (
    FAST_LANE,
    FULL_PATH,
    FastLaneError,
    FastLaneKey,
    FastLaneSession,
    LocalFastLane,
    PreparedFacts,
    input_shape,
    installation_identity,
)


def _facts(identity: str = "template-1", surface=None) -> PreparedFacts:
    return PreparedFacts(
        prepared_identity=identity,
        catalogue={"workflows": ["h3"]},
        placement={"kind": "local_server"},
        template={"path": "workflow.py", "digest": identity},
        object_info=surface,
    )


class FullPath:
    """Today's full path, naming each step a warm job must not repeat.

    ``catalogue`` is the workflow/placement lookup, ``emit`` the prepared
    template's emission and ``check`` the schema read and graph check. A job on
    the fast lane runs none of them.
    """

    def __init__(self, facts: PreparedFacts | None = None) -> None:
        self.catalogue = 0
        self.emit = 0
        self.check = 0
        self._facts = facts or _facts()

    @property
    def calls(self) -> int:
        return self.catalogue + self.emit + self.check

    def __call__(self) -> PreparedFacts:
        self.catalogue += 1
        self.emit += 1
        self.check += 1
        return self._facts


def _steps(full: FullPath) -> tuple[int, int, int]:
    return (full.catalogue, full.emit, full.check)


def _session() -> FastLaneSession:
    return FastLaneSession(target="http://127.0.0.1:8188", installation="install-1")


# -- the two lanes ------------------------------------------------------------


def test_the_first_job_with_a_key_runs_the_full_path_and_records_it():
    session = _session()
    key = session.key(workflow="wf-1", inputs={"prompt": "a"})
    prepare = FullPath()

    facts, record = session.run(
        key, prepare=prepare, execute=lambda held: ["out.png"], prepared_identity="template-1",
    )

    assert _steps(prepare) == (1, 1, 1)
    assert facts.prepared_identity == "template-1"
    assert record.lane == FULL_PATH and not record.reused
    assert record.outputs == ("out.png",)
    assert session.full_path_runs == 1 and session.fast_lane_runs == 0
    assert session.records == (record,)


def test_a_later_job_with_the_same_key_takes_the_fast_lane():
    session = _session()
    key = session.key(workflow="wf-1", inputs={"prompt": "a"})
    prepare = FullPath()

    first, first_record = session.run(
        key, prepare=prepare, execute=lambda held: ["out-1.png"], prepared_identity="template-1",
    )
    second, second_record = session.run(
        key, prepare=prepare, execute=lambda held: ["out-2.png"], prepared_identity="template-1",
    )

    # No full-path re-prepare/re-emit/re-check: each step ran exactly once, for
    # the first job, and the held facts are the very object it left behind.
    assert _steps(prepare) == (1, 1, 1)
    assert second is first
    assert second_record.lane == FAST_LANE and second_record.reused
    assert first_record.outputs == ("out-1.png",) and second_record.outputs == ("out-2.png",)
    assert session.full_path_runs == 1 and session.fast_lane_runs == 1
    assert [record.lane for record in session.records] == [FULL_PATH, FAST_LANE]


def test_a_new_prompt_or_seed_with_the_same_shape_shares_the_fast_lane():
    """Values never force a recomputation; only the shape does."""
    session = _session()
    prepare = FullPath()

    session.run(
        session.key(workflow="wf-1", inputs={"prompt": "a", "seed": 1}),
        prepare=prepare, execute=lambda held: (), prepared_identity="template-1",
    )
    session.run(
        session.key(workflow="wf-1", inputs={"prompt": "b", "seed": 2}),
        prepare=prepare, execute=lambda held: (), prepared_identity="template-1",
    )

    assert _steps(prepare) == (1, 1, 1)
    assert session.fast_lane_runs == 1


# -- invalidation -------------------------------------------------------------


def test_a_changed_input_shape_falls_back_to_the_full_path():
    session = _session()
    prepare = FullPath()
    session.run(session.key(workflow="wf-1", inputs={"prompt": "a"}),
                prepare=prepare, execute=lambda held: (), prepared_identity="template-1")
    session.run(session.key(workflow="wf-1", inputs={"prompt": "a", "image": "x.png"}),
                prepare=prepare, execute=lambda held: (), prepared_identity="template-1")
    session.run(session.key(workflow="wf-1", inputs={"prompt": "a", "tags": ["l", "r"]}),
                prepare=prepare, execute=lambda held: (), prepared_identity="template-1")

    assert _steps(prepare) == (3, 3, 3)
    assert session.full_path_runs == 3 and session.fast_lane_runs == 0


def test_a_changed_workflow_or_placement_falls_back_to_the_full_path():
    for field, value in (("workflow", "wf-2"), ("placement", "other")):
        session = _session()
        prepare = FullPath()
        base = dict(workflow="wf-1", inputs={"prompt": "a"})
        session.run(session.key(**base), prepare=prepare, execute=lambda held: (),
                    prepared_identity="template-1")
        session.run(session.key(**{**base, field: value}), prepare=prepare, execute=lambda held: (),
                    prepared_identity="template-1")
        assert _steps(prepare) == (2, 2, 2), field


def test_a_changed_installation_is_a_different_key_and_recomputes():
    one = FastLaneSession(target="http://127.0.0.1:8188", installation="install-1")
    two = FastLaneSession(target="http://127.0.0.1:8188", installation="install-2")
    arguments = dict(workflow="wf-1", inputs={"prompt": "a"})
    assert one.key(**arguments) != two.key(**arguments)

    two_prepare = FullPath()
    two.run(two.key(**arguments), prepare=two_prepare, execute=lambda held: (),
            prepared_identity="template-1")
    two.run(two.key(**arguments), prepare=two_prepare, execute=lambda held: (),
            prepared_identity="template-1")
    # The second installation holds its own facts: unchanged, its own second job
    # is still a fast lane.
    assert _steps(two_prepare) == (1, 1, 1) and two.fast_lane_runs == 1


def test_a_changed_prepared_identity_falls_back_to_the_full_path():
    session = _session()
    prepare = FullPath()
    key = session.key(workflow="wf-1", inputs={"prompt": "a"})

    session.run(key, prepare=prepare, execute=lambda held: (), prepared_identity="template-1")
    # The same key, but the prepared template is a different one now.
    session.run(key, prepare=FullPath(_facts("template-2")), execute=lambda held: (),
                prepared_identity="template-2")

    assert _steps(prepare) == (1, 1, 1)
    assert session.full_path_runs == 2 and session.fast_lane_runs == 0
    assert session.lookup(key).prepared_identity == "template-2"


def test_a_changed_engine_surface_invalidates_and_the_next_job_recomputes():
    session = _session()
    prepare = FullPath()
    key = session.key(workflow="wf-1", inputs={"prompt": "a"})

    session.run(key, prepare=prepare, execute=lambda held: (), prepared_identity="template-1")
    session.run(key, prepare=prepare, execute=lambda held: (), prepared_identity="template-1")
    assert _steps(prepare) == (1, 1, 1) and session.fast_lane_runs == 1

    # ComfyUI restarted: nothing held may be trusted.
    session.invalidate()
    assert session.held() == ()
    session.run(key, prepare=prepare, execute=lambda held: (), prepared_identity="template-1")

    assert _steps(prepare) == (2, 2, 2)
    assert session.generation == 1


def test_invalidation_changes_the_engine_identity_of_every_key():
    session = _session()
    before = session.key(workflow="wf-1", inputs={"prompt": "a"})
    session.invalidate()
    after = session.key(workflow="wf-1", inputs={"prompt": "a"})
    assert before != after


# -- the node list ------------------------------------------------------------


def test_the_node_list_is_read_once_per_key():
    session = _session()
    key = session.key(workflow="wf-1", inputs={"prompt": "a"})
    reads = 0

    def read():
        nonlocal reads
        reads += 1
        return {"AstridFixture": {"input": {"required": {}}}}

    first = session.surface_for(key, read)
    second = session.surface_for(key, read)

    assert reads == 1
    assert first == second == {"AstridFixture": {"input": {"required": {}}}}
    assert session.surface_reads == 1 and session.surface_reuses == 1

    # A different workflow is a different key: the list is read again.
    session.surface_for(session.key(workflow="wf-2", inputs={"prompt": "a"}), read)
    assert reads == 2


def test_a_held_node_list_is_not_a_full_path_result():
    """A session that has only read the node list must still prepare a job."""
    session = _session()
    key = session.key(workflow="wf-1", inputs={"prompt": "a"})
    session.surface_for(key, lambda: {"AstridFixture": {}})
    prepare = FullPath()

    facts, reused = session.resolve(key, prepare, prepared_identity="template-1")

    assert not reused and _steps(prepare) == (1, 1, 1)
    assert facts.prepared_identity == "template-1"
    # The node list this job already read under the key is kept beside the facts.
    assert facts.object_info == {"AstridFixture": {}}


# -- per-target sessions ------------------------------------------------------


def test_each_target_has_its_own_session():
    lane = LocalFastLane(installation="install-1")
    one = lane.session_for(target="http://127.0.0.1:8188")
    two = lane.session_for(target="http://127.0.0.1:8189")

    assert one is lane.session_for(target="http://127.0.0.1:8188")
    assert one is not two
    assert one.target == "http://127.0.0.1:8188" and two.target == "http://127.0.0.1:8189"


def test_a_session_requires_a_target_and_an_installation():
    with pytest.raises(FastLaneError):
        FastLaneSession(target="", installation="install-1")
    with pytest.raises(FastLaneError):
        FastLaneSession(target="http://127.0.0.1:8188", installation="")


# -- per-job process state (the landed job_state) -----------------------------


def test_two_concurrent_jobs_never_observe_each_others_process_state():
    session = _session()
    key = session.key(workflow="wf-1", inputs={"prompt": "a"})
    prepare = FullPath()
    observed: list[tuple[str, str | None]] = []
    started = threading.Barrier(2, timeout=30)

    def job(name: str) -> None:
        started.wait()

        def execute(_held):
            for _ in range(25):
                observed.append((name, os.environ.get("LS15_FASTLANE_SHARED")))
            return ()

        session.run(key, prepare=prepare, execute=execute,
                    pins={"LS15_FASTLANE_SHARED": name}, prepared_identity="template-1")

    threads = [threading.Thread(target=job, args=(name,)) for name in ("job-a", "job-b")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
        assert not thread.is_alive()

    assert observed
    for name, value in observed:
        assert value == name
    assert "LS15_FASTLANE_SHARED" not in os.environ
    # Both jobs still share the one fast lane their key names.
    assert len(session.records) == 2


# -- identities ---------------------------------------------------------------


def test_input_shape_records_presence_and_lengths_never_values():
    shape = input_shape({"b": "text", "a": [1, 2, 3], "c": {"x": 1}})
    assert shape == {"a": ["sequence", 3], "b": "str", "c": ["mapping", ["x"]]}
    assert input_shape(None) == {}


def test_installation_identity_follows_the_pins(tmp_path):
    def write(revision: str) -> str:
        (tmp_path / "pins.json").write_text(json.dumps({
            "schema": "astrid.engine-pins.v1",
            "sources": {"vibecomfy": {"repository": "https://example.test/vc.git", "revision": revision}},
        }), encoding="utf-8")
        return installation_identity(tmp_path)

    first = write("a" * 40)
    assert first == write("a" * 40)
    assert first != write("b" * 40)


def test_a_key_is_frozen_and_hashable():
    key = FastLaneKey("wf", "in", "place", "engine", "install")
    assert key.as_dict()["workflow"] == "wf"
    assert {key: 1}[key] == 1

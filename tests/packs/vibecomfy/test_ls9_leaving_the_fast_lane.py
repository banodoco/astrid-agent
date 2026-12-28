"""Plan 55 LS-9: leaving the fast lane, case by case.

The fast lane holds answers whose question has not changed, so it may only be
left for reasons it can see: ComfyUI restarted, the workflow was edited, or
Astrid was updated. Everything else — a model gone, a node pack gone, a prompt
ComfyUI refuses, a submit whose acknowledgement never arrived — is a surprise,
and a surprise is the full path. Each case here ends in the result today's full
path gives.

Two of the cases (a refused submit, a lost acknowledgement) are decisions of the
LS-5 transport, so they are driven through the real code the full path uses:
``_submit_refusal`` reads ComfyUI's own answer into the same typed refusal the
live preflight raises, and ``ComfyTargetClient`` never submits twice.
"""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

from astrid.core.generation.asset_gaps import comfy_validation_gaps
from astrid.core.generation.backends.comfy_target import ComfyTarget, ComfyTargetClient
from astrid.core.generation.engine_contracts import TransportError
from astrid.packs.vibecomfy.fast_lane import (
    FAST_LANE,
    FULL_PATH,
    FastLaneSession,
    LocalFastLane,
    PreparedFacts,
    installation_identity,
)
from astrid.packs.vibecomfy.local_server_engine import (
    _accepted_prompt_id,
    _gap_refusal,
    _refused_before_queueing,
    _submit_refusal,
)
from astrid.packs.vibecomfy.production_engine import ProductionEngineError

URL = "http://127.0.0.1:8188"


def _facts(identity: str = "template-1", *, outputs: tuple[str, ...] = ("render.png",)) -> PreparedFacts:
    return PreparedFacts(
        prepared_identity=identity,
        catalogue={"workflows": ["h3"]},
        placement={"kind": "local_server"},
        template={"path": "workflow.py", "digest": identity},
        object_info={"CheckpointLoaderSimple": {}},
    )


class FullPath:
    """The full path, counting the preparation a fast-lane job must not repeat."""

    def __init__(self, identity: str = "template-1") -> None:
        self.prepares = 0
        self._identity = identity

    def prepare(self) -> PreparedFacts:
        self.prepares += 1
        return _facts(self._identity)


def _session() -> FastLaneSession:
    return FastLaneSession(target=URL, installation="install-1")


def _run(session: FastLaneSession, full: FullPath, *, workflow: str = "wf-1", outputs=("render.png",)):
    """One job on *session*, exactly as the run action serves it."""
    key = session.key(workflow=workflow, inputs={"prompt": "a kite", "seed": 1})
    return session.run(key, prepare=full.prepare, execute=lambda _facts: outputs, prepared_identity=full._identity)


# -- ComfyUI restarted --------------------------------------------------------


def test_a_restarted_comfyui_leaves_the_fast_lane_for_the_full_path():
    """A restart is announced by the dropped connection: nothing held survives it."""
    session, full = _session(), FullPath()
    _, first = _run(session, full)
    _, second = _run(session, full)
    assert first.lane == FULL_PATH and second.lane == FAST_LANE
    assert full.prepares == 1

    before = session.engine()
    session.invalidate()

    _, third = _run(session, full)
    assert session.engine() != before
    assert third.lane == FULL_PATH and third.reused is False
    assert full.prepares == 2
    assert session.full_path_runs == 2 and session.fast_lane_runs == 1
    # The same typed result as before the restart: the job still produced its output.
    assert third.outputs == second.outputs == ("render.png",)


# -- a model removed, a node pack removed -------------------------------------


def test_a_removed_model_leaves_the_same_typed_refusal_as_today(tmp_path: Path):
    """ComfyUI's own refusal of a missing model keeps the preflight's type and words."""
    workflow = _workflow("AstridFixtureNode")
    rejection = {"node_errors": {"4": {
        "class_type": "CheckpointLoaderSimple",
        "errors": [{"type": "value_not_in_list",
                    "extra_info": {"input_name": "ckpt_name", "received_value": "flux-dev.safetensors"}}],
    }}}

    refusal = _submit_refusal(SimpleNamespace(rejection=rejection), workflow, URL, tmp_path)

    nodes, models = comfy_validation_gaps(rejection)
    assert models == ["flux-dev.safetensors (CheckpointLoaderSimple.ckpt_name, node 4)"]
    today = _gap_refusal(workflow, URL, tmp_path, nodes=nodes, models=models)
    assert isinstance(refusal, ProductionEngineError)
    assert (str(refusal), refusal.code) == (str(today), today.code)
    assert refusal.code == "missing_model"
    assert "flux-dev.safetensors" in str(refusal)


def test_a_removed_node_pack_leaves_the_same_typed_refusal_as_today(tmp_path: Path):
    """A class ComfyUI no longer has refuses in the preflight's own words too."""
    workflow = _workflow("AstridMissingNode")
    rejection = {"error": {"type": "missing_node_type", "extra_info": {"class_type": "AstridMissingNode"}}}

    refusal = _submit_refusal(SimpleNamespace(rejection=rejection), workflow, URL, tmp_path)

    nodes, models = comfy_validation_gaps(rejection)
    assert nodes == ["AstridMissingNode"]
    today = _gap_refusal(workflow, URL, tmp_path, nodes=nodes, models=models)
    assert (str(refusal), refusal.code) == (str(today), today.code)
    assert refusal.code == "missing_node_pack"
    assert "AstridMissingNode" in str(refusal)


def _workflow(*class_types: str) -> SimpleNamespace:
    """A workflow shaped like the one the run action hands the refusal reader."""
    return SimpleNamespace(
        metadata={}, requirements=SimpleNamespace(custom_nodes=[]),
        nodes={str(index): SimpleNamespace(class_type=name) for index, name in enumerate(class_types)},
    )


# -- the workflow edited, Astrid updated --------------------------------------


def test_an_edited_workflow_leaves_the_fast_lane_for_the_full_path():
    """The edited workflow is a different identity: the next job prepares again."""
    session, full = _session(), FullPath()
    _, first = _run(session, full, workflow="wf-1")
    _, again = _run(session, full, workflow="wf-1")
    assert (first.lane, again.lane) == (FULL_PATH, FAST_LANE)

    edited = FullPath(identity="template-2")
    _, after_edit = _run(session, edited, workflow="wf-1#edited")
    assert after_edit.lane == FULL_PATH
    assert edited.prepares == 1
    assert after_edit.outputs == first.outputs == ("render.png",)


def test_an_astrid_update_leaves_the_fast_lane_for_the_full_path(tmp_path: Path):
    """An install/update rewrites the pins, so the next job is a different key."""
    pack_root = tmp_path / "vibecomfy"
    pack_root.mkdir()
    pins = pack_root / "pins.json"

    def write(revision: str) -> None:
        pins.write_text(json.dumps({"sources": {"comfyui": {"repository": "r", "revision": revision}}}),
                        encoding="utf-8")

    write("a" * 40)
    lane = LocalFastLane()
    before = lane.session_for(target=URL, installation=installation_identity(pack_root))
    full = FullPath()
    _, job = _run(before, full)
    assert job.lane == FULL_PATH

    write("b" * 40)
    installed = installation_identity(pack_root)
    assert installed != before.installation
    after = lane.session_for(target=URL, installation=installed)
    assert after is not before
    updated = FullPath(identity="template-2")
    _, next_job = _run(after, updated)
    assert next_job.lane == FULL_PATH and updated.prepares == 1
    assert next_job.outputs == job.outputs == ("render.png",)


# -- a submit whose acknowledgement is lost -----------------------------------


class _DroppingComfy:
    """A ComfyUI that accepts the POST and never answers it."""

    def __init__(self) -> None:
        fixture = self
        self.prompts = 0

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_args) -> None:
                pass

            def do_POST(self) -> None:
                self.rfile.read(int(self.headers.get("Content-Length", "0")))
                fixture.prompts += 1
                self.close_connection = True

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.server.server_port}"

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        assert not self.thread.is_alive()


def test_a_lost_submit_acknowledgement_is_never_resubmitted():
    comfy = _DroppingComfy()
    try:
        client = ComfyTargetClient(ComfyTarget(comfy.url, "attached"))
        with pytest.raises(TransportError) as lost:
            client.submit_prompt({"prompt": {"1": {"class_type": "Example", "inputs": {}}}})
        assert lost.value.acceptance_known is False
        assert lost.value.prompt_id is None

        # The one-prompt-per-attempt rule outlives a lost answer: nothing is sent again.
        with pytest.raises(TransportError, match="already attempted"):
            client.submit_prompt({"prompt": {"1": {"class_type": "Example", "inputs": {}}}})
        # And a prompt whose acceptance was never witnessed cannot be cancelled at all.
        with pytest.raises(ValueError, match="witnessed prompt acceptance"):
            client.cancel_prompt("guessed-prompt")
    finally:
        comfy.close()
    assert comfy.prompts == 1


# -- ComfyUI's refusal, after one pass through the full path ------------------


def test_comfyuis_refusal_is_typed_after_the_one_safe_pass_through_the_full_path():
    """Only a refusal that queued nothing may be submitted once more (SP-42).

    An outright refusal carries no prompt id, so one fresh attempt through the
    full path is safe. A partly valid graph carries one: its branches are stopped
    by identity and the prompt is never submitted again.
    """
    outright = SimpleNamespace(rejection={"error": {"type": "missing_node_type",
                                                    "extra_info": {"class_type": "AstridMissingNode"}}})
    assert _refused_before_queueing(outright) is True
    assert _accepted_prompt_id(outright) is None

    partly_valid = SimpleNamespace(rejection={"prompt_id": "ours", "node_errors": {"4": {
        "class_type": "CheckpointLoaderSimple",
        "errors": [{"type": "value_not_in_list",
                    "extra_info": {"input_name": "ckpt_name", "received_value": "flux-dev.safetensors"}}],
    }}})
    assert _refused_before_queueing(partly_valid) is False
    assert _accepted_prompt_id(partly_valid) == "ours"


# -- a refused job leaves nothing behind --------------------------------------


def test_a_refused_job_leaves_no_reusable_facts_for_the_next_job_with_its_key():
    """A job that failed prepared nothing: the next job with its key prepares again."""
    session = _session()
    key = session.key(workflow="wf-1", inputs={"prompt": "a kite"})
    # The job read the node list before it prepared, and the preparation failed.
    session.surface_for(key, lambda: {"AstridFixture": {}})

    def fails() -> PreparedFacts:
        raise ProductionEngineError("ComfyUI at http://127.0.0.1:8188: missing nodes: AstridMissingNode")

    with pytest.raises(ProductionEngineError):
        session.run(key, prepare=fails, execute=lambda _facts: ())

    full = FullPath()
    _, next_job = session.run(key, prepare=full.prepare, execute=lambda _facts: ("render.png",))
    assert next_job.lane == FULL_PATH, "a held node list is not a prepared job"
    assert full.prepares == 1
    assert session.surface_reuses == 0 and session.surface_reads == 1
    assert next_job.outputs == ("render.png",)

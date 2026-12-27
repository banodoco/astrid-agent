"""Structural object-info fingerprints keep runtime picker drift out of custody.

The same seam answers the workflow-scoped check: a job reads its own node
classes (whose pickers follow the model folders those classes load) instead of
the whole index, while dry run, readiness, listings and download planning keep
the full read.
"""
from copy import deepcopy
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import threading
import time
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest
from vibecomfy.workflow import VibeEdge, VibeNode, VibeOutput, VibeWorkflow, WorkflowSource

from astrid.core.generation.engine_contracts import EndpointHealthError
from astrid.core.generation.engine_endpoint import _probe_prepared_endpoint
from astrid.core.generation.engine_runner import _object_info_sha256, _sha
from astrid.core.generation.engine_runner_target import _health_facts
from astrid.packs.vibecomfy.local_server_engine import _live_preflight


FILE_PICKERS = [
    ("LoadImage", "image"),
    ("LoadImageMask", "image"),
    ("LoadVideo", "video"),
    ("LoadVideo", "file"),
    ("VHS_LoadVideo", "video"),
    ("VHS_LoadVideo", "file"),
]


def schema(class_type="LoadImage", input_name="image"):
    return {
        class_type: {
            "input": {"required": {
                input_name: [["old.png"], {"image_upload": True}],
                "mode": [["alpha", "red"]],
            }, "optional": {"steps": ["INT", {"min": 1, "max": 10}]}},
            "output": ["IMAGE"],
            "output_is_list": [False],
        }
    }


@pytest.mark.parametrize("class_type,input_name", FILE_PICKERS)
@pytest.mark.parametrize("requiredness", ["required", "optional"])
def test_file_picker_choices_change_without_changing_fingerprint(class_type, input_name, requiredness):
    original = schema(class_type, input_name)
    if requiredness == "optional":
        original[class_type]["input"]["optional"][input_name] = original[class_type]["input"]["required"].pop(input_name)
    snapshot = deepcopy(original)
    changed = deepcopy(original)
    changed[class_type]["input"][requiredness][input_name][0] = ["new.png", "other.png"]
    assert _object_info_sha256(original) == _object_info_sha256(changed)
    assert original == snapshot
    assert _health_facts({}, original, [class_type])["object_info_sha256"] == _health_facts({}, changed, [class_type])["object_info_sha256"]


@pytest.mark.parametrize("change", ["node", "input", "requiredness", "input_type", "output", "constraint", "semantic_choices", "model_choices", "picker_options"])
def test_meaningful_schema_changes_change_fingerprint(change):
    original = schema()
    original["UNETLoader"] = {"input": {"required": {"unet_name": [["one.safetensors"]]}}, "output": ["MODEL"]}
    changed = deepcopy(original)
    node = changed["LoadImage"]
    if change == "node":
        changed["AnotherNode"] = changed.pop("LoadImage")
    elif change == "input":
        node["input"]["required"]["renamed"] = node["input"]["required"].pop("image")
    elif change == "requiredness":
        node["input"]["optional"]["image"] = node["input"]["required"].pop("image")
    elif change == "input_type":
        node["input"]["required"]["image"][0] = "STRING"
    elif change == "output":
        node["output"][0] = "MASK"
    elif change == "constraint":
        node["input"]["optional"]["steps"][1]["max"] = 11
    elif change == "semantic_choices":
        node["input"]["required"]["mode"][0].append("blue")
    elif change == "model_choices":
        changed["UNETLoader"]["input"]["required"]["unet_name"][0].append("two.safetensors")
    else:
        node["input"]["required"]["image"][1]["image_upload"] = False
    if change in {"semantic_choices", "model_choices"}:
        assert _object_info_sha256(original) == _object_info_sha256(changed)
    else:
        assert _object_info_sha256(original) != _object_info_sha256(changed)


@pytest.mark.parametrize("spec", [None, [], "STRING", ["STRING"], [[1, 2]], [["file.png", 1]]])
def test_malformed_or_non_choice_specs_are_not_normalized(spec):
    value = schema()
    value["LoadImage"]["input"]["required"]["image"] = spec
    snapshot = deepcopy(value)
    expected = deepcopy(value)
    # The unrelated valid choice field is normalized; the malformed spec stays intact.
    expected["LoadImage"]["input"]["required"]["mode"][0] = []
    assert _object_info_sha256(value) == _sha(expected)
    assert value == snapshot


def test_prepared_endpoint_accepts_file_choice_drift_but_rejects_schema_drift(monkeypatch):
    from astrid.core.generation import engine_transport

    original = schema()
    current = deepcopy(original)
    current["LoadImage"]["input"]["required"]["image"][0] = ["new.png"]
    endpoint = SimpleNamespace(attestation=SimpleNamespace(pod_id="synthetic", object_info_sha256=_object_info_sha256(original)))
    recipe = SimpleNamespace(health=SimpleNamespace(required_nodes=["LoadImage"]))

    class Transport:
        def __init__(self, *args, **kwargs):
            pass

        def object_info(self, *, deadline):
            return current

        def close(self):
            pass

    monkeypatch.setattr(engine_transport, "EngineEndpointTransport", Transport)
    _probe_prepared_endpoint(endpoint, recipe, agent_port=1, deadline=time.monotonic() + 10)
    current["LoadImage"]["output"] = ["MASK"]
    with pytest.raises(EndpointHealthError):
        _probe_prepared_endpoint(endpoint, recipe, agent_port=1, deadline=time.monotonic() + 10)


# --- the workflow-scoped check: a job asks for its own classes, not the index ---

CHECKPOINT = "a.safetensors"


class StandInComfy:
    """A ComfyUI-shaped engine: one class per scoped read, pickers from its folders.

    ``checkpoints`` is the folder ``CheckpointLoaderSimple`` loads from, so the
    class's choices follow it exactly as the real engine regenerates them.
    """

    def __init__(self, checkpoints=(CHECKPOINT,)) -> None:
        self.checkpoints = list(checkpoints)
        self.reads: list[str] = []
        self.refuses_scoped = False
        self.answers_nothing_scoped = False
        engine = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                return

            def _send(self, payload, status=200):
                data = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                path = urlsplit(self.path).path
                engine.reads.append(path)
                if path == "/object_info":
                    self._send(engine.index())
                elif path.startswith("/object_info/"):
                    if engine.refuses_scoped:
                        self._send({"error": "not found"}, 404)
                        return
                    name = path.removeprefix("/object_info/")
                    row = None if engine.answers_nothing_scoped else engine.index().get(name)
                    self._send({name: row} if row is not None else {})
                elif path == "/system_stats":
                    self._send({"system": {"comfyui_version": "0.26.0"}, "devices": []})
                elif path == "/queue":
                    self._send({"queue_running": [], "queue_pending": []})
                else:
                    self._send({}, 404)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def index(self) -> dict:
        return {
            "CheckpointLoaderSimple": {
                "input": {"required": {"ckpt_name": [list(self.checkpoints)]}},
                "output": ["MODEL"], "output_name": ["MODEL"],
            },
            "TestOutput": {
                "input": {"required": {"model": ["MODEL"], "count": ["INT"], "style": [["normal"]]}},
                "output": [], "output_node": True,
            },
            # Only a full index read reports a class this workflow never runs.
            "UnusedLoader": {"input": {"required": {"unet_name": [["unused.safetensors"]]}},
                             "output": ["MODEL"], "output_name": ["MODEL"]},
        }

    def start(self):
        self.thread.start()
        return self

    def stop(self):
        self.server.shutdown()
        self.server.server_close()


def _job(checkpoint: str = CHECKPOINT):
    """The bundle one job runs: a loader feeding one output node."""
    workflow = VibeWorkflow("scoped-test", WorkflowSource("scoped-test"))
    workflow.nodes["1"] = VibeNode("1", "CheckpointLoaderSimple", inputs={"ckpt_name": checkpoint})
    workflow.nodes["2"] = VibeNode("2", "TestOutput", inputs={"count": 1, "style": "normal"})
    workflow.edges.append(VibeEdge("1", "0", "2", "model"))
    workflow.outputs.append(VibeOutput("2", "TestOutput"))
    return SimpleNamespace(workflow=workflow)


def _preflight(engine, tmp_path, checkpoint: str = CHECKPOINT):
    return _live_preflight(_job(checkpoint), None, engine.url, tmp_path)


def test_a_warm_job_asks_for_its_own_node_classes_and_reuses_that_answer(tmp_path):
    engine = StandInComfy().start()
    try:
        provider = _preflight(engine, tmp_path)
        assert engine.reads == ["/object_info/CheckpointLoaderSimple", "/object_info/TestOutput"]
        provider.refresh()  # the job's own final reconciliation read
        assert engine.reads == ["/object_info/CheckpointLoaderSimple", "/object_info/TestOutput"]
    finally:
        engine.stop()


def test_a_model_added_or_removed_between_jobs_is_seen(tmp_path):
    engine = StandInComfy().start()
    try:
        assert _preflight(engine, tmp_path).get_schema("CheckpointLoaderSimple").inputs["ckpt_name"].choices == [CHECKPOINT]
        engine.checkpoints.append("b.safetensors")
        added = _preflight(engine, tmp_path)
        assert added.get_schema("CheckpointLoaderSimple").inputs["ckpt_name"].choices == [CHECKPOINT, "b.safetensors"]
        engine.checkpoints.remove(CHECKPOINT)
        with pytest.raises(Exception, match="missing models: a.safetensors"):
            _preflight(engine, tmp_path)
    finally:
        engine.stop()


def test_the_full_index_still_answers_readiness_and_listings(tmp_path):
    from astrid.core.generation.backends.comfy_target import ComfyTarget, ComfyTargetClient

    engine = StandInComfy().start()
    try:
        observed = ComfyTargetClient(ComfyTarget(engine.url, "attached")).object_info()
        assert engine.reads == ["/object_info"]
        assert sorted(observed) == ["CheckpointLoaderSimple", "TestOutput", "UnusedLoader"]
    finally:
        engine.stop()


def test_a_target_that_refuses_the_scoped_read_still_runs_the_job(tmp_path):
    engine = StandInComfy().start()
    engine.refuses_scoped = True
    try:
        provider = _preflight(engine, tmp_path)
        assert engine.reads.count("/object_info") == 1
        assert provider.get_schema("UnusedLoader") is not None
    finally:
        engine.stop()


def test_a_target_that_answers_nothing_scoped_still_runs_the_job(tmp_path):
    # A 200 with no class is not an answer about this workflow: a false refusal
    # would be worse than the read this check replaces.
    engine = StandInComfy().start()
    engine.answers_nothing_scoped = True
    try:
        provider = _preflight(engine, tmp_path)
        assert engine.reads.count("/object_info") == 1
        assert provider.get_schema("CheckpointLoaderSimple").inputs["ckpt_name"].choices == [CHECKPOINT]
    finally:
        engine.stop()


def test_a_class_with_no_scoped_address_keeps_the_full_read(tmp_path):
    from astrid.core.generation.backends.comfy_schema import WorkflowSchemaCapture
    from astrid.core.generation.backends.comfy_target import ComfyTarget, ComfyTargetClient

    engine = StandInComfy().start()
    try:
        client = ComfyTargetClient(ComfyTarget(engine.url, "attached"))
        capture = WorkflowSchemaCapture(client, SimpleNamespace(
            runtime_nodes=lambda: {"1": SimpleNamespace(class_type="Authored Label")}))
        assert "UnusedLoader" in capture()
        assert engine.reads == ["/object_info"]
    finally:
        engine.stop()

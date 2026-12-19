"""Offline tests for ``astrid generate inspect`` and ``astrid generate import``.

Every fixture is written to ``tmp_path`` and read back through the same
``inspect_run`` service the CLI calls; no machine, model or Runtime is touched.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from astrid.core.generation import cli, inspect_run
from astrid.core.generation.inspect_run import InspectError

COMMIT = "361624fb406b63eb6694442eac6c895fc1533a70"
UNKNOWN_CLASS = "H3MotionContext"


def _graph() -> dict:
    """A realistic H3 graph: one connected guide, one dead guide, one unbound reference."""
    return {
        "1": {"class_type": "CheckpointLoaderSimple", "inputs": {"ckpt_name": "h3.safetensors"}},
        "2": {"class_type": "MiniMaxH3ReferenceToVideo",
              "inputs": {"prompt": "a dancer turns", "ref_images.ref_image_0": ["10", 0]}},
        "3": {"class_type": "MiniMaxH3FunControlNetApply",
              "inputs": {"strength": 0.8, "start_percent": 0.0, "end_percent": 0.5,
                         "control_video": ["11", 0], "model": ["1", 0]}},
        "4": {"class_type": "KSampler",
              "inputs": {"seed": 7, "steps": 24, "cfg": 6.5, "denoise": 1.0, "sampler_name": "euler",
                         "model": ["3", 0], "positive": ["2", 0], "negative": ["6", 0],
                         "latent_image": ["7", 0]}},
        "5": {"class_type": "MiniMaxH3FunControlNetApply",
              "inputs": {"strength": 0.0, "control_video": ["12", 0], "model": ["1", 0]}},
        "6": {"class_type": "CLIPTextEncode", "inputs": {"text": "blurry", "clip": ["1", 1]}},
        "7": {"class_type": "EmptyLatentImage", "inputs": {"width": 832, "height": 480, "batch_size": 1}},
        "8": {"class_type": "VAEDecode", "inputs": {"samples": ["4", 0], "vae": ["1", 2]}},
        "9": {"class_type": "SaveImage", "inputs": {"images": ["8", 0], "filename_prefix": "out"}},
        "10": {"class_type": "LoadImage", "inputs": {"image": "ref.png"}},
        "11": {"class_type": "LoadVideo", "inputs": {"video": "drive.mp4"}},
        "12": {"class_type": "LoadVideo", "inputs": {"video": "unused.mp4"}},
    }


def _result_payload() -> dict:
    """A ``managed-generation-result.v1`` document carrying the graph in its producer evidence."""
    return {
        "schema_version": 1,
        "kind": "managed-generation-result.v1",
        "task_id": "task-abc",
        "attempt_id": "attempt-1",
        "producer_run_id": "run-1",
        "created": "2026-01-01T00:00:00+00:00",
        "inputs": {},
        "warnings": [],
        "outputs": [
            {"producer_output_id": "vibecomfy:video:0", "output_port": "video", "ordinal": 0,
             "path": "outputs/0000-out.mp4", "media_type": "video/mp4", "bytes": 1234,
             "sha256": "a" * 64},
        ],
        "outcomes": {
            "execution": {"status": "succeeded"},
            "retrieval": {"status": "succeeded"},
            "verification": {"status": "succeeded"},
            "publication": {"status": "not_started"},
        },
        "evidence": {
            "producer": {
                "prompt_history": {"prompt_id": "pid-123", "queued": True, "history": {"a": 1}},
                "attempt": {"path": "attempt.json",
                            "record": {"compiled_prompt": _graph(),
                                       "comfy_commit": "deadbeef" * 5}},
                "metadata": {"path": "metadata.json", "record": {"completion_status": "success"}},
                "runtime": {"terminal": {"completion_status": "success"}},
            },
            "transport": {},
        },
    }


def _write_result(directory: Path, *, name: str = "result-abc.json") -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    path.write_text(json.dumps(_result_payload()), encoding="utf-8")
    return path


def _api_source() -> dict:
    """A minimal raw API graph plus one class the offline schema cannot resolve."""
    return {
        "1": {"class_type": "CheckpointLoaderSimple", "inputs": {"ckpt_name": "m.safetensors"}},
        "2": {"class_type": "CLIPTextEncode", "inputs": {"text": "a cat", "clip": ["1", 1]}},
        "3": {"class_type": "EmptyLatentImage",
              "inputs": {"width": 512, "height": 512, "batch_size": 1}},
        "4": {"class_type": "KSampler",
              "inputs": {"seed": 1, "steps": 8, "cfg": 7.0, "denoise": 1.0, "sampler_name": "euler",
                         "model": ["1", 0], "positive": ["2", 0], "negative": ["2", 0],
                         "latent_image": ["3", 0]}},
        "5": {"class_type": "VAEDecode", "inputs": {"samples": ["4", 0], "vae": ["1", 2]}},
        "6": {"class_type": "SaveImage", "inputs": {"images": ["5", 0], "filename_prefix": "out"}},
        "7": {"class_type": UNKNOWN_CLASS, "inputs": {"model": ["1", 0]}},
    }


def _write_api(directory: Path, name: str = "My Workflow (1).json") -> Path:
    path = directory / name
    path.write_text(json.dumps(_api_source()), encoding="utf-8")
    return path


def _by_id(rows, node_id):
    return next(row for row in rows if row["node_id"] == node_id)


# ---------------------------------------------------------------------------
# inspect
# ---------------------------------------------------------------------------


def test_inspect_reports_warnings_first_and_locates_by_path(tmp_path):
    path = _write_result(tmp_path / "attempts" / "task-abc" / "attempt-1")
    payload = inspect_run.inspect_attempt(str(path))

    assert list(payload)[0] == "warnings"  # the judgement is always first
    assert payload["ok"] is True and payload["resolved_from"] == "path"
    assert payload["task_id"] == "task-abc" and payload["attempt_id"] == "attempt-1"
    assert payload["status"] == "succeeded"
    assert payload["prompt_id"] == "pid-123"
    assert payload["comfy_commit"] == "deadbeef" * 5
    # --compiled-prompt was not requested, so the 165 KB graph is never dumped.
    assert "compiled_prompt" not in payload
    assert [row["output_port"] for row in payload["outputs"]] == ["video"]


def test_inspect_flags_an_unbound_h3_reference(tmp_path):
    path = _write_result(tmp_path)
    payload = inspect_run.inspect_attempt(str(path))
    assert any(w.startswith("h3_reference_unbound: node 2") for w in payload["warnings"])


def test_inspect_connected_and_disconnected_guides(tmp_path):
    path = _write_result(tmp_path)
    guides = inspect_run.inspect_attempt(str(path))["guides"]

    connected = _by_id(guides, "3")
    assert connected["class_type"] == "MiniMaxH3FunControlNetApply"
    assert connected["strength"] == 0.8 and connected["start_percent"] == 0.0
    assert connected["source_input"] == "control_video" and connected["source_node"] == "11"
    assert connected["reaches_sampler"] is True
    assert connected["path_to_sampler"] == ["3", "4"]

    disconnected = _by_id(guides, "5")
    assert disconnected["reaches_sampler"] is False and disconnected["path_to_sampler"] == []

    warnings = inspect_run.inspect_attempt(str(path))["warnings"]
    assert any(w.startswith("guide_unreached: node 5") for w in warnings)
    assert any(w.startswith("guide_zero_strength: node 5") for w in warnings)
    assert not any(w.startswith("guide_unreached: node 3") for w in warnings)


def test_inspect_reports_samplers_and_models(tmp_path):
    path = _write_result(tmp_path)
    payload = inspect_run.inspect_attempt(str(path))
    sampler = _by_id(payload["samplers"], "4")
    assert sampler["seed"] == 7 and sampler["steps"] == 24 and sampler["cfg"] == 6.5
    assert sampler["sampler_name"] == "euler" and sampler["latent_from"] == "7"
    assert [row["node_id"] for row in payload["models"]] == ["1"]
    assert payload["models"][0]["name"] == "h3.safetensors"


def test_inspect_nodes_filter_returns_only_matches(tmp_path):
    path = _write_result(tmp_path)
    payload = inspect_run.inspect_attempt(str(path), nodes="funcontrolnet")
    assert {row["node_id"] for row in payload["nodes"]} == {"3", "5"}
    assert all("inputs" in row for row in payload["nodes"])
    assert "compiled_prompt" not in payload  # filtered mode never dumps the whole graph

    exact = inspect_run.inspect_attempt(str(path), nodes="4")
    assert [row["node_id"] for row in exact["nodes"]] == ["4"]


def test_inspect_compiled_prompt_is_opt_in(tmp_path):
    path = _write_result(tmp_path)
    payload = inspect_run.inspect_attempt(str(path), compiled_prompt=True)
    assert set(payload["compiled_prompt"]) == set(_graph())
    assert payload["compiled_prompt_source"] == "result"


def test_inspect_trace_and_output_verification(tmp_path):
    path = _write_result(tmp_path)
    payload = inspect_run.inspect_attempt(str(path), trace=True, outputs=True)
    assert payload["trace"]["history_keys"] == ["history", "prompt_id", "queued"]
    assert payload["trace"]["completion_status"] == "succeeded"
    assert payload["trace"]["error"] is None and payload["trace"]["node_errors"] == []
    assert payload["outputs"][0]["present"] is False  # the artifact bytes are not on disk here


def test_inspect_reads_a_sibling_evidence_source(tmp_path):
    directory = tmp_path / "attempts" / "task-x"
    directory.mkdir(parents=True)
    (directory / "evidence-source-source.json").write_text(json.dumps(_graph()), encoding="utf-8")
    payload_doc = _result_payload()
    del payload_doc["evidence"]["producer"]["attempt"]["record"]["compiled_prompt"]
    (directory / "result-x.json").write_text(json.dumps(payload_doc), encoding="utf-8")

    payload = inspect_run.inspect_attempt(str(directory / "result-x.json"))
    assert payload["compiled_prompt_source"].endswith("evidence-source-source.json")
    assert _by_id(payload["guides"], "3")["reaches_sampler"] is True


def test_inspect_discovers_latest_and_by_task_id(tmp_path):
    root = tmp_path / "data"
    older = _write_result(root / "attempts" / "task-old" / "attempt-1", name="result-old.json")
    newer = _write_result(root / "attempts" / "task-new" / "attempt-1", name="result-new.json")
    assert newer.stat().st_mtime >= older.stat().st_mtime

    latest = inspect_run.inspect_attempt(root=root)
    assert latest["resolved_from"] == "latest" and Path(latest["source"]) == newer

    by_task = inspect_run.inspect_attempt("task-new", root=root)
    assert by_task["resolved_from"] == "task" and Path(by_task["source"]) == newer


def _unavailable_runtime(**_kwargs):
    """A launcher that is not running: the readback must become guidance, not a traceback."""
    raise RuntimeError("runtime is down")


def test_inspect_unknown_target_is_an_error(tmp_path, monkeypatch):
    """An id nothing holds is refused after Runtime, not Runtime's storage, was asked."""
    monkeypatch.setenv("ASTRID_RUNTIME_DATA_ROOT", str(tmp_path / "empty"))
    with pytest.raises(InspectError, match="Runtime must be reachable to inspect a settled run"):
        inspect_run.inspect_attempt("nonesuch", client_factory=_unavailable_runtime)


def test_inspect_cli_reports_errors_and_json(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("ASTRID_RUNTIME_DATA_ROOT", str(tmp_path / "empty"))
    assert cli.main(["inspect", "nonesuch", "--json"]) == 1
    captured = capsys.readouterr()
    assert json.loads(captured.out)["ok"] is False
    assert "must be reachable" in captured.err


def test_inspect_refuses_an_unusable_data_root(monkeypatch, capsys):
    monkeypatch.setenv("ASTRID_RUNTIME_DATA_ROOT", "relative/path")
    assert cli.main(["inspect", "--json"]) == 1
    captured = capsys.readouterr()
    assert json.loads(captured.out)["ok"] is False
    assert "must be an absolute path" in captured.err


def test_inspect_cli_prints_json_envelope(tmp_path, monkeypatch, capsys):
    path = _write_result(tmp_path / "data" / "attempts" / "task-abc")
    monkeypatch.setenv("ASTRID_RUNTIME_DATA_ROOT", str(tmp_path / "data"))
    assert cli.main(["inspect", str(path), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert list(payload)[0] == "warnings"  # the JSON envelope keeps warnings first
    assert payload["warnings"] and payload["task_id"] == "task-abc"


# ---------------------------------------------------------------------------
# inspect of a settled run — through the Runtime client, never its storage
# ---------------------------------------------------------------------------

MANIFEST_OBJECT = "sha256:" + "c" * 64


class _FakeTasks:
    def __init__(self, task, listed):
        self._task, self._listed = task, listed
        self.calls = []

    def show(self, task_id):
        self.calls.append(("get_task", task_id))
        return self._task

    def list_managed_outputs(self, task_id):
        self.calls.append(("list_managed_outputs", task_id))
        return self._listed


class _FakeRuntimeClient:
    """The public client surface the readback uses, and nothing else."""

    def __init__(self, *, task=None, listed=None, objects=None, error=None):
        self.tasks = _FakeTasks(task, listed)
        self._objects = objects or {}
        self.error = error
        self._remote = SimpleNamespace(_transport=SimpleNamespace(get_object=self._get_object))

    def _get_object(self, object_id):
        return self._objects[object_id]

    def __enter__(self):
        if self.error is not None:
            raise self.error
        return self

    def __exit__(self, *exc_info):
        return None


def _runtime_factory(client):
    def factory(**_kwargs):
        return client
    return factory


def _success(data):
    from astrid.sdk.contracts import DomainResult

    return DomainResult.success(data)


def _settled_task(outputs):
    return _success({"task": {"id": "task-abc", "status": "succeeded",
                              "result": {"outputs": list(outputs)}}})


def test_inspect_reads_a_settled_run_through_the_runtime_client(tmp_path, monkeypatch):
    """A settled run's attempt directory is gone, so its durable manifest is read back."""
    monkeypatch.setenv("ASTRID_RUNTIME_DATA_ROOT", str(tmp_path / "empty"))
    reference = inspect_run.inspect_attempt(str(_write_result(tmp_path / "local")))
    client = _FakeRuntimeClient(
        task=_settled_task([{"output_port": "result_manifest", "object_id": MANIFEST_OBJECT}]),
        objects={MANIFEST_OBJECT: json.dumps(_result_payload()).encode("utf-8")},
    )

    payload = inspect_run.inspect_attempt("task-abc", outputs=True,
                                          client_factory=_runtime_factory(client))

    assert payload["resolved_from"] == "runtime"
    assert payload["source"] == "runtime://task-abc/result_manifest"
    # The durable envelope is analysed exactly as the local one is.
    for key in ("warnings", "guides", "samplers", "models", "status", "prompt_id",
                "comfy_commit", "task_id", "attempt_id"):
        assert payload[key] == reference[key]
    # No local custody root exists, so presence is unknown rather than absent.
    assert payload["outputs"][0]["present"] is None
    assert client.tasks.calls == [("get_task", "task-abc")]


def test_inspect_finds_the_manifest_through_runtime_associations(tmp_path, monkeypatch):
    """A task readback that omits the manifest is completed by the Runtime association list."""
    monkeypatch.setenv("ASTRID_RUNTIME_DATA_ROOT", str(tmp_path / "empty"))
    client = _FakeRuntimeClient(
        task=_settled_task([]),
        listed=_success([{"output_port": "result_manifest", "object_id": MANIFEST_OBJECT}]),
        objects={MANIFEST_OBJECT: json.dumps(_result_payload()).encode("utf-8")},
    )
    payload = inspect_run.inspect_attempt("task-abc", client_factory=_runtime_factory(client))
    assert payload["resolved_from"] == "runtime" and payload["task_id"] == "task-abc"
    assert [call[0] for call in client.tasks.calls] == ["get_task", "list_managed_outputs"]


def test_inspect_explains_that_runtime_must_be_reachable(tmp_path, monkeypatch):
    """An unreachable Runtime is guidance about settlement, never a bare traceback."""
    monkeypatch.setenv("ASTRID_RUNTIME_DATA_ROOT", str(tmp_path / "empty"))
    with pytest.raises(InspectError, match="attempt directory is removed") as caught:
        inspect_run.inspect_attempt("task-abc", client_factory=_unavailable_runtime)
    assert "Runtime must be reachable to inspect a settled run" in str(caught.value)


def test_inspect_does_not_consult_runtime_for_a_local_directory(tmp_path, monkeypatch):
    """A local path with no evidence keeps its own refusal; Runtime is not a fallback for paths."""
    monkeypatch.setenv("ASTRID_RUNTIME_DATA_ROOT", str(tmp_path / "empty"))
    empty = tmp_path / "attempt-dir"
    empty.mkdir()
    with pytest.raises(InspectError, match="no result, attempt.json or failure receipt") as caught:
        inspect_run.inspect_attempt(str(empty))
    assert "settled runs remove local attempt directories" in str(caught.value)
    assert "pass a task ID against a reachable Runtime to inspect a settled run" in str(caught.value)


def test_inspect_cli_names_the_settled_run_hint_for_an_empty_path(tmp_path, monkeypatch, capsys):
    """A cold-start agent reading the CLI error learns the directory is gone, not that the path is wrong."""
    monkeypatch.setenv("ASTRID_RUNTIME_DATA_ROOT", str(tmp_path / "empty"))
    empty = tmp_path / "attempt-dir"
    empty.mkdir()

    assert cli.main(["inspect", str(empty)]) == 1

    err = capsys.readouterr().err
    assert "no result, attempt.json or failure receipt" in err
    assert "pass a task ID against a reachable Runtime to inspect a settled run" in err


def test_inspect_cli_uses_one_path_spelling_in_both_streams(tmp_path, monkeypatch, capsys):
    path = _write_result(tmp_path / "data" / "attempts" / "task-abc")
    monkeypatch.setenv("ASTRID_RUNTIME_DATA_ROOT", str(tmp_path / "data"))
    assert cli.main(["inspect", str(path), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert cli.main(["inspect", str(path)]) == 0
    assert payload["source"] in capsys.readouterr().out


def test_the_cli_redacts_a_home_path_for_both_streams():
    """Neither stream discloses this machine's own paths, and both print the same string."""
    from astrid.core.generation import cli as generation_cli

    evidence = str(Path.home() / "data" / "attempts" / "task-abc" / "result-abc.json")
    payload = generation_cli._redacted_paths({"source": evidence}, ("source",))
    assert payload["source"].endswith("/data/attempts/task-abc/result-abc.json")
    assert str(Path.home()) not in payload["source"]
    assert Path.home().name.lower() not in payload["source"].lower()
    assert evidence not in payload["source"]


# ---------------------------------------------------------------------------
# import
# ---------------------------------------------------------------------------


def test_import_writes_bundle_and_recheck_argv(tmp_path, monkeypatch, capsys):
    source = _write_api(tmp_path)
    out = tmp_path / "bundle"
    url = f"https://github.com/example/ComfyUI-H3-Motion-MultiRef@{COMMIT}"
    assert cli.main(["import", str(source), "--out", str(out), "--json", "--add", url]) == 0
    payload = json.loads(capsys.readouterr().out)

    assert payload["ok"] is True
    assert payload["workflow_id"] == "my-workflow-1"  # slug derived from FILE.stem
    assert Path(payload["bundle_dir"]) == out
    assert {path.name for path in out.iterdir()} == {"workflow.py", "workflow.vibe.json", "source.json"}
    assert payload["workflow_path"] == str(out / "workflow.py")
    assert "prompt" in payload["inputs"] and "steps" in payload["inputs"]
    # The --add pin declares the class the offline schema could not resolve.
    assert payload["missing_classes"] == []
    assert payload["pins_recorded"] == [{"repo": "https://github.com/example/ComfyUI-H3-Motion-MultiRef",
                                         "commit": COMMIT, "classes": [UNKNOWN_CLASS]}]
    assert payload["then_argv"] == ["astrid", "generate", "workflow", str(out / "workflow.py"),
                                    "--placement", "modal", "--dry-run", "--json"]

    # A single unambiguous --add claims the classes the offline schema could not resolve.
    from vibecomfy.security.provenance import Provenance
    from vibecomfy.workflow_bundle import load_bundle

    bundle = load_bundle(out / "workflow.py", trust=Provenance.USER_CONFIRMED)
    refs = list(bundle.workflow.requirements.custom_node_refs)
    assert len(refs) == 1 and refs[0]["commit"] == COMMIT
    assert refs[0]["url"] == "https://github.com/example/ComfyUI-H3-Motion-MultiRef"
    assert refs[0]["classes"] == [UNKNOWN_CLASS]


def test_import_defaults_out_and_refuses_overwrite_without_replace(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    source = _write_api(tmp_path)
    first = inspect_run.import_workflow_file(source)
    assert Path(first["bundle_dir"]).resolve() == (tmp_path / "workflows" / "my-workflow-1").resolve()
    assert (Path(first["bundle_dir"]) / "workflow.py").is_file()

    with pytest.raises(InspectError, match="--replace"):
        inspect_run.import_workflow_file(source)

    replaced = inspect_run.import_workflow_file(source, replace=True)
    assert replaced["ok"] is True and replaced["workflow_id"] == "my-workflow-1"


def test_import_reports_the_pin_it_recorded_and_calls_nothing_installed(tmp_path, monkeypatch, capsys):
    """A shown pin is visibly recorded, and a pin is provenance rather than installation."""
    source = _write_api(tmp_path)
    url = f"https://github.com/example/ComfyUI-H3-Motion-MultiRef@{COMMIT}"
    assert cli.main(["import", str(source), "--out", str(tmp_path / "bundle"),
                     "--json", "--add", url]) == 0
    payload = json.loads(capsys.readouterr().out)

    assert payload["pins_recorded"] == [{"repo": url.rsplit("@", 1)[0], "commit": COMMIT,
                                         "classes": [UNKNOWN_CLASS]}]
    assert payload["required_inputs"] == []
    assert payload["readiness"]["run_readiness"] == "not_assessed"


def test_import_without_a_pin_still_reports_the_class_it_cannot_resolve(tmp_path, monkeypatch, capsys):
    source = _write_api(tmp_path)
    assert cli.main(["import", str(source), "--out", str(tmp_path / "bundle"),
                     "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["pins_recorded"] == []
    assert payload["missing_classes"] == [UNKNOWN_CLASS]


def test_import_offers_the_shape_of_a_recheck_that_cannot_run_yet(tmp_path, monkeypatch, capsys):
    """A required input makes the recheck uncallable, so it is offered as a template."""
    source = tmp_path / "needs-input.json"
    source.write_text(json.dumps({
        "1": {"class_type": "CheckpointLoaderSimple", "inputs": {"ckpt_name": "m.safetensors"}},
        "2": {"class_type": "LoadImage", "inputs": {"image": "in.png"}},
        "3": {"class_type": "SaveImage", "inputs": {"images": ["2", 0], "filename_prefix": "out"}},
    }), encoding="utf-8")
    out = tmp_path / "bundle"
    assert cli.main(["import", str(source), "--out", str(out), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)

    assert payload["required_inputs"] == ["image"]
    assert "then_argv" not in payload
    assert payload["template_argv"] == ["astrid", "generate", "workflow", str(out / "workflow.py"),
                                        "--placement", "modal", "--dry-run", "--json"]
    assert "--input image=<path>" in payload["next_step"]
    assert payload["next_step"].endswith("--dry-run --json")


def test_import_summary_names_the_pins_and_the_required_inputs(tmp_path, monkeypatch, capsys):
    source = _write_api(tmp_path)
    url = f"https://github.com/example/ComfyUI-H3-Motion-MultiRef@{COMMIT}"
    assert cli.main(["import", str(source), "--out", str(tmp_path / "bundle"),
                     "--add", url]) == 0
    summary = capsys.readouterr().out
    assert f"Pinned: {url.rsplit('@', 1)[0]}@{COMMIT} ({UNKNOWN_CLASS})" in summary
    assert "Missing classes: none" in summary


@pytest.mark.parametrize("bad", [
    "https://github.com/example/repo",                 # no @commit
    "https://github.com/example/repo@short",           # too short
    "https://github.com/example/repo@" + "z" * 40,     # not hex
])
def test_add_requires_a_full_commit(bad):
    with pytest.raises(InspectError, match=r"expected 40-char git commit after @"):
        inspect_run.parse_add_spec(bad)


def test_add_parses_url_commit_and_optional_classes():
    spec = inspect_run.parse_add_spec(f"https://github.com/a/ComfyUI-Thing.git@{COMMIT.upper()}:B,A")
    assert spec == {"slug": "ComfyUI-Thing", "source": "git",
                    "url": "https://github.com/a/ComfyUI-Thing.git", "commit": COMMIT.lower(),
                    "entry_add": True, "classes": ["B", "A"]}


def test_import_cli_rejects_a_bad_add_without_importing(tmp_path, capsys):
    source = _write_api(tmp_path)
    assert cli.main(["import", str(source), "--json",
                     "--add", "https://github.com/a/b@nope"]) == 1
    captured = capsys.readouterr()
    assert json.loads(captured.out)["ok"] is False
    assert "expected 40-char git commit after @" in captured.err


def test_import_missing_file_is_an_error(tmp_path):
    with pytest.raises(InspectError, match="no such workflow file"):
        inspect_run.import_workflow_file(tmp_path / "absent.json")

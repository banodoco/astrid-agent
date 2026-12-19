"""Offline tests for ``astrid generate inspect`` and ``astrid generate import``.

Every fixture is written to ``tmp_path`` and read back through the same
``inspect_run`` service the CLI calls; no machine, model or Runtime is touched.
"""

from __future__ import annotations

import json
from pathlib import Path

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


def test_inspect_unknown_target_is_an_error(tmp_path):
    with pytest.raises(InspectError, match="no generation result"):
        inspect_run.inspect_attempt("nonesuch", root=tmp_path)


def test_inspect_cli_reports_errors_and_json(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("ASTRID_RUNTIME_DATA_ROOT", str(tmp_path / "empty"))
    assert cli.main(["inspect", "nonesuch", "--json"]) == 1
    captured = capsys.readouterr()
    assert json.loads(captured.out)["ok"] is False
    assert "no generation result" in captured.err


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
    assert payload["missing_classes"] == [UNKNOWN_CLASS]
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

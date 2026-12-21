"""Proof node ``test_job_runs_h3_build_and_after_outputs_once_each`` (Plan 32 T6b-3, T4i's h3 half).

The pod-side job file for entry ``h3`` goes through ``local_job.run_job``: build runs once (CPU), the run
action's ``after_outputs`` seam runs the hook once on the generated output, and what is sealed is the
composed and verified candidate, not the raw output. Only the ComfyUI submit and the owned engine's
preparation (47e77a513: a pod run prepares the installed engine under custody first) are stood in for.
"""
import contextlib
import hashlib
import importlib
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from astrid.core.generation import entries, managed_preparation
from astrid.core.generation.local_job import run_job
from tests.helpers.steerable_motion import import_module

REQUEST = Path(__file__).resolve().parents[2] / "fixtures" / "h3_cpu" / "request.v2.json"


def _video(path, seconds, frames=None):
    # Bound both inputs: FFmpeg 8 can drain buffered frames from an unlimited
    # color source past the sine's end despite -shortest (504e59244).
    command = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i", f"color=c=blue:s=1024x576:r=24:duration={seconds}",
               "-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}"]
    if frames:
        command += ["-frames:v", str(frames)]
    subprocess.run([*command, "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(path)],
                   check=True, timeout=120)
    return path


def _check_seed_override(job_dir: Path, kwargs: dict, source_sha256: str) -> None:
    """The legacy seed override rewrites the compiled bundle after the compiler sealed it.

    The resolved seed must reach the graph, the bindings, the effective settings and the
    managed archive manifest together; the workflow and archive digests are recomputed from
    the retained bytes; media bytes and source lineage stay exactly as compiled.
    """
    from astrid.packs.vibecomfy.asset_manifest import read_archive

    retained = json.loads((job_dir / "h3" / "retained-compilation" / "compilation.json").read_text())
    assert retained["workflow_inputs"]["seed"] == 987
    assert retained["effective_settings"]["seed"] == 987
    if "effective_configuration" in retained:
        assert retained["effective_configuration"]["sampling"]["seed"] == 987
    assert retained["local_admission"]["native_bindings"] == {"seed": 987}
    for name, member in retained["workflow"].items():
        assert hashlib.sha256(Path(member["path"]).read_bytes()).hexdigest() == member["sha256"], name
    managed = retained["managed_assets"]
    assert hashlib.sha256(Path(managed["path"]).read_bytes()).hexdigest() == managed["sha256"]
    archive = read_archive(managed["path"])
    assert archive.manifest["workflow_inputs"]["seed"] == 987
    assert archive.manifest == managed["manifest"]
    # The archive the engine receives is the job's own, built from the same members.
    sent = read_archive(kwargs["managed_assets"])
    sent_media = {row["binding"]: row["sha256"] for row in sent.manifest["assets"]}
    kept_media = {row["binding"]: row["sha256"] for row in archive.manifest["assets"]}
    assert sent_media == kept_media
    assert sent_media["source_video"].removeprefix("sha256:") == source_sha256
    lineage = {row["binding"]: row.get("lineage") for row in archive.manifest["assets"]}
    assert lineage["source_video"] is not None


@pytest.mark.timeout(900)
@pytest.mark.parametrize("prepared", [False, True], ids=["public-job", "controller-prepared-job"])
def test_job_runs_h3_build_and_after_outputs_once_each(tmp_path, monkeypatch, prepared, steerable_motion_host):
    action = importlib.import_module("astrid.packs.vibecomfy.actions.run.run")
    source = _video(tmp_path / "source.mp4", 3)
    request = json.loads(REQUEST.read_text())
    del request["continuation"]
    request["media"][0]["asset"]["id"] = "source"
    source_id = "source"
    request_path = tmp_path / "controller-request.json"
    request_path.write_text(json.dumps(request), encoding="utf-8")
    prepare_request = import_module(steerable_motion_host, "generation.prepare").prepare_request
    normalize_request = import_module(steerable_motion_host, "generation.request").normalize_request

    normalized_request = normalize_request(request)
    controller_preparation = prepare_request(
        normalized_request, asset_map={source_id: str(source)}, out_dir=tmp_path / "controller-build",
    )
    prepared_source = Path(controller_preparation["assets"][0]["path"])
    prepared_sha256 = controller_preparation["source_conform"]["output"]["sha256"]
    handoff = {
        "version": 2,
        "contribution_snapshot": controller_preparation["job"]["contribution_snapshot"],
        "request_digest": normalized_request.digest,
        "asset": source_id,
        "managed_source": {
            "digest": "sha256:" + prepared_sha256,
            "sha256": prepared_sha256,
            "bytes": prepared_source.stat().st_size,
            "filename": prepared_source.name,
        },
        "conform": controller_preparation["source_conform"],
    }
    handoff_path = tmp_path / "prepared-source.json"
    handoff_path.write_text(json.dumps(handoff), encoding="utf-8")
    asset_map = {source_id: str(prepared_source), "__astrid_h3_prepared__": str(handoff_path)}
    execution = {"python": str(entries.bundle_path(entries.find_entry("h3")))}
    if prepared:
        execution["source_video"] = str(prepared_source)
    job = tmp_path / "job.json"
    worker_inputs = {"request": str(request_path), "asset_map": asset_map}
    if not prepared:
        worker_inputs["source_video"] = str(prepared_source)
    payload = {"schema": "astrid.machine-job.v1", "entry": "h3", "mode": "v2v", "align": "check",
               "inputs": worker_inputs}
    if prepared:
        payload.update(execution=execution, bindings={"seed": 987})
    job.write_text(json.dumps(payload))

    builds, hooks = [], []
    real_build = entries.build_entry
    monkeypatch.setattr(entries, "build_entry", lambda *a, **k: builds.append(1) or real_build(*a, **k))
    monkeypatch.setattr("astrid.core.generation.preflight.require_generation_target_readiness", lambda *a: None)
    monkeypatch.setattr(entries, "target_schema", lambda *a, **k: None)
    sealed = {}
    generated = _video(tmp_path / "generated.mp4", 4.5)

    def settle(workflow, out, **kwargs):
        """The run action's seam: the hook sees the generated output before it is sealed."""
        sealed["job_dir_during_run"] = json.loads(kwargs["after_outputs_job"])["job_dir"]
        # 260ee2304: a pod run executes a frozen copy of the job's built workflow, staged in its
        # preparation scratch beside the output, never the job directory's mutable file.
        frozen = Path(workflow)
        assert frozen.name == "workflow.py" and frozen.parent.name == "selected"
        assert frozen.parent.parent.name.startswith("astrid-pod-preparation-")
        assert frozen.parent.parent.parent == tmp_path
        built = {hashlib.sha256(path.read_bytes()).hexdigest()
                 for path in Path(sealed["job_dir_during_run"]).rglob("workflow.py")}
        assert hashlib.sha256(frozen.read_bytes()).hexdigest() in built
        assert kwargs["manifest"]["engine"] == "comfyui"
        if prepared:
            assert json.loads(kwargs["workflow_inputs"])["seed"] == 987
            from vibecomfy.workflow_bundle import load_bundle
            from vibecomfy.security.provenance import Provenance
            built = load_bundle(workflow, trust=Provenance.USER_CONFIRMED).workflow
            assert built.inputs["seed"].value == 987
            _check_seed_override(Path(sealed["job_dir_during_run"]), kwargs, prepared_sha256)
        assert Path(sealed["job_dir_during_run"], "h3", "build-state.json").is_file()  # build ran first
        after_outputs = action._after_outputs(kwargs["after_outputs_job"])
        hooks.append(1)
        sealed["raw"] = hashlib.sha256(generated.read_bytes()).hexdigest()
        composed = Path(after_outputs([generated])[0])
        sealed["composed"] = hashlib.sha256(composed.read_bytes()).hexdigest()
        return {}

    preparations = []

    class Preparation:
        """The owned engine preparation, prepared and closed exactly once around the run."""
        root, recipe = str(tmp_path / "engine"), SimpleNamespace(engine="comfyui")

        def __init__(self, **kwargs):
            assert kwargs["mode"] == "check"

        def prepare(self, workflow, **kwargs):
            preparations.append("prepare")
            return {"endpoint": "http://127.0.0.1:8188"}

        def close(self, *, execution_root, worker_drained):
            assert worker_drained
            preparations.append("close")

    monkeypatch.setattr(managed_preparation, "ManagedEnginePreparation", Preparation)
    monkeypatch.setattr(managed_preparation, "preparation_scope", lambda report: contextlib.nullcontext())
    monkeypatch.setattr(action, "_run_and_settle", settle)
    run_job("h3", job, tmp_path / "out")
    assert builds == [1] and hooks == [1]
    assert preparations == ["prepare", "close"]
    assert sealed["composed"] != sealed["raw"]
    assert not Path(sealed["job_dir_during_run"]).exists()  # removed when the job ends

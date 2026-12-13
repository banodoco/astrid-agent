"""Runtime dry-run, failure, and resume ordering tests."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Callable

import pytest

from astrid.packs.training.actions.training_run.run import main as training_run_main
from astrid.packs.training.actions.training_run.state import make_initial_state, write_last_run_state


def _write_paused_run_state(run_dir: Path, config_path: Path, *, pod_id: str) -> None:
    handle_path = run_dir / "provision" / "pod_handle.json"
    handle_path.parent.mkdir(parents=True, exist_ok=True)
    handle_path.write_text(json.dumps({"pod_id": pod_id}) + "\n", encoding="utf-8")
    checkpoint_manifest_path = run_dir / "checkpoints" / "checkpoint_manifest.json"
    checkpoint_manifest_path.parent.mkdir(parents=True, exist_ok=True)
    checkpoint_manifest_path.write_text(
        json.dumps(
            {
                "checkpoints": [
                    {
                        "label": "final",
                        "step": 100,
                        "remote_path": "/workspace/output/demo-final.safetensors",
                    }
                ]
            }
        )
        + "\n",
        encoding="utf-8",
    )
    state = make_initial_state(run_dir=run_dir, config_path=config_path, mode="live")
    state["status"] = "PAUSED"
    state["phase"] = "review_ready"
    state["pod"] = {"id": pod_id, "handle_path": str(handle_path)}
    state["artifacts"] = {"checkpoint_manifest_path": str(checkpoint_manifest_path)}
    state["recoverability"]["teardown_guard"] = {
        "required": True,
        "pod_id": pod_id,
        "handle_path": str(handle_path),
    }
    write_last_run_state(run_dir, state)


def test_resume_pulls_checkpoint_and_registers_before_teardown(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    backend_factory: Callable[..., tuple[object, object, list[str]]],
    clip_pair: Callable[[Path, str], tuple[Path, Path]],
    flat_manifest: Callable[[Path, Path, Path], Path],
    training_config: Callable[[Path, Path, Path, dict | None], Path],
) -> None:
    compute, remote, events = backend_factory()
    monkeypatch.setenv("RUNPOD_API_KEY", "present")
    clip, caption = clip_pair(tmp_path / "dataset")
    manifest = flat_manifest(tmp_path / "manifest.json", clip, caption)
    run_dir = tmp_path / "resume"
    config_path = training_config(tmp_path / "config.json", manifest, run_dir)
    _write_paused_run_state(run_dir, config_path, pod_id="pod-test")
    live_events = list(events)

    rc = training_run_main(["resume", "--out", str(run_dir), "--pick", "final", "--notes", "approved", "--json"])

    assert rc == 0
    assert events[: len(live_events)] == live_events
    assert events[-2:] == ["pull", "teardown"]
    assert remote.pull_calls[-1]["remote_paths"] == ["/workspace/output/demo-final.safetensors"]
    state = json.loads((run_dir / "last_run.json").read_text(encoding="utf-8"))
    assert state["status"] == "REGISTERED"
    assert Path(state["registration"]["registered_lora_path"]).is_file()
    assert state["registration"]["notes"] == "approved"
    assert state["teardown"] == {"skipped": False, "completed": True, "pod_id": "pod-test"}

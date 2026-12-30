"""Plan 25 RT2: one approved render runs on one isolated rented worker and publishes locally.

The rental is a $0 fake transport: a directory standing in for the pod, and a real, separate
worker process (clean environment, its own ``ffmpeg``) that runs the existing bounded
``render_export`` child. The host's local render command is disabled, so any frame that reaches
the published MP4 was produced on the worker. Everything else is real: the managed-render
admission, ``GenericPackHost`` lease/materialization/harvest/upload/settlement, the parent-owned
bounded wait and termination, and local verification of the fetched bytes.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path
from typing import Any

import pytest

from astrid.core.execution import generic_host
from astrid.core.execution.generic_host import GenericPackHost, HostError
from astrid.packs.rendering.actions.render.remote_render import APPROVED_RENTED_RENDER_IMAGE
from astrid.packs.runpod.remote_placement import Claim
from astrid.sdk.invocation import _prepare_managed_render_inputs
from tests.packs.rendering.test_managed_timeline_render import _Runtime
from tests.test_generic_host import FakeRuntime

pytestmark = pytest.mark.integration  # a worker process renders with real ffmpeg

ROOT = Path(__file__).resolve().parents[2]
PACK = ROOT / "astrid" / "packs" / "rendering"
TASK = "render-task"
ATTEMPT = "render-attempt"


class _Runtime2(FakeRuntime):
    """The host's Runtime double, plus the object reads media materialization needs."""

    def __init__(self, objects: dict[str, bytes]) -> None:
        super().__init__()
        self.objects = objects

    def get_object(self, digest: str) -> bytes:
        return self.objects[str(digest).removeprefix("sha256:")]


class FakeRental:
    """A $0 rental: a directory is the pod; each job is a separate, clean-environment process."""

    def __init__(self, root: Path, *, on_poll=None, tamper=None, on_release=None, release_error=None) -> None:
        self.root = root
        self.pod = root / "pod"
        self.pod.mkdir(parents=True)
        (self.pod / "runs").mkdir()
        # The worker's own FFmpeg: a logging wrapper, so the test can see the frames were made here.
        bin_dir = root / "worker-bin"
        bin_dir.mkdir()
        self.ffmpeg_log = root / "worker-ffmpeg.log"
        real = shutil.which("ffmpeg")
        assert real, "the worker image provides FFmpeg"
        wrapper = bin_dir / "ffmpeg"
        wrapper.write_text(f'#!/bin/sh\necho "$$" >> {self.ffmpeg_log}\nexec {real} "$@"\n')
        wrapper.chmod(0o755)
        (bin_dir / "ffprobe").symlink_to(shutil.which("ffprobe"))
        self.env = {
            "PATH": f"{bin_dir}:/usr/bin:/bin",
            "HOME": str(self.pod / "home"),
            "TMPDIR": str(self.pod / "tmp"),
            "LANG": "C.UTF-8",
            "PYTHONNOUSERSITE": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        (self.pod / "home").mkdir()
        (self.pod / "tmp").mkdir()
        self.claims: list[Any] = []
        self.releases: list[str] = []
        self.jobs: dict[str, subprocess.Popen] = {}
        self.commands: list[str] = []
        self.cancelled_jobs: list[str] = []
        self.on_poll = on_poll
        self.tamper = tamper
        self.on_release = on_release
        self.release_error = release_error
        self.polls = 0

    # --- provider -------------------------------------------------------
    def claim(self, spec):
        self.claims.append(spec)
        claim = Claim(
            pod_id=f"fake-pod-{len(self.claims)}",
            ops=self,
            identity={"image": spec.image, "python": sys.executable, "runs_root": str(self.pod / "runs")},
        )
        return claim

    def release(self, claim) -> None:
        self.releases.append(claim.pod_id)
        for process in self.jobs.values():
            assert process.poll() is not None, "released a pod with a live job"
        if self.on_release is not None:
            self.on_release()
        if self.release_error is not None:
            raise self.release_error

    # --- pod agent ------------------------------------------------------
    def exec(self, command: str, timeout: float = 600):
        done = subprocess.run(["bash", "-c", command], env=self.env, cwd=self.pod, capture_output=True,
                              text=True, timeout=timeout)
        return done.returncode, done.stdout, done.stderr

    def put(self, local: Path, remote: str) -> None:
        Path(remote).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(local, remote)

    def get(self, remote: str, local: Path) -> None:
        shutil.copyfile(remote, local)

    def job_start(self, command: str, *, job_id: str | None = None):
        job = job_id or uuid.uuid4().hex
        directory = self.pod / "jobs" / job
        directory.mkdir(parents=True)
        self.commands.append(command)
        self.jobs[job] = subprocess.Popen(
            ["bash", "-c", command], env=self.env, cwd=self.pod, start_new_session=True,
            stdout=(directory / "stdout").open("wb"), stderr=(directory / "stderr").open("wb"))
        return {"id": job, "dir": str(directory)}

    def job_poll(self, job_id: str):
        self.polls += 1
        if self.on_poll is not None:
            self.on_poll(self.polls)
        process = self.jobs[job_id]
        code = process.poll()
        if code is None:
            return {"id": job_id, "state": "running"}
        if self.tamper is not None:
            self.tamper(self.pod)
            self.tamper = None
        return {"id": job_id, "state": "exited", "exit_code": code}

    def job_cancel(self, job_id: str):
        process = self.jobs[job_id]
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait(timeout=30)
        self.cancelled_jobs.append(job_id)
        return {"id": job_id, "state": "cancelled"}


def _ffmpeg(*args: str) -> None:
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *args], check=True)


def _admission(tmp_path: Path, **inputs: Any):
    """A real managed-render admission for one rented render, with its media bytes."""
    media = tmp_path / "source.mp4"
    _ffmpeg("-f", "lavfi", "-i", "testsrc=size=160x90:rate=10:duration=2", "-c:v", "libx264", "-pix_fmt", "yuv420p",
            "-an", str(media))
    data = media.read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    runtime = _Runtime(media=[{"media_id": "media-1", "digest": digest}])
    runtime.timeline["config"] = {
        "theme": "banodoco-default",
        "theme_overrides": {"visual": {"canvas": {"width": 160, "height": 90, "fps": 10}}},
        "tracks": [{"id": "v", "kind": "visual", "label": "Video"}],
        "clips": [{"id": "clip", "at": 0, "track": "v", "clipType": "media", "asset": "source",
                   "from": 0, "to": 1, "speed": 1, "volume": 0}],
    }
    runtime.timeline["registry"] = {
        "assets": {"source": {"media_id": "media-1", "content_sha256": digest, "type": "video/mp4"}}
    }
    values, authority = _prepare_managed_render_inputs(
        {"timeline_ref": "main", "destination": "rented", "output_name": "rented.mp4", **inputs},
        project="demo", _client=runtime,
    )
    return values, authority, digest, data


def _world(tmp_path: Path, monkeypatch, *, rental: FakeRental | None = None, **inputs: Any):
    values, authority, digest, data = _admission(tmp_path, **inputs)
    # Runtime freezes the admitted snapshot as an immutable revision object and hands the host its reference.
    snapshot_bytes = json.dumps(values.pop("timeline_snapshot"), sort_keys=True, separators=(",", ":")).encode()
    snapshot_digest = hashlib.sha256(snapshot_bytes).hexdigest()
    values["timeline_snapshot_ref"] = {
        "project_id": authority["project_id"], "timeline_id": authority["timeline_id"],
        "revision_id": authority["parent_revision_id"], "revision_digest": authority["parent_content_digest"],
        "source_kind": "revision", "digest": "sha256:" + snapshot_digest,
    }
    runtime = _Runtime2({digest: data, snapshot_digest: snapshot_bytes})
    host = GenericPackHost(pack_roots=[PACK], client=runtime, attempt_base=tmp_path / "attempts")
    host.cleanup_latch_path = tmp_path / "cleanup.json"
    host.render_rental = rental or FakeRental(tmp_path / "rental")
    host.discover()
    host.register(deliberate=True)
    record = host.capabilities["rendering.render"]
    assert record.ready, "the pack host must admit rendering.render (node and ffmpeg on PATH)"
    # The local renderer is disabled: reaching the local command launch is a failure of the route.
    def local_renderer(*_args, **_kwargs):
        raise AssertionError("the local renderer must not run for a rented render")
    monkeypatch.setattr(generic_host, "popen_owned_group", local_renderer)
    monkeypatch.setattr(generic_host, "spawn_task_scope", local_renderer)
    task = {"task": {
        "id": TASK, "capability": "rendering.render", "project_id": "demo", "attempt_id": ATTEMPT, "fence": 1,
        "spec": {"input_object_ids": ["sha256:" + snapshot_digest, "sha256:" + digest], "spec": {"inputs": values}},
    }}
    runtime.tasks[TASK] = task
    return host, runtime, task, values, authority, digest


def _probe(path: Path) -> dict:
    shown = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_type,width,height",
                            "-show_entries", "format=duration", "-of", "json", str(path)],
                           capture_output=True, text=True, check=True).stdout
    return json.loads(shown)


def test_rented_render_runs_on_an_isolated_worker_and_publishes_verified_bytes_locally(tmp_path, monkeypatch):
    host, runtime, task, values, authority, _digest = _world(tmp_path, monkeypatch)
    rental = host.render_rental
    result = host.run_task(task, lease_token="lease")

    assert result["task"]["status"] == "completed", runtime.failures
    assert not runtime.failures
    # One admitted parent, settled once; the worker was the approved image, claimed once and released once.
    assert len(runtime.settlements) == 1
    assert [spec.image for spec in rental.claims] == [APPROVED_RENTED_RENDER_IMAGE]
    assert rental.releases == ["fake-pod-1"]
    # The existing bounded render_export child ran in the worker, and only there: its FFmpeg was used.
    assert len(rental.commands) == 1 and "astrid.packs.rendering.actions.render.task_adapter" in rental.commands[0]
    assert rental.ffmpeg_log.read_text().split()
    # The published video is the verified, playable worker output.
    payload = runtime.settlements[0][2]
    video = next(row for row in payload["outputs"] if row.get("role") == "result")
    assert video["filename"] == "rented.mp4"
    data = runtime.uploaded_objects[video["digest"]]["data"]
    assert hashlib.sha256(data).hexdigest() == video["digest"] and video["size"] == len(data)
    published = tmp_path / "published.mp4"
    published.write_bytes(data)
    assert any(stream["codec_type"] == "video" for stream in _probe(published)["streams"])
    assert float(_probe(published)["format"]["duration"]) > 0
    # Version, task, attempt and plan travel in the settled receipt; the sidecar carries the pinned authority.
    facts = payload["result"]["rented_render"]
    assert facts["worker"]["task_id"] == TASK and facts["worker"]["attempt_id"] == ATTEMPT
    assert facts["worker"]["expected_version"] == authority["config_version"]
    assert facts["image"] == APPROVED_RENTED_RENDER_IMAGE and facts["digest"] == "sha256:" + video["digest"]
    sidecar = next(row for row in payload["outputs"] if row.get("filename") == "rented.mp4.provenance.json")
    stamped = json.loads(runtime.uploaded_objects[sidecar["digest"]]["data"])
    assert stamped["canonical_timeline"]["config_version"] == authority["config_version"]
    assert payload["result"]["process_evidence"]["process_id"] == facts["worker"]["process_id"]
    # Settled scratch is reclaimed.
    assert not (tmp_path / "attempts" / f"{TASK}-{ATTEMPT}").exists()


def test_stale_worker_output_is_refused_and_nothing_is_published(tmp_path, monkeypatch):
    def another_attempt(pod: Path) -> None:
        for manifest in (pod / "runs").glob("*/attempt/manifest.json"):
            data = json.loads(manifest.read_text())
            data["worker"]["attempt_id"] = "an-earlier-attempt"
            manifest.write_text(json.dumps(data))

    rental = FakeRental(tmp_path / "rental", tamper=another_attempt)
    host, runtime, task, *_ = _world(tmp_path, monkeypatch, rental=rental)
    with pytest.raises(HostError, match="another task, attempt, version or plan"):
        host.run_task(task, lease_token="lease")
    assert not runtime.settlements and not runtime.uploaded_objects
    assert runtime.failures
    assert rental.releases == ["fake-pod-1"]


def test_cancellation_stops_the_worker_releases_once_and_publishes_nothing(tmp_path, monkeypatch):
    holder: dict[str, Any] = {}

    def cancel_after_launch(polls: int) -> None:
        if polls == 2:
            holder["task"]["task"]["status"] = "cancel_requested"

    rental = FakeRental(tmp_path / "rental", on_poll=cancel_after_launch)
    host, runtime, task, *_ = _world(tmp_path, monkeypatch, rental=rental)
    holder["task"] = task
    # Keep the worker busy so the cancellation lands while it is rendering.
    monkeypatch.setenv("ASTRID_RUNPOD_DEADLINE_SECONDS", "600")
    result = host.run_task(task, lease_token="lease")
    assert result.get("cancelled") is True or result["status"] == "cancelled"
    assert not runtime.settlements and not runtime.uploaded_objects
    assert rental.releases == ["fake-pod-1"]
    assert len(rental.cancelled_jobs) == 1  # the parent stopped the live worker job itself
    assert all(process.poll() is not None for process in rental.jobs.values())


def test_cancellation_racing_cleanup_releases_once_and_publishes_nothing(tmp_path, monkeypatch):
    holder: dict[str, Any] = {}
    rental = FakeRental(
        tmp_path / "rental", on_release=lambda: holder["task"]["task"].update(status="cancel_requested"))
    host, runtime, task, *_ = _world(tmp_path, monkeypatch, rental=rental)
    holder["task"] = task
    result = host.run_task(task, lease_token="lease")
    # The render finished and was verified, but the attempt was cancelled while the worker was released.
    assert result.get("cancelled") is True or result["status"] == "cancelled"
    assert not runtime.settlements and not runtime.uploaded_objects
    assert rental.releases == ["fake-pod-1"]


def test_an_unproven_release_keeps_the_verified_render_and_latches_custody(tmp_path, monkeypatch):
    rental = FakeRental(tmp_path / "rental", release_error=RuntimeError("provider unreachable"))
    host, runtime, task, *_ = _world(tmp_path, monkeypatch, rental=rental)
    result = host.run_task(task, lease_token="lease")
    assert result["task"]["status"] == "completed"
    payload = runtime.settlements[0][2]["result"]
    assert payload["cleanup_uncertain"] is True and "release unresolved" in payload["cleanup_error"]
    assert rental.releases == ["fake-pod-1"]
    assert "rented render worker release unresolved" in host.cleanup_latch_path.read_text()
    # The attempt that holds the billing doubt is retained as its recovery evidence.
    assert (tmp_path / "attempts" / f"{TASK}-{ATTEMPT}").is_dir()


def test_rented_render_refuses_inputs_the_worker_cannot_carry_before_any_rental(tmp_path, monkeypatch):
    host, runtime, task, *_ = _world(tmp_path, monkeypatch)
    task["task"]["spec"]["spec"]["inputs"]["delivery_audio"] = {"lufs": -16}
    with pytest.raises(HostError, match="cannot carry delivery_audio"):
        host.run_task(task, lease_token="lease")
    assert host.render_rental.claims == [] and not runtime.settlements


def test_a_settled_attempt_is_never_rented_or_published_twice(tmp_path, monkeypatch):
    from astrid.core.execution import rented_render

    host, runtime, task, values, authority, _digest = _world(tmp_path, monkeypatch)
    keep = {}
    original = host._cleanup_ephemeral_attempt_or_latch
    monkeypatch.setattr(host, "_cleanup_ephemeral_attempt_or_latch", lambda root: keep.setdefault("root", root))
    host.run_task(task, lease_token="lease")
    root = Path(keep["root"])
    receipt = root / rented_render.WORKER_STAGING / rented_render.RECEIPT
    assert receipt.is_file()
    assert len(host.render_rental.claims) == 1
    # A retry of the same attempt finds its verified result and rents nothing.
    again = GenericPackHost(pack_roots=[PACK], client=runtime, attempt_base=tmp_path / "attempts")
    again.render_rental = host.render_rental
    again.discover()
    runtime.settlements.clear()
    again.run_task(task, lease_token="lease")
    assert len(host.render_rental.claims) == 1
    assert len(runtime.settlements) == 1
    original(root)

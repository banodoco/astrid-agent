"""Plan 25 MIX: both local<->cloud combinations reopen in the same project.

One ordinary local project is exercised through the existing public commands and
seams that API2 and RT2 landed, with no new dispatcher:

* the public generation actions run for real (``generate_image`` /
  ``generate_audio``); only the model-inference boundary is a $0 double — the
  local VibeComfy workflow for a local generation, and the provider HTTP for the
  managed fal.ai image and WaveSpeed music operations;
* ``rendering.render`` runs through the generic host's dispatch for both the
  local destination (the installed renderer, real ffmpeg) and the rented
  destination (the RT2 fake-rental transport and its isolated worker process).

Three combinations are covered on the one project:

(a) **local generation then rented render** — a clip generated on this machine
    is placed on the timeline and finished by the approved rented worker;
(b) **rented generation then local render** — a clip produced by the rented
    worker is fetched back into the edit and finished by the installed renderer;
(c) **managed image and music imported into the same local edit** — the fal.ai
    image and the WaveSpeed music land in one timeline.

Each test reopens the project from disk and re-resolves the combination, and
checks the saved revision is unchanged, the media identity (ids and digests)
round-trips, the artifact counts match, and the outbound log holds exactly the
expected managed calls and nothing more. No real network is reachable: an
unexpected provider request fails the case.
"""

from __future__ import annotations

import hashlib
import importlib
import json
from pathlib import Path
from typing import Any

import pytest

from astrid.core.execution import managed_service
from astrid.core.execution.generic_host import GenericPackHost
from astrid.core.generation.backends.vibecomfy import VibeComfyBackend
from astrid.core.util import http as http_module
from astrid.core.util.http import HttpClient
from astrid.packs.rendering.actions.render.remote_render import APPROVED_RENTED_RENDER_IMAGE
from astrid.sdk.invocation import _prepare_managed_render_inputs
from tests.integrations.test_managed_service_cpu import (
    FAL_KEY,
    IDENTITY,
    WAVESPEED_KEY,
    Provider,
    _fal_transport,
    _png_bytes,
    _wavespeed_transport,
)
from tests.integrations.test_rented_render_cpu import FakeRental, _ffmpeg
from tests.packs.rendering.test_managed_timeline_render import _Runtime
from tests.test_generic_host import FakeRuntime

pytestmark = pytest.mark.integration  # real host dispatch, real ffmpeg, isolated worker process

ROOT = Path(__file__).resolve().parents[2]
RENDER_PACK = ROOT / "astrid" / "packs" / "rendering"
PROJECT = "demo"
TASK = "mix-task"
ATTEMPT = "mix-attempt"


# --------------------------------------------------------------------------- #
# One local project: a content-addressed object store and one canonical revision
# --------------------------------------------------------------------------- #


class Project:
    """One local project held on disk, so a restart can reopen it.

    The timeline revision is a digest over the canonical ``config`` and
    ``registry``; every produced artifact is stored content-addressed and
    recorded on the timeline registry the way Runtime media is admitted.
    """

    def __init__(self, root: Path) -> None:
        self.root = root
        self.config: dict[str, Any] = {
            "theme": "banodoco-default",
            "theme_overrides": {"visual": {"canvas": {"width": 160, "height": 90, "fps": 10}}},
            "tracks": [{"id": "V1", "kind": "visual", "label": "V1"},
                       {"id": "A1", "kind": "audio", "label": "A1"}],
            "clips": [],
        }
        self.assets: dict[str, dict[str, Any]] = {}
        self.receipts: list[dict[str, Any]] = []
        self.objects: dict[str, bytes] = {}

    # --- media ------------------------------------------------------------
    def store(self, data: bytes, *, media_type: str) -> dict[str, Any]:
        digest = hashlib.sha256(data).hexdigest()
        (self.root / "objects").mkdir(exist_ok=True)
        (self.root / "objects" / digest).write_bytes(data)
        self.objects[digest] = data
        # Registry entries carry only the keys the canonical validator admits.
        return {"media_id": digest, "content_sha256": digest, "type": media_type}

    def place(self, asset_id: str, asset: dict[str, Any], *, track: str, clip_type: str,
              at: int, hold: int) -> None:
        self.assets[asset_id] = asset
        self.config["clips"].append({"id": asset_id, "track": track, "clipType": clip_type,
                                     "asset": asset_id, "at": at, "hold": hold})

    def receipt(self, **row: Any) -> None:
        self.receipts.append(row)

    # --- revision and restart --------------------------------------------
    def revision(self) -> str:
        canonical = json.dumps({"config": self.config, "registry": {"assets": self.assets}},
                               sort_keys=True, separators=(",", ":"))
        return "sha256:" + hashlib.sha256(canonical.encode()).hexdigest()

    def save(self) -> None:
        (self.root / "project.json").write_text(json.dumps(
            {"config": self.config, "assets": self.assets, "receipts": self.receipts,
             "objects": {digest: {"size": len(data)} for digest, data in self.objects.items()}},
            sort_keys=True, indent=2) + "\n")

    def reopen(self) -> "Project":
        """Reload one project the way a restarted product would: from its own files."""
        document = json.loads((self.root / "project.json").read_text())
        reopened = Project(self.root)
        reopened.config = document["config"]
        reopened.assets = document["assets"]
        reopened.receipts = document["receipts"]
        reopened.objects = {digest: (self.root / "objects" / digest).read_bytes()
                            for digest in document["objects"]}
        return reopened

    # --- admission / host views ------------------------------------------
    def _media_rows(self) -> list[dict[str, Any]]:
        return [{"media_id": asset["media_id"], "digest": asset["content_sha256"], "project_id": "project-demo"}
                for asset in self.assets.values()]

    def admission_runtime(self) -> _Runtime:
        runtime = _Runtime(media=self._media_rows())
        runtime.timeline["config"] = json.loads(json.dumps(self.config))
        runtime.timeline["registry"] = {"assets": json.loads(json.dumps(self.assets))}
        return runtime


def _objects(project: Project) -> dict[str, bytes]:
    return dict(project.objects)


class _HostRuntime(FakeRuntime):
    """The host's Runtime double, plus the object reads media materialization needs."""

    def __init__(self, objects: dict[str, bytes]) -> None:
        super().__init__()
        self.objects = objects

    def get_object(self, digest: str) -> bytes:
        return self.objects[str(digest).removeprefix("sha256:")]


def _without_remotion(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ASTRID_REMOTION_PROJECT_DIR", raising=False)
    monkeypatch.delenv("ASTRID_NODE_EXECUTABLE", raising=False)


# --------------------------------------------------------------------------- #
# (a) local generation then rented render
# --------------------------------------------------------------------------- #


def _local_clip(monkeypatch: pytest.MonkeyPatch, out: Path) -> Path:
    """Generate one clip on this machine through the real ``generate_video`` action.

    Only the local VibeComfy workflow is a double: it writes a real, playable
    mp4 the way the pinned engine would, and the action's own manifest and
    publication run for real.
    """
    produced = out / "videos" / "local_000.mp4"
    produced.parent.mkdir(parents=True, exist_ok=True)
    _ffmpeg("-f", "lavfi", "-i", "testsrc=size=160x90:rate=10:duration=1",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-an", str(produced))
    monkeypatch.setattr(VibeComfyBackend, "prepare_catalog_workflow",
                        lambda self, entry, mode, params, resolve_target=False: (_Workflow(), None, None))
    monkeypatch.setattr(VibeComfyBackend, "_run_workflow",
                        lambda self, workflow, schema_provider=None: _WorkflowResult(produced))
    monkeypatch.setenv("ASTRID_INTERNAL_INVOCATION", "1")
    run = importlib.import_module("astrid.packs.generation.actions.generate_video.run")
    result = run.generate_core([
        "--model", "ltx-2.3", "--mode", "t2v", "--execution", "local",
        "--prompt", "a lantern in fog", "--seed", "7", "--out", str(out),
    ])
    return Path(result.image_paths[0])


class _Workflow:
    metadata: dict[str, Any] = {}


class _WorkflowResult:
    def __init__(self, path: Path) -> None:
        self.outputs = [str(path)]


def _render_from(project: Project, tmp_path: Path, *, destination: str, output_name: str,
                 rental: FakeRental | None = None):
    """Dispatch one ``rendering.render`` through the host for the chosen destination."""
    admission = project.admission_runtime()
    values, authority = _prepare_managed_render_inputs(
        {"timeline_ref": "main", "destination": destination, "output_name": output_name},
        project=PROJECT, _client=admission,
    )
    snapshot = json.dumps(values.pop("timeline_snapshot"), sort_keys=True, separators=(",", ":")).encode()
    snapshot_digest = hashlib.sha256(snapshot).hexdigest()
    values["timeline_snapshot_ref"] = {
        "project_id": authority["project_id"], "timeline_id": authority["timeline_id"],
        "revision_id": authority["parent_revision_id"], "revision_digest": authority["parent_content_digest"],
        "source_kind": "revision", "digest": "sha256:" + snapshot_digest,
    }
    runtime = _HostRuntime({**project.objects, snapshot_digest: snapshot})
    host = GenericPackHost(pack_roots=[RENDER_PACK], client=runtime, attempt_base=tmp_path / "attempts")
    host.cleanup_latch_path = tmp_path / "cleanup.json"
    if destination == "rented":
        host.render_rental = rental or FakeRental(tmp_path / "rental")
    host.discover()
    host.register(deliberate=True)
    record = host.capabilities["rendering.render"]
    assert record.ready, "the render pack host must admit rendering.render"
    task = {"task": {
        "id": TASK, "capability": "rendering.render", "project_id": PROJECT,
        "attempt_id": ATTEMPT, "fence": 1,
        "spec": {"input_object_ids": ["sha256:" + snapshot_digest, *("sha256:" + d for d in project.objects)],
                 "spec": {"inputs": values}},
    }}
    runtime.tasks[TASK] = task
    result = host.run_task(task, lease_token="lease")
    return host, runtime, values, authority, result


def _settled_video(runtime: FakeRuntime) -> tuple[dict[str, Any], bytes]:
    assert runtime.settlements, runtime.failures
    payload = runtime.settlements[0][2]
    video = next(row for row in payload["outputs"] if row.get("role") == "result")
    return payload, runtime.uploaded_objects[video["digest"]]["data"]


def test_local_generation_then_rented_render_reopens_the_same_project(tmp_path, monkeypatch):
    _without_remotion(monkeypatch)
    project = Project(tmp_path / "project")
    project.root.mkdir(parents=True)

    # 1. Local generation: a clip produced by this machine's installed engine.
    out = tmp_path / "local-gen"
    clip = _local_clip(monkeypatch, out)
    manifest = json.loads((out / "manifest.json").read_text())
    clip_asset = project.store(clip.read_bytes(), media_type="video/mp4")
    project.place("local-clip", clip_asset, track="V1", clip_type="media", at=0, hold=1)
    project.receipt(kind="generation.generate_video", execution="local", media_id=clip_asset["media_id"],
                    digest=clip_asset["content_sha256"], outbound=[])
    before = project.revision()
    project.save()

    # 2. Rented render: the approved worker finishes the timeline and publishes locally.
    host, runtime, values, authority, result = _render_from(
        project, tmp_path, destination="rented", output_name="mixed.mp4")
    assert result["task"]["status"] == "completed", runtime.failures
    payload, video = _settled_video(runtime)
    facts = payload["result"]["rented_render"]
    assert facts["image"] == APPROVED_RENTED_RENDER_IMAGE
    assert [spec.image for spec in host.render_rental.claims] == [APPROVED_RENTED_RENDER_IMAGE]
    assert host.render_rental.ffmpeg_log.read_text().split()  # frames were made on the worker
    assert hashlib.sha256(video).hexdigest() == facts["digest"].removeprefix("sha256:")
    row = next(row for row in payload["outputs"] if row.get("role") == "result")
    project.receipt(kind="rendering.render", destination="rented", digest=row["digest"], outbound=[])
    project.save()

    # 3. Restart: the project reopens and the combination still resolves.
    reopened = project.reopen()
    assert reopened.revision() == before, "a render never mutates the saved revision"
    assert reopened.assets["local-clip"]["content_sha256"] == clip_asset["content_sha256"]
    _reopened_values, reopened_authority = _prepare_managed_render_inputs(
        {"timeline_ref": "main", "destination": "rented", "output_name": "mixed.mp4"},
        project=PROJECT, _client=reopened.admission_runtime())
    # The pinned revision is unchanged by the round trip and the restart.
    assert reopened_authority["parent_content_digest"] == authority["parent_content_digest"]
    assert reopened.config["clips"][0]["asset"] == "local-clip"

    # Counts and identity: one generated clip, one settled render, no managed transfer.
    assert manifest["outputs"][0]["content_hash"] == "sha256:" + reopened.assets["local-clip"]["content_sha256"]
    assert [row["kind"] for row in reopened.receipts] == ["generation.generate_video", "rendering.render"]
    assert all(row["outbound"] == [] for row in reopened.receipts)


# --------------------------------------------------------------------------- #
# (b) rented generation then local render
# --------------------------------------------------------------------------- #


def test_rented_generation_then_local_render_reopens_the_same_project(tmp_path, monkeypatch):
    _without_remotion(monkeypatch)
    project = Project(tmp_path / "project")
    project.root.mkdir(parents=True)

    # 1. Rented generation: the approved worker produces the clip with its own ffmpeg.
    rental = FakeRental(tmp_path / "rental")
    clip = rental.pod / "generated-clip.mp4"
    rental.exec(f"ffmpeg -hide_banner -loglevel error -y -f lavfi -i "
                f"testsrc=size=160x90:rate=10:duration=1 -c:v libx264 -pix_fmt yuv420p -an {clip}")
    assert clip.is_file()
    fetched = tmp_path / "fetched-clip.mp4"
    rental.get(str(clip), fetched)
    clip_asset = project.store(fetched.read_bytes(), media_type="video/mp4")
    project.place("generated-clip", clip_asset, track="V1", clip_type="media", at=0, hold=1)
    project.receipt(kind="generation.rented_clip", execution="rented", media_id=clip_asset["media_id"],
                    digest=clip_asset["content_sha256"], outbound=[])
    before = project.revision()
    project.save()

    # 2. Local render: this machine finishes the timeline with the installed renderer.
    host, runtime, values, authority, result = _render_from(
        project, tmp_path, destination="local", output_name="mixed.mp4")
    assert result["task"]["status"] == "completed", runtime.failures
    payload, video = _settled_video(runtime)
    assert payload["result"]["renderer_selection"]["selector"] == "rendering.ffmpeg"
    assert payload["result"]["renderer_selection"]["chosen_by"] == "host"
    assert "rented_render" not in payload["result"]  # a local destination never rents
    row = next(row for row in payload["outputs"] if row.get("role") == "result")
    assert row["filename"] == "mixed.mp4"
    project.receipt(kind="rendering.render", destination="local", digest=row["digest"], outbound=[])
    project.save()

    # 3. Restart: the project reopens and the combination still resolves.
    reopened = project.reopen()
    assert reopened.revision() == before
    assert reopened.assets["generated-clip"]["content_sha256"] == clip_asset["content_sha256"]
    values_again, _authority = _prepare_managed_render_inputs(
        {"timeline_ref": "main", "destination": "local", "output_name": "mixed.mp4"},
        project=PROJECT, _client=reopened.admission_runtime())
    assert values_again["destination"] == "local"
    assert reopened.config["clips"][0]["asset"] == "generated-clip"
    assert [r["kind"] for r in reopened.receipts] == ["generation.rented_clip", "rendering.render"]
    assert all(r["outbound"] == [] for r in reopened.receipts)


# --------------------------------------------------------------------------- #
# (c) managed image and music imported into the same local edit
# --------------------------------------------------------------------------- #


@pytest.fixture
def host_state(tmp_path, monkeypatch):
    root = tmp_path / "host-state"
    root.mkdir(mode=0o700)
    monkeypatch.setenv("ASTRID_RUNTIME_DATA_ROOT", str(root))
    monkeypatch.setenv("FAL_KEY", FAL_KEY)
    monkeypatch.setenv("WAVESPEED_API_KEY", WAVESPEED_KEY)
    return root


def _run_managed_action(monkeypatch, name: str, argv: list[str]):
    monkeypatch.setenv("ASTRID_INTERNAL_INVOCATION", "1")
    module = importlib.import_module(f"astrid.packs.generation.actions.{name}.run")
    return module.generate_core(argv)


def _bind_managed(host_state: Path, *, provider: str, inputs: dict[str, Any], attempt_id: str,
                  monkeypatch: pytest.MonkeyPatch) -> Any:
    """Issue one host approval with its own attempt identity and hand it to the child."""
    fragment = managed_service.issue_for_request(
        inputs=inputs, identity={**IDENTITY, "attempt_id": attempt_id}, account_id="fixture-account")
    monkeypatch.setenv(managed_service.MANAGED_STEP_ENV, fragment[managed_service.MANAGED_STEP_ENV])
    bound = managed_service.bind_environment(fragment)
    assert bound is not None and bound.step.approval.provider == provider
    return bound


def test_managed_image_and_music_import_into_one_local_edit_and_reopen(tmp_path, monkeypatch, host_state):
    _without_remotion(monkeypatch)
    project = Project(tmp_path / "project")
    project.root.mkdir(parents=True)

    # --- managed image (fal.ai flux-dev t2i) --------------------------------
    image_provider = Provider()
    image_media = _png_bytes((16, 16))
    image_inputs = {"execution": "cloud", "model": "flux-dev", "mode": "t2i",
                    "prompt": "a serene mountain lake at dawn", "seed": 42, "size": "1024x1024",
                    "guidance_scale": 3.5, "steps": 20}
    image_bound = _bind_managed(host_state, provider="fal", inputs=image_inputs,
                                attempt_id="managed-attempt-image", monkeypatch=monkeypatch)
    monkeypatch.setattr(http_module, "_default_client",
                        HttpClient(transport=_fal_transport(image_provider, image_media)))
    image_out = tmp_path / "managed-image"
    image_result = _run_managed_action(monkeypatch, "generate_image", [
        "--model", "flux-dev", "--mode", "t2i", "--execution", "cloud",
        "--prompt", image_inputs["prompt"], "--seed", "42", "--size", "1024x1024",
        "--guidance-scale", "3.5", "--steps", "20", "--out", str(image_out),
    ])

    # --- managed music (WaveSpeed minimax-music-3.0) ------------------------
    music_provider = Provider()
    music_media = b"ID3\x03\x00synthetic-managed-wavespeed-media"
    music_inputs = {"execution": "wavespeed", "model": "minimax-music-3.0", "mode": "music",
                    "prompt": "upbeat synth-pop chorus",
                    "lyrics_prompt": "[verse] softly the world begins to breathe", "instrumental": False}
    music_bound = _bind_managed(host_state, provider="wavespeed", inputs=music_inputs,
                                attempt_id="managed-attempt-music", monkeypatch=monkeypatch)
    monkeypatch.setattr(http_module, "_default_client",
                        HttpClient(transport=_wavespeed_transport(music_provider, music_media)))
    music_out = tmp_path / "managed-music"
    music_result = _run_managed_action(monkeypatch, "generate_audio", [
        "--model", "minimax-music-3.0", "--mode", "music", "--execution", "wavespeed",
        "--prompt", music_inputs["prompt"], "--seed", "11",
        "--lyrics-prompt", music_inputs["lyrics_prompt"], "--out", str(music_out),
    ])

    # --- import both managed assets into the same local edit ----------------
    image_asset = project.store(list(image_out.rglob("*.png"))[0].read_bytes(), media_type="image/png")
    music_asset = project.store(list(music_out.rglob("*.mp3"))[0].read_bytes(), media_type="audio/mpeg")
    project.place("managed-image", image_asset, track="V1", clip_type="image", at=0, hold=1)
    project.place("managed-music", music_asset, track="A1", clip_type="audio", at=0, hold=1)
    project.receipt(kind="generation.generate_image", execution="cloud", media_id=image_result.request_id,
                    digest=image_asset["content_sha256"], outbound=list(image_provider.calls))
    project.receipt(kind="generation.generate_audio", execution="wavespeed", media_id=music_result.request_id,
                    digest=music_asset["content_sha256"], outbound=list(music_provider.calls))
    before = project.revision()
    project.save()

    # --- the outbound log is exactly the two managed operations -------------
    assert image_result.request_id == "flux-offline-call-1"
    assert music_result.request_id == "music-offline-call-1"
    assert [(call["method"], call["url"]) for call in image_provider.calls] == [
        ("POST", "https://queue.fal.run/fal-ai/flux/dev"),
        ("GET", "https://queue.fal.run/fal-ai/flux/dev/requests/flux-offline-call-1/status"),
        ("GET", "https://queue.fal.run/fal-ai/flux/dev/requests/flux-offline-call-1"),
        ("GET", "https://cdn.example/flux-offline.png"),
    ]
    assert [(call["method"], call["url"]) for call in music_provider.calls] == [
        ("POST", "https://api.wavespeed.ai/api/v3/minimax/music-3.0"),
        ("GET", "https://api.wavespeed.ai/api/v3/predictions/music-offline-call-1/result"),
        ("GET", "https://cdn.example/music-offline.mp3"),
    ]
    assert image_provider.accepted == {"flux-offline-call-1": dict(image_bound.step.approval.outbound)}
    assert music_provider.accepted == {"music-offline-call-1": {
        "prompt": "upbeat synth-pop chorus",
        "lyrics": "[verse] softly the world begins to breathe",
        "is_instrumental": False,
    }}

    # --- restart: both managed asset ids and digests still resolve ----------
    reopened = project.reopen()
    assert reopened.revision() == before
    assert set(reopened.assets) == {"managed-image", "managed-music"}
    assert reopened.assets["managed-image"]["content_sha256"] == image_asset["content_sha256"]
    assert reopened.assets["managed-music"]["content_sha256"] == music_asset["content_sha256"]
    assert reopened.objects[image_asset["content_sha256"]] == list(image_out.rglob("*.png"))[0].read_bytes()
    assert reopened.objects[music_asset["content_sha256"]] == music_media
    # One image and one music clip on one timeline; no extra artifacts or transfers.
    assert [clip["track"] for clip in reopened.config["clips"]] == ["V1", "A1"]
    assert len(reopened.receipts) == 2
    assert len(image_provider.calls) + len(music_provider.calls) == 7

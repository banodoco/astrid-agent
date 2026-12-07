"""``timelines visualize`` frames come from ffmpeg when the FFmpeg backend can draw them.

No Remotion project and no ``node``: the composed frame and the contact sheet of an
SDK-built media timeline are ``ffmpeg -ss`` grabs, and they match the same frame
decoded from a full FFmpeg render.
"""

from __future__ import annotations

import json
import hashlib
import re
import shutil
import subprocess
import time
from pathlib import Path

import pytest
from PIL import Image

from astrid.packs.rendering.actions.timeline_visualize import composed_frame
from astrid.packs.rendering.actions.timeline_visualize.composed_frame import (
    FrameCaptureCache,
    RemotionFrameProvider,
)
from astrid.packs.rendering.actions.timeline_visualize.ffmpeg_frame_grab import (
    FFMPEG_RENDERER_IDENTITY,
    _managed_asset_path,
)
from astrid.packs.rendering.actions.timeline_visualize.filmstrip_cards import build_filmstrip_pack
from astrid.packs.rendering.actions.timeline_visualize.filmstrip_options import filmstrip_options
from astrid.packs.rendering.rendering.renderers.ffmpeg import command
from tests.packs.rendering.test_ffmpeg_sdk_shapes import _sdk_cut_list, _write_inputs

pytestmark = pytest.mark.skipif(
    not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="ffmpeg is absent"
)

FPS = 30
CLIP_FRAMES = 8 * FPS


@pytest.fixture(autouse=True)
def _no_remotion(monkeypatch):
    monkeypatch.delenv("ASTRID_REMOTION_PROJECT_DIR", raising=False)
    monkeypatch.setenv("PATH", _path_without_node())


def _path_without_node() -> str:
    """A PATH holding ffmpeg/ffprobe and nothing that provides ``node``."""
    import os

    directories = []
    for entry in os.environ["PATH"].split(os.pathsep):
        if entry and not (Path(entry) / "node").exists():
            directories.append(entry)
    return os.pathsep.join(directories)


def _media_project(tmp_path: Path, *, source_filter=None):
    sources = {}
    for index in range(3):
        path = tmp_path / f"v{index}.mp4"
        subprocess.run(
            ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
             (source_filter(index) if source_filter is not None else
              f"gradients=size=160x90:duration=8:rate={FPS}:speed=0.02:seed={index + 3}"),
             "-c:v", "libx264", "-crf", "10", "-pix_fmt", "yuv420p", str(path)],
            check=True,
        )
        sources[f"v{index}"] = {"file": path.name, "type": "video/mp4", "duration": 8,
                                "resolution": "160x90", "fps": FPS}
    timeline = _sdk_cut_list(FPS, [CLIP_FRAMES] * 3, audio=False)
    for clip in timeline["clips"]:
        clip["asset"] = clip["id"]
    return timeline, sources


def _provider(tmp_path: Path, timeline, sources, cache, renderer=None) -> RemotionFrameProvider:
    request = _write_inputs(tmp_path, timeline, sources)
    snapshot = {
        "project_slug": "demo", "timeline_id": "t", "render_run_id": "capture-1",
        "video_digest": "sha256:" + "a" * 64, "fps_rational": [FPS, 1],
        "duration_frames": CLIP_FRAMES * 3, "scripts": [],
        "clips": [{"id": f"v{i}", "kind": "video", "asset": f"v{i}", "at": i * 8, "duration": 8}
                  for i in range(3)],
        "metadata": {"capture_identity": "sha256:rev"}, "config": timeline,
    }
    return RemotionFrameProvider(
        snapshot, timeline_path=Path(request.timeline_path), assets_path=Path(request.assets_registry_path),
        project_dir=tmp_path / "no-remotion", cache=cache,
        renderer=renderer or _refusing_renderer,
    )


def _refusing_renderer(frames, output_dir, resolution):
    raise AssertionError(f"Remotion must not be leased for frames {list(frames)}")


def _psnr(a: Path, b: Path) -> float:
    result = subprocess.run(
        ["ffmpeg", "-hide_banner", "-i", str(a), "-i", str(b), "-lavfi", "psnr", "-f", "null", "-"],
        capture_output=True, text=True, check=True,
    )
    average = re.search(r"average:(\S+)", result.stderr).group(1)
    return float("inf") if average == "inf" else float(average)


def test_composed_frame_and_contact_sheet_need_no_remotion(tmp_path: Path) -> None:
    timeline, sources = _media_project(tmp_path)
    cache = FrameCaptureCache(tmp_path / "cache")
    provider = _provider(tmp_path, timeline, sources, cache)

    started = time.monotonic()
    options = filmstrip_options({"at": 20, "resolution": "320x180"})
    options["frame_extension"] = "png"
    result = build_filmstrip_pack(out_root=tmp_path / "composed", snapshot=_snapshot_of(provider),
                                  options=options, frame_provider=provider)
    capture = result["frame_index"]["frame_capture"]
    assert capture["renderer"] == FFMPEG_RENDERER_IDENTITY
    assert capture["fresh_frames"] == len(result["cards"]) >= 1
    assert provider.worker.started is False

    contact_options = filmstrip_options({"view": "contact"})
    contact_options["frame_extension"] = "png"
    contact = build_filmstrip_pack(out_root=tmp_path / "contact", snapshot=_snapshot_of(provider),
                                   options=contact_options, frame_provider=provider)
    assert len(contact["cards"]) > 1
    assert contact["frame_index"]["frame_capture"]["renderer"] == FFMPEG_RENDERER_IDENTITY
    assert Path(contact["paths"]["png"][0]).is_file()
    assert time.monotonic() - started < 10
    provider.close()


def _snapshot_of(provider: RemotionFrameProvider) -> dict:
    return json.loads(json.dumps(provider.snapshot))


def test_grab_matches_the_frame_of_a_full_ffmpeg_render(tmp_path: Path) -> None:
    # Seeded gradients are not repeatable on FFmpeg 6.1.1. Use a smooth,
    # deterministic luminance ramp varying with both frame number and clip,
    # so a wrong frame or clip remains distinguishable after lossy encoding.
    def source_filter(index: int) -> str:
        return (
            f"nullsrc=size=160x90:duration=8:rate={FPS},"
            f"geq=lum='60+0.5*X+0.4*Y+20*sin(N/3+{index * 2})+{index * 8}':"
            "cb=128:cr=128"
        )

    timeline, sources = _media_project(tmp_path, source_filter=source_filter)
    provider = _provider(tmp_path, timeline, sources, FrameCaptureCache(tmp_path / "cache"))
    frame = 20 * FPS
    provider.capture([{"frame": frame, "image": "frames/grab.png"}], tmp_path / "out", None)
    grab = tmp_path / "out" / "frames" / "grab.png"

    request = _write_inputs(tmp_path, timeline, sources)
    subprocess.run(command.build_render_command(request, tmp_path), check=True, capture_output=True)
    decoded = tmp_path / "decoded.png"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-i", str(tmp_path / "outputs" / "out.mp4"),
         "-vf", f"select=eq(n\\,{frame})", "-frames:v", "1", str(decoded)],
        check=True,
    )
    with Image.open(grab) as a, Image.open(decoded) as b:
        assert a.size == b.size == (320, 180)
    psnr = _psnr(grab, decoded)
    print('PSNR', psnr)
    assert psnr >= 45


def test_second_request_is_served_from_the_cache_under_the_frame_grab_identity(tmp_path: Path) -> None:
    timeline, sources = _media_project(tmp_path)
    cache = FrameCaptureCache(tmp_path / "cache")
    cards = [{"frame": 600, "image": "frames/a.png"}]
    first = _provider(tmp_path, timeline, sources, cache).capture(cards, tmp_path / "one", None)
    second = _provider(tmp_path, timeline, sources, cache).capture(cards, tmp_path / "two", None)
    assert (first["evidence_source"], second["evidence_source"]) == ("fresh_capture", "cache")
    assert second["renderer"] == FFMPEG_RENDERER_IDENTITY
    assert len(list(cache.root.glob("*.png"))) == 1


def test_managed_media_grab_uses_only_materialized_object_and_reports_multiple_picture_fallback(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(composed_frame, "frame_cache_key", lambda *a, **k: "ef" * 32)
    monkeypatch.setattr(composed_frame, "_render_registry_cache_inputs", lambda *a, **k: ([], "test-registry"))
    timeline, sources = _media_project(tmp_path)
    provider = _provider(tmp_path, timeline, sources, FrameCaptureCache(tmp_path / "cache"))
    registry = json.loads(provider.assets_path.read_text())
    raw = (provider.assets_path.parent / sources["v2"]["file"]).read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    registry["assets"]["v2"] = {"media_id": "sha256:" + digest, "sha256": digest, "type": "video/mp4"}
    provider.assets_path.write_text(json.dumps(registry))
    root = tmp_path / "managed-objects"
    root.mkdir()
    staged = root / "object"
    staged.write_bytes(raw)
    provider.materialized_root = root
    provider.materialized_objects = {"sha256:" + digest: str(staged)}

    capture = provider.capture([{"frame": 20 * FPS, "image": "frames/managed.png"}], tmp_path / "managed-out", None)
    assert capture["ffmpeg_frame_grabs"]["fresh"] == 1
    assert provider.worker.started is False

    two = json.loads(json.dumps(timeline))
    other = dict(two["clips"][2]); other.update(id="overlap", track="T2")
    two["tracks"].append({"id": "T2", "kind": "visual"})
    two["clips"].append(other)
    provider.snapshot["config"] = two
    def fake_remotion(frames, output_dir, resolution):
        paths = {}
        for frame in frames:
            paths[frame] = Path(output_dir) / f"frame-{frame}.png"
            Image.new("RGB", (320, 180), "#123456").save(paths[frame])
        return paths
    provider.worker.renderer = fake_remotion
    capture = provider.capture([{"frame": 20 * FPS, "image": "frames/two.png"}], tmp_path / "two-out", None)
    assert capture["ffmpeg_frame_grabs"]["fallback_reasons"]["not_exactly_one_picture_clip"] == 1


def test_managed_asset_path_rejects_outside_root_and_symlinks(tmp_path: Path) -> None:
    data = b"authorized managed media"
    digest = hashlib.sha256(data).hexdigest()
    root = tmp_path / "root"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.write_bytes(data)
    entry = {"sha256": digest}
    with pytest.raises(ValueError):
        _managed_asset_path(entry, media_id="media", materialized_root=root,
                            materialized_objects={"media": outside})
    link = root / "link"
    link.symlink_to(outside)
    with pytest.raises(ValueError):
        _managed_asset_path(entry, media_id="media", materialized_root=root,
                            materialized_objects={"media": link})


def test_a_frame_inside_a_text_entrance_clip_still_goes_to_remotion(tmp_path: Path, monkeypatch) -> None:
    timeline, sources = _media_project(tmp_path)
    timeline["tracks"].append({"id": "T1", "kind": "visual"})
    timeline["clips"].append({
        "id": "title", "clipType": "text", "track": "T1", "at": 19.0, "hold": 3.0,
        "text": {"content": "Hello"}, "entrance": {"type": "fade", "duration": 0.5},
    })
    calls = []

    def fake_remotion(frames, output_dir, resolution):
        calls.append(tuple(frames))
        paths = {}
        for frame in frames:
            paths[frame] = Path(output_dir) / f"frame-{frame:06d}.png"
            Image.new("RGB", (320, 180), "#123456").save(paths[frame])
        return paths

    provider = _provider(tmp_path, timeline, sources, FrameCaptureCache(tmp_path / "cache"), fake_remotion)
    # The real key digests a Remotion project, which this environment does not have.
    monkeypatch.setattr(composed_frame, "frame_cache_key", lambda *a, **k: "ab" * 32)
    # Registry discovery checks Composition's public registry through Node.
    # This test is about routing frames to Remotion, so keep that check out of
    # the environment and independent of any local Remotion installation.
    monkeypatch.setattr(composed_frame, "_render_registry_cache_inputs",
                        lambda *a, **k: ([], "test-registry"))
    cards = [{"frame": 20 * FPS, "image": "frames/in-title.png"},
             {"frame": 10 * FPS, "image": "frames/before-title.png"}]
    capture = provider.capture(cards, tmp_path / "out", None)
    assert calls == [(20 * FPS,)]
    assert capture["ffmpeg_frame_grabs"]["fresh"] == 1
    assert capture["ffmpeg_frame_grabs"]["cached"] == 0
    assert capture["ffmpeg_frame_grabs"]["fallback_reasons"]["not_exactly_one_picture_clip"] == 1
    assert capture["renderers"] == [composed_frame.RENDERER_IDENTITY, FFMPEG_RENDERER_IDENTITY]


def test_grab_plan_builds_no_render_request_inside_a_verified_source_task(tmp_path: Path, monkeypatch) -> None:
    """Inside a real task a RenderRequest validates against the inherited verified
    source, and a placeholder timeline path raises. The plan must not build one,
    or every frame silently falls back to Remotion (seen live, 30 November 2026)."""
    from astrid.core.rendering import contracts

    def inherited_source_refuses(self, *args, **kwargs):
        raise ValueError("verified source prepared timeline path differs")

    monkeypatch.setattr(composed_frame, "frame_cache_key", lambda *a, **k: "cd" * 32)
    monkeypatch.setattr(composed_frame, "_render_registry_cache_inputs", lambda *a, **k: ([], "test-registry"))
    timeline, sources = _media_project(tmp_path)
    provider = _provider(tmp_path, timeline, sources, FrameCaptureCache(tmp_path / "cache"))
    monkeypatch.setattr(contracts.RenderRequest, "__post_init__", inherited_source_refuses)
    capture = provider.capture([{"frame": 20 * FPS, "image": "frames/task.png"}], tmp_path / "task-out", None)
    assert capture["ffmpeg_frame_grabs"]["fresh"] == 1, capture["ffmpeg_frame_grabs"]
    assert provider.worker.started is False


def test_managed_media_whose_only_digest_is_its_media_id(tmp_path: Path, monkeypatch) -> None:
    """A Runtime project's registry entry carries only ``media_id: sha256:<hex>``."""
    monkeypatch.setattr(composed_frame, "frame_cache_key", lambda *a, **k: "ab" * 32)
    monkeypatch.setattr(composed_frame, "_render_registry_cache_inputs", lambda *a, **k: ([], "test-registry"))
    timeline, sources = _media_project(tmp_path)
    provider = _provider(tmp_path, timeline, sources, FrameCaptureCache(tmp_path / "cache"))
    registry = json.loads(provider.assets_path.read_text())
    raw = (provider.assets_path.parent / sources["v2"]["file"]).read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    registry["assets"]["v2"] = {"media_id": "sha256:" + digest, "type": "video", "resolution": "320x180"}
    provider.assets_path.write_text(json.dumps(registry))
    root = tmp_path / "managed-objects"
    root.mkdir()
    staged = root / "object"
    staged.write_bytes(raw)
    provider.materialized_root = root
    provider.materialized_objects = {"sha256:" + digest: str(staged)}
    capture = provider.capture([{"frame": 20 * FPS, "image": "frames/only-id.png"}], tmp_path / "only-id-out", None)
    assert capture["ffmpeg_frame_grabs"]["fresh"] == 1, capture["ffmpeg_frame_grabs"]
    assert provider.worker.started is False

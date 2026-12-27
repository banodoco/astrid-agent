"""CR-8 cutover: real assembled artifacts, pinned review timing and alpha."""

from __future__ import annotations

import json
import hashlib
import subprocess
from dataclasses import replace
from pathlib import Path

import numpy as np
import pytest

from astrid.core.media import ffprobe_metadata_strict
from astrid.core.rendering.contracts import FrameWindow
from astrid.core.rendering.registry import load_default_registries
from astrid.core.rendering.service import RenderService
from astrid.packs.rendering.rendering.renderers.ffmpeg import command, run as ffmpeg
from tests.packs.rendering._helpers import _execution_env, _probe
from tests.packs.rendering.test_ffmpeg_worlds import _request, _timeline
from tests.packs.rendering.test_live_scene_composition import _rgb_frame
from tests.packs.rendering.test_threejs_backend import _rgba_corner


def _review():
    return {"shots": [
        {"shot_id": "one", "name": "01 Opening", "at": 0, "hold": 1},
        {"shot_id": "two", "name": "02 Detail", "at": 1, "hold": 1},
    ], "speech": {"phrases": [
        {"text": "Pinned first caption", "status": "projected", "render_interval": {"start": [1, 4], "end": [3, 4]}},
        {"text": "Pinned second caption", "status": "projected", "render_interval": {"start": 1.25, "end": 1.75}},
        {"text": "NEVER SHOW DRAFT", "status": "draft", "render_interval": {"start": 0, "end": 2}},
    ]}}


def _title_timeline(*, alpha=False, large=False):
    timeline = _timeline()
    timeline["clips"] = [{"id": "title", "track": "titles", "clipType": "text", "at": 0,
                          "hold": 2, "text": {"content": "Assembly", "fontSize": 64}}]
    if large:
        timeline["theme_overrides"]["visual"]["canvas"].update(width=960, height=540)
    if alpha:
        timeline["metadata"] = {"astrid_layer": {"alpha": True, "z": 1}}
    return timeline


def test_alias_resolves_only_to_assembler():
    renderers, _, _ = load_default_registries()
    assert {candidate.id for candidate in renderers.list()} == {"rendering.ffmpeg", "rendering.remotion"}
    assert renderers.get("rendering.threejs").id == "rendering.ffmpeg"
    evidence = renderers.resolve_evidence("rendering.threejs")
    assert evidence["alias_chain"] == ["rendering.threejs", "rendering.ffmpeg"]


def test_pinned_review_intervals_keep_cuts_gaps_and_overlap_priority():
    review = _review()
    review["speech"]["phrases"].extend([
        {"text": "Latest start wins", "status": "projected", "render_interval": {"start": .5, "end": .6}},
        {"text": "Later equal start loses", "status": "projected", "render_interval": {"start": .5, "end": .6}},
    ])
    intervals = command._review_intervals(review, 30, 60)
    at = lambda frame: next((label, caption) for a, b, label, caption in intervals if a <= frame < b)
    assert at(0) == ("01 Opening", None)
    assert at(7) == ("01 Opening", None)
    assert at(8) == ("01 Opening", "Pinned first caption")
    assert at(15) == ("01 Opening", "Latest start wins")
    assert at(18) == ("01 Opening", "Pinned first caption")
    assert at(23) == ("01 Opening", None)
    assert at(29) == ("01 Opening", None)
    assert at(30) == ("02 Detail", None)
    assert at(38) == ("02 Detail", "Pinned second caption")
    assert at(53) == ("02 Detail", None)


@pytest.mark.parametrize("alpha", [False, True])
@pytest.mark.parametrize("review", [False, True])
def test_service_alias_publishes_review_and_alpha(tmp_path, alpha, review):
    timeline = _title_timeline(alpha=alpha, large=review)
    request = _request(tmp_path, timeline, metadata={"review": json.dumps(_review())} if review else {})
    if alpha:
        request = replace(request, output_name="out.mov")
    report = ffmpeg.support(request, workspace=tmp_path)
    assert report.supported, report.reasons
    before = Path(request.timeline_path).read_bytes()
    output = tmp_path / request.output_name
    with _execution_env():
        published = RenderService().render(request, selector="rendering.threejs", out_path=output)
    assert published == output
    assert Path(request.timeline_path).read_bytes() == before
    streams = _probe(output)["streams"]
    video = next(row for row in streams if row["codec_type"] == "video")
    assert (video["width"], video["height"]) == ((640, 360) if review else (320, 180))
    assert int(video["nb_read_frames"]) == 60
    assert video["codec_name"] == ("prores" if alpha else "h264")
    assert any(row["codec_type"] == "audio" and row["codec_name"] == ("pcm_s16le" if alpha else "aac") for row in streams)
    if alpha:
        assert output.suffix == ".mov"
        assert video["pix_fmt"] == "yuva444p12le"
        assert ffprobe_metadata_strict(output).video_profile == "4444"
        assert video["time_base"] == "1/90000"
        assert _rgba_corner(output)[3] == 0
    provenance = json.loads(Path(str(output) + ".provenance.json").read_text())
    assert provenance["routing"]["resolved_backend"] == "rendering.ffmpeg"
    assert provenance["segments_v2"][0]["renderer"]["alias_chain"] == ["rendering.threejs", "rendering.ffmpeg"]
    if review:
        # Decode real frames around both pinned half-open intervals. Neither
        # silence nor draft text may leave white caption pixels at the bottom.
        def caption_pixels(frame):
            rgb = np.frombuffer(_rgb_frame(output, frame), dtype=np.uint8).reshape(360, 640, 3)
            return int(np.all(rgb[320:, 50:590] > 170, axis=2).sum())
        for frame in (0, 7, 23, 30, 37, 53, 59):
            assert caption_pixels(frame) == 0, frame
        for frame in (8, 22, 38, 52):
            assert caption_pixels(frame) > 40, frame


def test_export_refuses_alpha_before_launch_or_publication(tmp_path, monkeypatch):
    from astrid.packs.rendering.actions.render import task_adapter
    from tests.packs.rendering.test_render_export_task_adapter import _task

    (tmp_path / "render-project").mkdir()
    task = _task(root=tmp_path)
    task.spec["timeline_snapshot"]["config"] = _title_timeline(alpha=True)
    before = {path.relative_to(tmp_path): path.read_bytes() for path in tmp_path.rglob("*") if path.is_file()}
    def forbidden(*args, **kwargs):
        raise AssertionError("alpha export must refuse before launching a renderer")
    monkeypatch.setattr(task_adapter, "run_executor", forbidden)
    with pytest.raises(task_adapter.RenderExportRefused, match="MP4 only.*alpha.*CLI.*mov"):
        task_adapter.execute_render_export_task(task=task, staging_dir=tmp_path / "staging")
    assert {path.relative_to(tmp_path): path.read_bytes() for path in tmp_path.rglob("*") if path.is_file()} == before


def test_invalid_review_is_refused_before_render(tmp_path):
    request = _request(tmp_path, _title_timeline(), metadata={"review": "[]"})
    report = ffmpeg.support(request, workspace=tmp_path)
    assert not report.supported
    assert "Invalid review overlay" in report.reasons[0]
    assert not (tmp_path / "outputs").exists()


@pytest.mark.parametrize("alpha", [False, True])
@pytest.mark.parametrize("window", [False, True])
def test_alias_verifies_managed_audio_and_preserves_window_clock(tmp_path, alpha, window):
    from tests.packs.rendering.test_live_scene_composition import _pulse

    timeline = _title_timeline(alpha=alpha)
    timeline["clips"].append({"id": "voice", "track": "audio", "clipType": "media", "asset": "voice",
                              "at": .2, "from": 1, "to": 2.2, "speed": 2, "volume": .8})
    pulse = tmp_path / "voice.wav"
    _pulse(pulse)
    assets = {"assets": {"voice": {"object_id": "pinned-voice", "media_type": "audio/wav",
                                   "digest": "sha256:" + hashlib.sha256(pulse.read_bytes()).hexdigest()}}}
    request = _request(tmp_path, timeline, assets, materialized_root=str(tmp_path),
                       materialized_objects={"pinned-voice": str(pulse)})
    request = replace(request, output_name="voice.mov" if alpha else "voice.mp4",
                      window=FrameWindow(start_frame=0, end_frame=30, fps_rational=(30, 1)) if window else None)
    assert ffmpeg.support(request, workspace=tmp_path).supported
    original = {path: path.read_bytes() for path in (Path(request.timeline_path), Path(request.assets_registry_path), pulse)}
    output = tmp_path / request.output_name
    with _execution_env():
        RenderService().render(request, selector="rendering.threejs", out_path=output)
    video = next(row for row in _probe(output)["streams"] if row["codec_type"] == "video")
    assert int(video["nb_read_frames"]) == (30 if window else 60)
    pcm = np.frombuffer(subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(output), "-vn", "-ac", "1", "-ar", "48000", "-f", "f32le", "-"],
        capture_output=True, check=True).stdout, dtype="<f4")
    rms = lambda start, end: float(np.sqrt(np.mean(pcm[round(start * 48000):round(end * 48000)] ** 2)))
    assert rms(.05, .22) < .005 and rms(.62, .85) < .005
    assert rms(.34, .46) > .1
    assert {path: path.read_bytes() for path in original} == original


def test_alias_rejects_tampered_managed_audio_before_output(tmp_path):
    from tests.packs.rendering.test_live_scene_composition import _pulse

    pulse = tmp_path / "voice.wav"
    _pulse(pulse)
    request = _request(tmp_path, _title_timeline(), {"assets": {"voice": {
        "object_id": "voice", "digest": "sha256:" + "0" * 64, "media_type": "audio/wav"}}},
        materialized_root=str(tmp_path), materialized_objects={"voice": str(pulse)})
    report = ffmpeg.support(request, workspace=tmp_path)
    assert not report.supported
    assert "managed object failed integrity check" in "; ".join(report.reasons).lower()
    assert not (tmp_path / "outputs").exists()


def test_review_explicit_profile_preserves_authored_dimensions(tmp_path):
    from astrid.core.rendering.profile import resolve_render_profile
    from astrid.packs.rendering.shared.rendering_backend import _remotion_mux_profile

    timeline = _title_timeline(large=True)
    profile = _remotion_mux_profile(resolve_render_profile(timeline))
    request = _request(tmp_path, timeline, profile=profile, metadata={"review": json.dumps(_review())})
    report = ffmpeg.support(request, workspace=tmp_path)
    assert report.supported, report.reasons
    output = tmp_path / request.output_name
    with _execution_env():
        RenderService().render(request, selector="rendering.threejs", out_path=output)
    actual = ffprobe_metadata_strict(output)
    assert (actual.width, actual.height, actual.time_base) == (960, 540, (1, 90000))


@pytest.mark.parametrize("alpha", [False, True])
def test_assetless_alias_window_preserves_empty_tail(tmp_path, alpha):
    timeline = _title_timeline(alpha=alpha)
    timeline["clips"][0]["hold"] = 1
    request = _request(tmp_path, timeline, window=FrameWindow(start_frame=45, end_frame=75, fps_rational=(30, 1)))
    request = replace(request, assets_registry_path=None, output_name="gap.mov" if alpha else "gap.mp4")
    output = tmp_path / request.output_name
    with _execution_env():
        RenderService().render(request, selector="rendering.threejs", out_path=output)
    video = next(row for row in _probe(output)["streams"] if row["codec_type"] == "video")
    assert int(video["nb_read_frames"]) == 30
    if alpha:
        assert _rgba_corner(output)[3] == 0
    else:
        assert tuple(_rgb_frame(output, 29)[:3]) == pytest.approx((26, 26, 46), abs=3)


def test_public_cli_and_host_accept_alpha_with_threejs_alias(tmp_path, monkeypatch, capsys):
    from tests.test_generic_host import _selected_render_host
    from tests.v10.test_domain_cli_projects_timelines import _FakeClient, _run

    root = tmp_path / "runtime"
    root.mkdir(mode=0o700)
    monkeypatch.setenv("ASTRID_RUNTIME_DATA_ROOT", str(root))
    host = _selected_render_host(tmp_path, monkeypatch, remotion_ok=True)

    class Client(_FakeClient):
        def invoke_result(self, capability_id, **kwargs):
            assert capability_id == "rendering.render"
            assert kwargs["inputs"] == {"timeline_ref": "main", "selector": "rendering.threejs", "output_name": "alpha.mov"}
            host.run("rendering.threejs", timeline=_title_timeline(alpha=True))
            return super().invoke_result(capability_id, **kwargs)

    assert _run("timelines", ["render", "main", "--project", "demo", "--backend", "rendering.threejs",
                              "--output-name", "alpha.mov", "--json"], client=Client()) == 0
    assert json.loads(capsys.readouterr().out)["ok"]
    assert host.child_argv()[:2] == ["--selector", "rendering.threejs"]


@pytest.mark.integration
@pytest.mark.timeout(600)
@pytest.mark.parametrize("alpha,review", [(False, True), (True, False), (True, True)])
def test_world_review_and_alpha_match_legacy_through_cli(tmp_path, remotion_runtime_environment, alpha, review):
    """Independent legacy capture vs public CLI/service/alias publication.

    This generated world is a functional witness, not the unavailable 2084
    film or an approval substitute for that film's before/after title grid.
    """
    from astrid.packs.rendering.actions.render import run as cli
    from astrid.packs.rendering.rendering.renderers.threejs import run as legacy
    from tests.packs.rendering.test_ffmpeg_worlds import _world
    from tests.packs.rendering.test_live_scene_boundary import _package
    from tests.packs.rendering.test_live_scene_composition import _three_html

    timeline = _title_timeline(alpha=alpha, large=True)
    package = _package(_three_html(transparent=alpha))
    timeline["clips"] = [_world("first", start=63, stop=64, package=package),
                          _world("second", at=1, start=65, stop=66, package=package)]
    metadata = {"review": json.dumps(_review())} if review else {}
    request = _request(tmp_path, timeline, metadata=metadata)
    request = replace(request, output_name="world.mov" if alpha else "world.mp4")
    before = Path(request.timeline_path).read_bytes()
    reference_root = tmp_path / "legacy"
    reference_root.mkdir()
    with _execution_env():
        reference = legacy._protocol_render(request, workspace=reference_root)
        output = tmp_path / request.output_name
        argv = ["--timeline", request.timeline_path, "--assets", request.assets_registry_path,
                "--out", str(output), "--selector", "rendering.threejs"]
        if review:
            argv += ["--review", "--review-context", metadata["review"]]
        assert cli.main(argv) == 0
    old = reference_root / reference.video.path
    expected_dimensions = (640, 360) if review else (960, 540)
    for path in (old, output):
        streams = _probe(path)["streams"]
        video = next(row for row in streams if row["codec_type"] == "video")
        assert (video["width"], video["height"]) == expected_dimensions
        assert int(video["nb_read_frames"]) == 60
        assert video["codec_name"] == ("prores" if alpha else "h264")
        assert any(row["codec_type"] == "audio" and row["codec_name"] == ("pcm_s16le" if alpha else "aac") for row in streams)
        if alpha:
            assert ffprobe_metadata_strict(path).video_profile == "4444" and video["pix_fmt"] == "yuva444p12le"
            assert _rgba_corner(path)[3] == 0
        if review:
            def white(frame, crop):
                pixels = np.frombuffer(_rgb_frame(path, frame), dtype=np.uint8).reshape(360, 640, 3)
                return int(np.all(pixels[crop] > 170, axis=2).sum())
            for frame in (0, 7, 23, 29, 30, 37, 53, 59):
                assert white(frame, np.s_[320:, 50:590]) == 0, (path, frame)
            for frame in (8, 22, 38, 52):
                assert white(frame, np.s_[320:, 50:590]) > 40, (path, frame)
            # Both labels survive the exact cut; the interval unit witness
            # pins their names while these pixels prove actual publication.
            assert white(29, np.s_[:35, 360:630]) > 20
            assert white(30, np.s_[:35, 360:630]) > 20
    assert Path(request.timeline_path).read_bytes() == before
    provenance = json.loads(Path(str(output) + ".provenance.json").read_text())
    assert provenance["routing"]["resolved_backend"] == "rendering.ffmpeg"
    assert provenance["backend_fragments"]["rendering.ffmpeg"]["element_windows"]

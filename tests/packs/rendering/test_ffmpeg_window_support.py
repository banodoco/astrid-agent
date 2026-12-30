"""``rendering.ffmpeg`` renders a half-open frame window without Chromium/Remotion.

A window re-encodes the composed picture and the mixed audio cut to
``[start_frame, end_frame)`` and restarts both clocks at zero, so
``astrid timelines render --range START END`` is served by plain ffmpeg.

The declared ``audio/wav`` and ``audio/flac`` profiles are a picture-less bounce
of that same mix. A request naming one is admitted without the picture checks,
the command maps only the mix, and validation accepts a file with no video
stream.
"""

from __future__ import annotations

import dataclasses
import json
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

from astrid.core.rendering.contracts import FrameWindow
from astrid.packs.rendering.rendering.renderers.ffmpeg import command
from astrid.packs.rendering.rendering.renderers.ffmpeg import run as ffmpeg_run
from astrid.sdk.exceptions import CapabilityValidationError
from astrid.sdk.invocation import _prepare_managed_render_inputs
from tests.packs.rendering.test_ffmpeg_support import (
    _assets,
    _audio_probe,
    _evaluate,
    _request,
    _timeline,
    _video_probe,
)
from tests.packs.rendering.test_managed_timeline_render import _Runtime

FFMPEG = shutil.which("ffmpeg") and shutil.which("ffprobe")
needs_ffmpeg = pytest.mark.skipif(not FFMPEG, reason="ffmpeg/ffprobe not installed")

RENDERER_YAML = Path(command.__file__).with_name("renderer.yaml")
W, H, FPS = 640, 360, 30
TIMELINE_SECONDS, WINDOW_SECONDS = 4.0, (1.0, 3.0)
WINDOW = FrameWindow(start_frame=30, end_frame=90, fps_rational=(FPS, 1))


def test_the_renderer_declares_native_window_support() -> None:
    capabilities = yaml.safe_load(RENDERER_YAML.read_text(encoding="utf-8"))["capabilities"]
    assert capabilities["supports_windows"] is True
    assert capabilities["supports_full_timeline"] is True


def test_the_renderer_declares_lossless_audio_profiles() -> None:
    """The audio-only bounce is declared, so a caller can hear the mix alone.

    ``rendering.ffmpeg`` mixes the timeline's audio in-process; declaring the
    lossless ``audio/wav``/``audio/flac`` profiles is what lets a request ask
    for the mix with no picture and no Chromium/Remotion launch (#5332/#1392).
    """
    capabilities = yaml.safe_load(RENDERER_YAML.read_text(encoding="utf-8"))["capabilities"]
    profiles = capabilities["output_profiles"]
    assert "video/mp4" in profiles
    assert "audio/wav" in profiles
    assert "audio/flac" in profiles


def test_a_window_is_accepted_and_reported_as_evidence(tmp_path: Path) -> None:
    report = _evaluate(tmp_path, _timeline(), _assets(tmp_path), request=_request(tmp_path, window=WINDOW))
    assert report.supported, report.reasons
    assert report.features["windows"] is True
    assert report.features["full_timeline"] is False
    # A window describes a cut, never the whole source.
    assert report.features["stream_copy"] is False


def test_a_complete_timeline_request_reports_no_window(tmp_path: Path) -> None:
    report = _evaluate(tmp_path, _timeline(), _assets(tmp_path))
    assert report.supported, report.reasons
    assert report.features["windows"] is False
    assert report.features["full_timeline"] is True


def test_a_window_at_another_frame_rate_is_refused(tmp_path: Path) -> None:
    window = FrameWindow(start_frame=0, end_frame=24, fps_rational=(24, 1))
    report = _evaluate(tmp_path, _timeline(), _assets(tmp_path), request=_request(tmp_path, window=window))
    assert not report.supported
    assert any("but the timeline renders at 30 fps" in reason for reason in report.reasons), report.reasons


def test_a_window_beyond_the_render_clock_is_refused(tmp_path: Path) -> None:
    window = FrameWindow(start_frame=0, end_frame=600, fps_rational=(FPS, 1))
    report = _evaluate(tmp_path, _timeline(), _assets(tmp_path), request=_request(tmp_path, window=window))
    assert not report.supported
    assert any(
        "beyond the timeline's 120-frame render clock" in reason for reason in report.reasons
    ), report.reasons


def test_the_command_trims_the_picture_and_the_mix_to_the_window(tmp_path: Path) -> None:
    request = _request(tmp_path, window=WINDOW)
    report = _evaluate(tmp_path, _timeline(), _assets(tmp_path), request=request)
    argv = command.build_render_command(request, tmp_path, support_report=report)
    graph = argv[argv.index("-filter_complex") + 1]
    assert "[vfull]trim=start_frame=30:end_frame=90,setpts=PTS-STARTPTS[vout]" in graph
    assert "[afull]atrim=start_sample=48000:end_sample=144000,asetpts=PTS-STARTPTS[aout]" in graph
    assert graph.count("[vout]") == 1 and graph.count("[aout]") == 1
    # A cut on a frame line cannot be produced by stream copy.
    assert argv[argv.index("-c:v") + 1] == "libx264"
    assert "copy" not in argv


# --- the audio-only bounce ------------------------------------------------------

WAV, FLAC = "wav", "flac"


def _audio_profile(**overrides: object) -> dict:
    """The canonical audio-only WAV profile of the 640x360@30 fixture."""
    return {
        "width": W,
        "height": H,
        "fps_rational": [FPS, 1],
        "time_base": [1, 48000],
        "container": WAV,
        "video_codec": "none",
        "video_profile": None,
        "video_level": None,
        "pixel_format": "none",
        "audio_codec": "pcm_s16le",
        "audio_sample_rate": 48000,
        "audio_channel_layout": "stereo",
        "duration_tolerance": 1,
        **overrides,
    }


def _flac_profile() -> dict:
    return _audio_profile(container=FLAC, audio_codec=FLAC)


def _audio_request(tmp_path: Path, *, profile: dict | None = None, window: FrameWindow | None = None):
    from astrid.core.rendering.contracts import RenderProfile, RenderRequest

    request: RenderRequest = _request(tmp_path, window=window)
    return dataclasses.replace(
        request,
        output_name=f"result.{(profile or _audio_profile())['container']}",
        profile=RenderProfile.from_dict(_audio_profile() if profile is None else profile),
    )


def _picture_free_timeline() -> dict:
    """A timeline with nothing but audio: a video render refuses it, a bounce does not."""
    timeline = _timeline()
    timeline["tracks"] = [track for track in timeline["tracks"] if track["kind"] == "audio"]
    timeline["clips"] = [clip for clip in timeline["clips"] if clip["track"] == "a"]
    return timeline


@pytest.mark.parametrize("profile", [_audio_profile(), _flac_profile()], ids=["wav", "flac"])
def test_an_explicit_audio_profile_is_supported_without_a_picture(tmp_path: Path, profile: dict) -> None:
    report = _evaluate(tmp_path, _timeline(), _assets(tmp_path), request=_audio_request(tmp_path, profile=profile))
    assert report.supported, report.reasons
    assert report.features["audio_only"] is True
    assert report.features["audio_ownership"] == "rendered"
    # Nothing of the picture is produced, so no copy path is reported.
    assert report.features["stream_copy"] is False
    assert report.features["concat_copy"] is False


def test_a_picture_free_timeline_is_bounced_but_not_rendered(tmp_path: Path) -> None:
    assets = _assets(tmp_path)
    del assets["assets"]["video"]
    probes = {"audio.wav": _audio_probe()}
    timeline = _picture_free_timeline()
    bounce = _evaluate(tmp_path, timeline, assets, probes=probes, request=_audio_request(tmp_path))
    picture = _evaluate(tmp_path, timeline, assets, probes=probes)

    assert bounce.supported, bounce.reasons
    # The picture render still refuses it: the bounce changes nothing for video.
    assert not picture.supported
    assert any("needs at least one visual media clip" in reason for reason in picture.reasons)


def test_an_audio_bounce_needs_an_audio_clip(tmp_path: Path) -> None:
    assets = _assets(tmp_path)
    del assets["assets"]["audio"]
    report = _evaluate(
        tmp_path, _timeline(include_audio=False), assets,
        probes={"video.mp4": _video_probe()}, request=_audio_request(tmp_path),
    )

    assert not report.supported
    assert any("needs an audio clip" in reason for reason in report.reasons), report.reasons


@pytest.mark.parametrize(
    ("overrides", "field"),
    [
        ({"video_codec": "h264"}, "video_codec"),
        ({"pixel_format": "yuv420p"}, "pixel_format"),
        ({"audio_codec": "aac"}, "audio_codec"),
        ({"audio_sample_rate": 44100}, "audio_sample_rate"),
    ],
)
def test_an_audio_profile_that_claims_picture_or_another_mix_is_refused(
    tmp_path: Path, overrides: dict, field: str
) -> None:
    report = _evaluate(
        tmp_path, _timeline(), _assets(tmp_path),
        request=_audio_request(tmp_path, profile=_audio_profile(**overrides)),
    )

    assert not report.supported
    assert any(field in reason for reason in report.reasons), report.reasons


def test_a_windowed_bounce_cuts_the_mix_at_the_same_samples(tmp_path: Path) -> None:
    request = _audio_request(tmp_path, window=WINDOW)
    report = _evaluate(tmp_path, _timeline(), _assets(tmp_path), request=request)
    assert report.supported, report.reasons
    assert report.features["windows"] is True

    argv = command.build_render_command(request, tmp_path, support_report=report)
    filters = argv[argv.index("-filter_complex") + 1]
    assert "[afull]atrim=start_sample=48000:end_sample=144000,asetpts=PTS-STARTPTS[aout]" in filters


@pytest.mark.parametrize("profile", [_audio_profile(), _flac_profile()], ids=["wav", "flac"])
def test_the_audio_only_command_maps_the_mix_and_no_picture(tmp_path: Path, profile: dict) -> None:
    request = _audio_request(tmp_path, profile=profile)
    report = _evaluate(tmp_path, _timeline(), _assets(tmp_path), request=request)
    argv = command.build_render_command(request, tmp_path, support_report=report)

    assert argv[0] == "ffmpeg"
    filters = argv[argv.index("-filter_complex") + 1]
    # The mix is the one the picture render carries: the silent bed and every
    # audio clip at its timeline position, summed.
    assert "anullsrc=r=48000:cl=stereo,atrim=end_sample=192000[abed]" in filters
    assert "[abed][a0]amix=inputs=2:duration=longest:normalize=0[aout]" in filters
    assert "vout" not in filters and "color=c=black" not in filters
    assert argv[argv.index("-map") + 1] == "[aout]"
    assert argv.count("-map") == 1
    assert "-vn" in argv
    assert "-c:v" not in argv and "libx264" not in argv
    assert argv[argv.index("-c:a") + 1] == profile["audio_codec"]
    # Only the audio sources are opened; the picture is never decoded.
    inputs = [argv[index + 1] for index, token in enumerate(argv) if token == "-i"]
    assert [Path(item).name for item in inputs] == ["audio.wav"]
    assert argv[-1] == str((tmp_path / "outputs" / request.output_name).resolve())


def _streams(path: Path) -> list[tuple[str, str]]:
    payload = json.loads(_probe_field(path, "-show_entries", "stream=codec_type,codec_name", "-of", "json"))
    return sorted((stream["codec_type"], stream["codec_name"]) for stream in payload["streams"])


@needs_ffmpeg
@pytest.mark.parametrize(("profile", "codec"), [(_audio_profile(), "pcm_s16le"), (_flac_profile(), "flac")], ids=["wav", "flac"])
def test_a_bounce_is_one_lossless_audio_stream_with_no_video(tmp_path: Path, profile: dict, codec: str) -> None:
    _write_real_inputs(tmp_path)
    request = _audio_request(tmp_path, profile=profile)

    # The renderer's own protocol path: support, the command, the probe and validation.
    result = ffmpeg_run._protocol_render(request, workspace=tmp_path)

    out = tmp_path / "outputs" / request.output_name
    assert _streams(out) == [("audio", codec)]
    assert result.video.path == f"outputs/{request.output_name}"
    assert result.video.profile.container == profile["container"]
    assert result.audio_ownership.value == "rendered"
    # 4 s on the timeline's own 30 fps clock.
    assert result.video.duration_frames == 120
    assert result.backend_fragments[ffmpeg_run.BACKEND_ID]["render_path"] == "audio_only"


@needs_ffmpeg
def test_a_file_with_picture_cannot_be_declared_an_audio_bounce(tmp_path: Path) -> None:
    from astrid.core.rendering.artifacts import validate_render_result
    from astrid.core.rendering.contracts import AudioOwnership, RenderProfile, RenderResult, VideoArtifact
    from astrid.core.rendering.errors import RendererException

    _write_real_inputs(tmp_path)
    # The default picture render, which writes an MP4 with a video stream.
    subprocess.run(command.build_render_command(_request(tmp_path), tmp_path), check=True, capture_output=True)
    profile = RenderProfile.from_dict(_audio_profile())
    artifact = VideoArtifact.from_file(
        path=tmp_path / "outputs" / "result.mp4", workspace_root=tmp_path,
        profile=profile, duration_frames=120, audio=AudioOwnership.RENDERED,
    )

    with pytest.raises(RendererException, match="video stream"):
        validate_render_result(
            RenderResult(
                schema_version=1, video=artifact, audio_ownership=AudioOwnership.RENDERED,
                backend_fragments={}, normalization=[], logs=[], metadata={},
            ),
            expected_profile=profile,
            workspace_root=tmp_path,
        )


@pytest.mark.parametrize(
    ("inputs", "container", "codec", "output_name"),
    [
        ({"audio_only": True}, WAV, "pcm_s16le", "hype.wav"),
        ({"audio_only": True, "output_name": "mix.flac"}, FLAC, FLAC, "mix.flac"),
        ({"audio_only": True, "profile": _flac_profile()}, FLAC, FLAC, "hype.flac"),
        # An explicit audio profile is a bounce even without the switch.
        ({"profile": _audio_profile()}, WAV, "pcm_s16le", "hype.wav"),
    ],
    ids=["wav", "flac-name", "flac-profile", "profile-only"],
)
def test_admission_names_the_bounce_and_routes_it_to_ffmpeg(
    inputs: dict, container: str, codec: str, output_name: str
) -> None:
    values, _authority = _prepare_managed_render_inputs(
        {"timeline_ref": "main", **inputs}, project="demo", _client=_Runtime()
    )

    assert values["output_name"] == output_name
    assert values["selector"] == "rendering.ffmpeg"
    # The request carries the canonical profile of its container on the
    # timeline's own clock (1920x1080 at 30 fps here); a picture profile's
    # other fields are not kept.
    assert values["profile"] == _audio_profile(
        width=1920, height=1080, container=container, audio_codec=codec
    )


def test_admission_keeps_a_video_render_unchanged() -> None:
    values, _authority = _prepare_managed_render_inputs(
        {"timeline_ref": "main"}, project="demo", _client=_Runtime()
    )

    assert values["output_name"] == "hype.mp4"
    assert "profile" not in values and "selector" not in values


@pytest.mark.parametrize(
    ("inputs", "message"),
    [
        ({"audio_only": True, "selector": "rendering.remotion"}, "rendering.ffmpeg"),
        (
            {
                "audio_only": True,
                "profile": _audio_profile(container="mp4", video_codec="h264", pixel_format="yuv420p", audio_codec="aac"),
            },
            "wav or flac",
        ),
        ({"audio_only": True, "output_name": "mix.mp4"}, "must end in .wav"),
    ],
)
def test_admission_refuses_an_audio_bounce_that_cannot_be_served(inputs: dict, message: str) -> None:
    with pytest.raises(CapabilityValidationError, match=message):
        _prepare_managed_render_inputs({"timeline_ref": "main", **inputs}, project="demo", _client=_Runtime())


def _write_real_inputs(tmp_path: Path) -> None:
    """A real 640x360@30 source and its 48 kHz bed, matching the registry rows."""
    subprocess.run([
        "ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi",
        "-i", f"testsrc2=size={W}x{H}:rate={FPS}:duration={TIMELINE_SECONDS}",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", str(tmp_path / "video.mp4"),
    ], check=True)
    subprocess.run([
        "ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi",
        "-i", f"sine=frequency=440:sample_rate=48000:duration={TIMELINE_SECONDS}",
        "-ac", "2", str(tmp_path / "audio.wav"),
    ], check=True)
    (tmp_path / "timeline.json").write_text(json.dumps(_timeline()), encoding="utf-8")
    (tmp_path / "assets.json").write_text(json.dumps(_assets(tmp_path)), encoding="utf-8")
    (tmp_path / "outputs").mkdir(exist_ok=True)


def _probe_field(path: Path, *args: str) -> str:
    proc = subprocess.run(
        ["ffprobe", "-v", "error", *args, str(path)],
        capture_output=True, text=True,
    )
    assert proc.returncode == 0, f"{proc.args}: {proc.stderr.strip()}"
    return proc.stdout.strip()


@needs_ffmpeg
def test_a_windowed_render_is_exactly_the_requested_range(tmp_path: Path) -> None:
    _write_real_inputs(tmp_path)
    request = _request(tmp_path, window=WINDOW)

    rendered = subprocess.run(command.build_render_command(request, tmp_path),
                              capture_output=True, text=True)
    assert rendered.returncode == 0, rendered.stderr[-2000:]

    out = tmp_path / "outputs" / "result.mp4"
    frames = _probe_field(out, "-select_streams", "v:0", "-count_frames",
                          "-show_entries", "stream=nb_read_frames", "-of", "default=nw=1:nk=1")
    assert int(frames) == WINDOW.duration_frames == 60
    assert _probe_field(out, "-select_streams", "v:0", "-show_entries", "stream=r_frame_rate",
                        "-of", "default=nw=1:nk=1") == f"{FPS}/1"
    duration = float(_probe_field(out, "-show_entries", "format=duration", "-of", "default=nw=1:nk=1"))
    start, end = WINDOW_SECONDS
    assert abs(duration - (end - start)) < 0.1, duration
    # The picture render is untouched by the audio-only bounce: it maps video.
    argv = command.build_render_command(request, tmp_path)
    assert argv[argv.index("-c:v") + 1] == "libx264"
    assert "-vn" not in argv

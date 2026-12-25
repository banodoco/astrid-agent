"""``rendering.ffmpeg`` renders a half-open frame window without Chromium/Remotion.

A window re-encodes the composed picture and the mixed audio cut to
``[start_frame, end_frame)`` and restarts both clocks at zero, so
``astrid timelines render --range START END`` is served by plain ffmpeg.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

from astrid.core.rendering.contracts import FrameWindow
from astrid.packs.rendering.rendering.renderers.ffmpeg import command
from tests.packs.rendering.test_ffmpeg_support import (
    _assets,
    _evaluate,
    _request,
    _timeline,
)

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

"""rendering.ffmpeg stream-copies a conformant cut list and falls back to the filter graph otherwise."""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from astrid.core.timeline.duration import timeline_duration_frames
from astrid.packs.rendering.rendering.renderers.ffmpeg import command
from astrid.packs.rendering.rendering.renderers.ffmpeg import run as ffmpeg_run
from tests.packs.rendering.test_ffmpeg_sdk_shapes import _sdk_cut_list, _write_inputs

pytestmark = pytest.mark.skipif(
    not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="ffmpeg is absent"
)

W, H, FPS = 320, 180, 24


def _clip(path: Path, index: int, frames: int, size: str = f"{W}x{H}") -> None:
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
         f"testsrc2=size={size}:rate={FPS},hue=h={index * 25}", "-frames:v", str(frames),
         "-c:v", "libx264", "-preset", "veryfast", "-g", "12", "-pix_fmt", "yuv420p",
         "-movflags", "+faststart", str(path)],
        check=True,
    )


def _fixture(tmp_path: Path, counts: list[int], odd: int | None = None):
    sources = {}
    for index, frames in enumerate(counts):
        path = tmp_path / f"v{index}.mp4"
        size = "160x90" if index == odd else f"{W}x{H}"
        _clip(path, index, frames, size)
        sources[f"v{index}"] = {
            "file": path.name, "type": "video/mp4", "duration": frames / FPS,
            "resolution": size, "fps": FPS,
        }
    total = sum(counts)
    wav = tmp_path / "music.wav"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
         f"sine=frequency=440:duration={total / FPS + 1}", "-ar", "48000", str(wav)],
        check=True,
    )
    sources["music"] = {"file": wav.name, "type": "audio/wav", "duration": total / FPS + 1}
    timeline = _sdk_cut_list(FPS, counts)
    timeline["theme_overrides"] = {"visual": {"canvas": {"width": W, "height": H, "fps": FPS}}}
    for clip in timeline["clips"]:
        clip["asset"] = clip["id"]
        if clip["clipType"] == "media":
            clip["from"] = 0
            clip["to"] = clip["hold"] if "hold" in clip else clip["to"]
    return _write_inputs(tmp_path, timeline, sources), timeline, total


def _render(tmp_path: Path, request) -> tuple[list[str], Path]:
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    argv = command.build_render_command(request, tmp_path, scratch_dir=scratch)
    subprocess.run(argv, check=True, capture_output=True)
    return argv, tmp_path / "outputs" / "out.mp4"


def _stream_md5(path: Path) -> str:
    return subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(path), "-map", "0:v", "-c", "copy", "-bsf:v",
         "h264_metadata=colour_primaries=1:transfer_characteristics=1:matrix_coefficients=1:video_full_range_flag=0",
         "-f", "md5", "-"],
        check=True, capture_output=True, text=True,
    ).stdout.strip()


def _concat_source_md5(tmp_path: Path, n: int) -> str:
    lst = tmp_path / "ref.ffconcat"
    lst.write_text("".join(f"file '{tmp_path / f'v{i}.mp4'}'\n" for i in range(n)), encoding="utf-8")
    return subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "concat", "-safe", "0", "-i", str(lst), "-map", "0:v",
         "-c", "copy", "-bsf:v",
         "h264_metadata=colour_primaries=1:transfer_characteristics=1:matrix_coefficients=1:video_full_range_flag=0",
         "-f", "md5", "-"],
        check=True, capture_output=True, text=True,
    ).stdout.strip()


def _frames_and_audio(path: Path) -> tuple[int, float | None, float, str | None]:
    info = json.loads(subprocess.run(
        ["ffprobe", "-v", "error", "-count_frames", "-show_entries",
         "stream=codec_type,nb_read_frames,duration,color_space,color_primaries,color_transfer:format=duration",
         "-of", "json", str(path)],
        check=True, capture_output=True, text=True,
    ).stdout)
    video = next(s for s in info["streams"] if s["codec_type"] == "video")
    audio = next((s for s in info["streams"] if s["codec_type"] == "audio"), None)
    return (int(video["nb_read_frames"]), float(audio["duration"]) if audio else None,
            float(video["duration"]), video.get("color_space"))


def test_conformant_cut_list_is_stream_copied(tmp_path: Path) -> None:
    counts = [30, 24, 36, 12, 48, 24, 24, 30, 18, 24, 36]
    request, timeline, total = _fixture(tmp_path, counts)
    assert timeline_duration_frames(timeline, FPS) == total

    argv, out = _render(tmp_path, request)

    assert argv[argv.index("-c:v") + 1] == "copy"
    assert "concat" in argv
    frames, audio_duration, video_duration, colour = _frames_and_audio(out)
    assert frames == total
    assert audio_duration is not None and audio_duration >= total / FPS - 0.05
    assert colour == "bt709"
    # No re-encode: the output's packets are the sources' packets, concatenated.
    assert _stream_md5(out) == _concat_source_md5(tmp_path, len(counts))


def test_protocol_render_probes_each_input_once_and_reuses_support(tmp_path: Path, monkeypatch) -> None:
    counts = [30, 24, 36, 12, 48, 24, 24, 30, 18, 24, 36]
    request, _timeline, _total = _fixture(tmp_path, counts)
    real_probe = ffmpeg_run.ffprobe_metadata_strict
    real_support = ffmpeg_run.strict_support
    calls: list[Path] = []
    support_calls = 0

    def counted(path):
        calls.append(Path(path).resolve())
        return real_probe(path)

    def counted_support(*args, **kwargs):
        nonlocal support_calls
        support_calls += 1
        return real_support(*args, **kwargs)

    monkeypatch.setattr(ffmpeg_run, "ffprobe_metadata_strict", counted)
    monkeypatch.setattr(ffmpeg_run, "strict_support", counted_support)
    monkeypatch.setattr(ffmpeg_run.remotion_backend, "_render_provenance_payload", lambda **_kw: {})
    monkeypatch.setattr(ffmpeg_run.remotion_backend, "_effective_registry_state", lambda *_a, **_kw: None)

    ffmpeg_run._protocol_render(request, workspace=tmp_path)

    inputs = {(tmp_path / f"v{i}.mp4").resolve() for i in range(len(counts))}
    inputs.add((tmp_path / "music.wav").resolve())
    output = (tmp_path / "outputs/out.mp4").resolve()
    assert set(calls) == inputs | {output}
    assert all(calls.count(path) == 1 for path in inputs)
    assert calls.count(output) == 1  # output validation remains fresh
    assert support_calls == 1


def test_protocol_render_reprobes_changed_clip_on_next_render(tmp_path: Path, monkeypatch) -> None:
    request, _timeline, _total = _fixture(tmp_path, [24] * 11)
    real_probe = ffmpeg_run.ffprobe_metadata_strict
    calls: list[Path] = []

    def counted(path):
        calls.append(Path(path).resolve())
        return real_probe(path)

    monkeypatch.setattr(ffmpeg_run, "ffprobe_metadata_strict", counted)
    monkeypatch.setattr(ffmpeg_run.remotion_backend, "_render_provenance_payload", lambda **_kw: {})
    monkeypatch.setattr(ffmpeg_run.remotion_backend, "_effective_registry_state", lambda *_a, **_kw: None)
    ffmpeg_run._protocol_render(request, workspace=tmp_path)
    changed = (tmp_path / "v0.mp4").resolve()
    _clip(changed, 7, 24)
    ffmpeg_run._protocol_render(request, workspace=tmp_path)

    assert calls.count(changed) == 2


def test_a_different_size_falls_back_to_the_filter_graph(tmp_path: Path) -> None:
    counts = [24, 24, 24]
    request, _timeline, total = _fixture(tmp_path, counts, odd=1)

    argv, out = _render(tmp_path, request)

    assert argv[argv.index("-c:v") + 1] == "libx264"
    assert "concat" not in argv[: argv.index("-i") + 1]
    frames, audio_duration, _vd, _c = _frames_and_audio(out)
    assert frames == total
    assert audio_duration is not None


def test_a_trimmed_clip_falls_back(tmp_path: Path) -> None:
    request, timeline, _total = _fixture(tmp_path, [24, 24])
    clip = next(c for c in timeline["clips"] if c["id"] == "v0")
    clip["from"] = 0.5
    clip["to"] = 0.5 + 1.0
    clip["hold"] = 1.0
    (tmp_path / "timeline.json").write_text(json.dumps(timeline), encoding="utf-8")

    argv, _out = _render(tmp_path, request)

    assert argv[argv.index("-c:v") + 1] == "libx264"


def test_protocol_render_reports_its_path(tmp_path: Path, monkeypatch) -> None:
    # Provenance needs the installed Remotion composition package; it is not under test here.
    monkeypatch.setattr(
        ffmpeg_run.remotion_backend, "_render_provenance_payload", lambda **_kw: {}
    )
    monkeypatch.setattr(
        ffmpeg_run.remotion_backend, "_effective_registry_state", lambda *_a, **_kw: None
    )
    request, _timeline, total = _fixture(tmp_path, [24, 24, 24])
    result = ffmpeg_run._protocol_render(request, workspace=tmp_path)
    fragment = result.backend_fragments["rendering.ffmpeg"]
    assert fragment["render_path"] == "concat_copy"
    assert any("concat_copy" in line for line in result.logs)
    assert result.video.duration_frames == total


def test_support_child_probe_evidence_is_reused_by_render_child(tmp_path: Path, monkeypatch) -> None:
    from dataclasses import replace

    request, _timeline, _total = _fixture(tmp_path, [24, 24])
    real_probe = ffmpeg_run.ffprobe_metadata_strict
    calls: list[Path] = []

    def counted(path):
        calls.append(Path(path).resolve())
        return real_probe(path)

    monkeypatch.setattr(ffmpeg_run, "ffprobe_metadata_strict", counted)
    monkeypatch.setattr(ffmpeg_run.remotion_backend, "_render_provenance_payload", lambda **kw: {})
    report = ffmpeg_run.support(request, workspace=tmp_path)
    # Round-trip exactly as the support response and next protocol request do.
    evidence = json.loads(json.dumps(report.features.get("input_probes_json", "[]")))
    request = replace(request, backend_config={ffmpeg_run.BACKEND_ID: {"input_probes_json": evidence} if evidence != "[]" else {}})
    ffmpeg_run._protocol_render(request, workspace=tmp_path)
    inputs = {(tmp_path / name).resolve() for name in ("v0.mp4", "v1.mp4", "music.wav")}
    assert all(calls.count(path) == 1 for path in inputs)

    # A file changed after admission must be freshly probed in the render child.
    changed = (tmp_path / "v0.mp4").resolve()
    _clip(changed, 7, 24)
    ffmpeg_run._protocol_render(request, workspace=tmp_path)
    assert calls.count(changed) == 2
    assert calls.count((tmp_path / "v1.mp4").resolve()) == 1

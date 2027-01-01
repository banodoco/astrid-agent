from __future__ import annotations

import copy
import dataclasses
import importlib
import json
import math
import shutil
import struct
import subprocess
import zlib
from pathlib import Path
from unittest import mock

import pytest

from astrid.core.media import MediaProbe
from astrid.core.rendering.contracts import (
    SCHEMA_VERSION,
    AudioOwnership,
    FrameWindow,
    RenderRequest,
    RenderResult,
)
from astrid.packs.rendering.rendering.renderers.ffmpeg import audio_reactive_colour, command
from astrid.packs.rendering.rendering.renderers.ffmpeg import run as ffmpeg
from astrid.packs.rendering.rendering.renderers.ffmpeg.support import support as evaluate_support

support_module = importlib.import_module(
    "astrid.packs.rendering.rendering.renderers.ffmpeg.support"
)


def _timeline(*, include_audio: bool = True, duration: float = 4.0) -> dict:
    tracks = [{"id": "v", "kind": "visual", "label": "Video"}]
    clips = [
        {
            "id": "video",
            "at": 0,
            "track": "v",
            "clipType": "media",
            "asset": "video",
            "from": 0,
            "to": duration,
            "speed": 1,
            "volume": 0,
        }
    ]
    if include_audio:
        tracks.append(
            {
                "id": "a",
                "kind": "audio",
                "label": "Audio",
                "volume": 0.5,
            }
        )
        clips.append(
            {
                "id": "audio",
                "at": 0,
                "track": "a",
                "clipType": "media",
                "asset": "audio",
                "from": 0,
                "to": duration,
                "speed": 1,
                "volume": 0.4,
            }
        )
    return {
        "theme": "banodoco-default",
        "theme_overrides": {
            "visual": {"canvas": {"width": 640, "height": 360, "fps": 30}}
        },
        "tracks": tracks,
        "clips": clips,
    }


def _assets(tmp_path: Path, *, duration: float = 4.0) -> dict:
    return {
        "assets": {
            "video": {
                "file": "video.mp4",
                "type": "video/mp4",
                "duration": duration,
                "resolution": "640x360",
                "fps": 30,
            },
            "audio": {
                "file": "audio.wav",
                "type": "audio/wav",
                "duration": duration,
            },
        }
    }


def _video_probe(*, audio: bool = False, duration: float = 4.0) -> MediaProbe:
    return MediaProbe(
        duration_seconds=duration,
        width=640,
        height=360,
        fps=30,
        time_base=(1, 15360),
        resolution="640x360",
        video_codec="h264",
        pixel_format="yuv420p",
        audio_codec="aac" if audio else None,
        video_stream_present=True,
        audio_stream_present=audio,
    )


def _audio_probe(*, duration: float = 4.0, present: bool = True) -> MediaProbe:
    return MediaProbe(
        duration_seconds=duration,
        audio_codec="pcm_s16le" if present else None,
        video_stream_present=False,
        audio_stream_present=present,
    )


def _alpha_png(width: int, height: int, *, alpha: int | None = 128) -> bytes:
    def chunk(kind: bytes, payload: bytes) -> bytes:
        return (struct.pack(">I", len(payload)) + kind + payload +
                struct.pack(">I", zlib.crc32(kind + payload) & 0xFFFFFFFF))
    colour_type = 6 if alpha is not None else 2
    pixel = bytes((255, 0, 0, alpha)) if alpha is not None else bytes((255, 0, 0))
    rows = b"".join(b"\x00" + pixel * width for _ in range(height))
    return (b"\x89PNG\r\n\x1a\n" +
            chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, colour_type, 0, 0, 0)) +
            chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b""))


def _png_overlay_timeline(duration: float = 4.0) -> dict:
    data = _timeline(duration=duration)
    data["tracks"].insert(0, {"id": "overlay", "kind": "visual", "label": "Overlay"})
    data["clips"].insert(0, {
        "id": "overlay", "at": 0, "track": "overlay", "clipType": "media",
        "asset": "overlay", "hold": duration,
    })
    return data


def _request(
    tmp_path: Path,
    *,
    audio: AudioOwnership | None = None,
    window: FrameWindow | None = None,
) -> RenderRequest:
    return RenderRequest(
        schema_version=SCHEMA_VERSION,
        timeline_path=str(tmp_path / "timeline.json"),
        assets_registry_path=str(tmp_path / "assets.json"),
        output_name="result.mp4",
        window=window,
        audio=audio,
        backend_config={ffmpeg.BACKEND_ID: {}},
    )


def _evaluate(
    tmp_path: Path,
    timeline_data: dict,
    assets: dict,
    *,
    probes: dict[str, MediaProbe] | None = None,
    missing_files: set[str] | None = None,
    which=None,
    request: RenderRequest | None = None,
    asset_bytes: dict[str, bytes] | None = None,
):
    missing = missing_files or set()
    for entry in assets.get("assets", {}).values():
        file_value = entry.get("file")
        if isinstance(file_value, str) and file_value not in missing:
            (tmp_path / file_value).write_bytes((asset_bytes or {}).get(file_value, b"source"))
    (tmp_path / "timeline.json").write_text(
        json.dumps(timeline_data),
        encoding="utf-8",
    )
    (tmp_path / "assets.json").write_text(json.dumps(assets), encoding="utf-8")
    probe_map = probes or {
        "video.mp4": _video_probe(),
        "audio.wav": _audio_probe(),
    }

    return evaluate_support(
        request or _request(tmp_path),
        timeline_data,
        assets,
        probe=lambda path: probe_map[Path(path).name],
        which=which or (lambda binary: f"/usr/bin/{binary}"),
    )


def _build_command(tmp_path: Path, timeline_data: dict, assets: dict) -> list[str]:
    _evaluate(tmp_path, timeline_data, assets)
    return command.build_render_command(_request(tmp_path), tmp_path)


def test_empty_default_visual_track_is_not_a_reason(tmp_path: Path) -> None:
    # A visual track with no clips and default track semantics draws nothing.
    timeline_data = _timeline()
    timeline_data["tracks"].insert(0, {"id": "empty", "kind": "visual", "label": "Empty"})

    report = _evaluate(tmp_path, timeline_data, _assets(tmp_path))

    assert report.supported is True
    assert report.reasons == []
    # The command builder reads clips, so the empty track adds nothing to it.
    with_empty = command.build_render_command(_request(tmp_path), tmp_path)
    without = _build_command(tmp_path, _timeline(), _assets(tmp_path))
    assert with_empty == without


@pytest.mark.parametrize(
    ("semantics", "reason"),
    [({"opacity": 0.5}, "non-default opacity"), ({"scale": 2}, "visual transform semantics"),
     ({"blendMode": "screen"}, "visual transform semantics")],
)
def test_empty_visual_track_with_non_default_semantics_is_still_refused(
    tmp_path: Path, semantics: dict, reason: str
) -> None:
    timeline_data = _timeline()
    timeline_data["tracks"].insert(0, {"id": "empty", "kind": "visual", "label": "Empty", **semantics})

    report = _evaluate(tmp_path, timeline_data, _assets(tmp_path))

    assert report.supported is False
    assert any("'empty'" in item and reason in item for item in report.reasons)


def _lavfi(tmp_path: Path, name: str, *args: str) -> Path:
    path = tmp_path / name
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *args, str(path)], check=True)
    return path


def _mean_colour(video: Path, at: str) -> tuple[int, int, int]:
    frame = subprocess.run(
        ["ffmpeg", "-loglevel", "error", "-ss", at, "-i", str(video), "-frames:v", "1", "-vf", "scale=1:1",
         "-f", "rawvideo", "-pix_fmt", "rgb24", "-"], capture_output=True, check=True).stdout
    return (frame[0], frame[1], frame[2])


def test_a_render_tail_ffmpeg_would_drop_is_refused(tmp_path: Path) -> None:
    # Remotion renders past the authored end into app.astrid_render_clock's tail; ffmpeg ends at the authored extent.
    timeline_data = _timeline()
    timeline_data["app"] = {"astrid_render_clock": {
        "authored_duration_frames": 120, "render_duration_frames": 150,
        "tail": {"policy": "unmapped_excess_rendered_region", "source_asset": "video", "start_frame": 120,
                 "end_frame": 150, "source_start_frame": 120, "source_end_frame": 150},
    }}

    report = _evaluate(tmp_path, timeline_data, _assets(tmp_path))

    assert report.supported is False
    assert any("app.astrid_render_clock" in reason for reason in report.reasons)


def test_a_source_window_ffmpeg_does_not_apply_is_refused(tmp_path: Path) -> None:
    # Remotion trims the film to metadata.source_window_* and takes its length from metadata.duration_seconds.
    timeline_data = _timeline()
    timeline_data["metadata"] = {"source_window_start_seconds": 1.0, "source_window_end_seconds": 3.0, "duration_seconds": 2.0}

    report = _evaluate(tmp_path, timeline_data, _assets(tmp_path))

    assert report.supported is False
    assert any("metadata.source_window_end_seconds, metadata.source_window_start_seconds" in reason for reason in report.reasons)


def _theme_request(tmp_path: Path, theme: dict | None) -> RenderRequest:
    config: dict = {ffmpeg.BACKEND_ID: {}}
    if theme is not None:
        (tmp_path / "theme.json").write_text(json.dumps(theme), encoding="utf-8")
        config["rendering.remotion"] = {"theme_path": str(tmp_path / "theme.json")}
    return dataclasses.replace(_request(tmp_path), backend_config=config)


def _theme(width: int, height: int, fps: int = 30) -> dict:
    from astrid.core.theme import builtin_theme

    theme = builtin_theme()
    theme["id"] = "portrait"
    theme["visual"]["canvas"] = {"width": width, "height": height, "fps": fps}
    return theme


def test_a_resolved_theme_canvas_ffmpeg_would_not_draw_on_is_refused(tmp_path: Path) -> None:
    # Remotion falls back to the resolved theme's canvas when the timeline overrides none; ffmpeg falls back to 1920x1080@30.
    timeline_data = _timeline()
    del timeline_data["theme_overrides"]

    report = _evaluate(tmp_path, timeline_data, _assets(tmp_path), request=_theme_request(tmp_path, _theme(1080, 1920)))

    assert report.supported is False
    assert any("resolved theme 'portrait' declares 1080x1920 at 30 fps" in reason for reason in report.reasons)


def test_a_theme_canvas_matching_ffmpegs_is_not_a_reason_and_an_override_wins(tmp_path: Path) -> None:
    timeline_data = _timeline()
    del timeline_data["theme_overrides"]
    same = _evaluate(tmp_path, timeline_data, _assets(tmp_path), request=_theme_request(tmp_path, _theme(1920, 1080)))
    assert not any("resolved theme" in reason for reason in same.reasons)
    builtin = _evaluate(tmp_path, timeline_data, _assets(tmp_path), request=_theme_request(tmp_path, None))
    assert not any("resolved theme" in reason for reason in builtin.reasons)
    # The timeline's own canvas is what Remotion uses first, so the theme's other canvas is irrelevant.
    overridden = _evaluate(tmp_path, _timeline(), _assets(tmp_path), request=_theme_request(tmp_path, _theme(1080, 1920)))
    assert not any("resolved theme" in reason for reason in overridden.reasons)


def test_composed_occurrence_projection_renders_with_ffmpeg(tmp_path: Path) -> None:
    """The Runtime's render projection of a shot occurrence, rendered by real ffmpeg.

    The projection keeps the occurrence's parent host track (S1, now empty),
    the parent's audio track (A1) and adds the shot's own picture track (V2).
    """
    assert shutil.which("ffmpeg") and shutil.which("ffprobe"), "this test runs real ffmpeg"
    size = "size=320x180:rate=30:duration=2"
    codec = ("-c:v", "libx264", "-pix_fmt", "yuv420p")
    _lavfi(tmp_path, "marker.mp4", "-f", "lavfi", "-i", f"color=c=0xe8452c:{size}", *codec)
    _lavfi(tmp_path, "scene.mp4", "-f", "lavfi", "-i", f"color=c=0x2c84e8:{size}", *codec)
    _lavfi(tmp_path, "tone.wav", "-f", "lavfi", "-i", "sine=frequency=440:duration=4")
    registry = {"assets": {
        "marker": {"file": "marker.mp4", "type": "video/mp4", "duration": 2.0, "resolution": "320x180", "fps": 30},
        "scene": {"file": "scene.mp4", "type": "video/mp4", "duration": 2.0, "resolution": "320x180", "fps": 30},
        "tone": {"file": "tone.wav", "type": "audio/wav", "duration": 4.0},
    }}
    media = {"clipType": "media", "speed": 1, "from": 0, "to": 2}
    timeline_data = {
        "theme": "banodoco-default",
        "theme_overrides": {"visual": {"canvas": {"width": 320, "height": 180, "fps": 30}}},
        "tracks": [
            {"id": "S1", "kind": "visual", "label": "S1"},
            {"id": "A1", "kind": "audio", "label": "A1"},
            {"id": "V2", "kind": "visual", "label": "V2"},
        ],
        "clips": [
            {**media, "id": "occ:m", "at": 0, "track": "V2", "asset": "marker"},
            {**media, "id": "occ:v", "at": 2, "track": "V2", "asset": "scene"},
            {"id": "tone", "at": 0, "track": "A1", "clipType": "media", "asset": "tone", "from": 0, "to": 4,
             "speed": 1, "volume": 1},
        ],
    }
    (tmp_path / "timeline.json").write_text(json.dumps(timeline_data), encoding="utf-8")
    (tmp_path / "assets.json").write_text(json.dumps(registry), encoding="utf-8")

    result = ffmpeg._protocol_render(_request(tmp_path), workspace=tmp_path)

    output = tmp_path / result.video.path
    streams = json.loads(subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "stream=codec_type,codec_name", "-of", "json", str(output)],
        capture_output=True, check=True, text=True).stdout)["streams"]
    assert {(item["codec_type"], item["codec_name"]) for item in streams} == {("video", "h264"), ("audio", "aac")}
    # The first picture is the marker clip (red), the second the scene clip (blue).
    red, _, blue = _mean_colour(output, "0.5")
    assert red > blue
    red, _, blue = _mean_colour(output, "3")
    assert blue > red


def test_supported_report_exposes_request_specific_evidence(tmp_path: Path) -> None:
    report = _evaluate(tmp_path, _timeline(), _assets(tmp_path))

    assert report.supported is True
    assert report.reasons == []
    assert report.alternatives == []
    assert report.features["whole_media"] is True
    assert report.features["stream_copy"] is True
    assert report.features["audio_reactive_colour"] is False
    assert report.features["audio_ownership"] == "rendered"


def test_compiled_still_image_uses_declared_window_when_probe_has_no_duration(
    tmp_path: Path,
) -> None:
    """A compiled still has finite render evidence despite no intrinsic duration."""
    timeline_data = _timeline(include_audio=False, duration=2.0)
    timeline_data["clips"][0]["asset"] = "plate"
    assets = {
        "assets": {
            "plate": {
                "file": "plate.png",
                "type": "image",
                "duration": 2.0,
            }
        }
    }
    still_probe = MediaProbe(
        duration_seconds=None,
        width=640,
        height=360,
        video_codec="png",
        video_stream_present=True,
        audio_stream_present=False,
    )

    report = _evaluate(
        tmp_path,
        timeline_data,
        assets,
        probes={"plate.png": still_probe},
    )
    assert report.supported is True

    argv = command.build_render_command(_request(tmp_path), tmp_path)
    image_index = argv.index(str((tmp_path / "plate.png").resolve()))
    assert argv[image_index - 5 : image_index] == [
        "-loop",
        "1",
        "-t",
        "2.000000",
        "-i",
    ]


def test_support_accepts_canvas_sized_alpha_png_overlay(tmp_path: Path) -> None:
    timeline_data = _png_overlay_timeline()
    assets = _assets(tmp_path)
    assets["assets"]["overlay"] = {
        "file": "overlay.png", "type": "image/png", "resolution": "640x360"
    }
    probes = {
        "video.mp4": _video_probe(), "audio.wav": _audio_probe(),
        "overlay.png": MediaProbe(width=640, height=360, video_codec="png",
                                   pixel_format="rgba", video_stream_present=True,
                                   audio_stream_present=False),
    }
    report = _evaluate(tmp_path, timeline_data, assets, probes=probes,
                       asset_bytes={"overlay.png": _alpha_png(640, 360)})
    assert report.supported is True
    assert report.features["static_image_overlay"] is True
    assert report.features["stream_copy"] is False


@pytest.mark.parametrize("mutation", ["opaque", "wrong_size", "short_hold", "wrong_order"])
def test_png_overlay_supports_layered_shapes(tmp_path: Path, mutation: str) -> None:
    timeline_data = _png_overlay_timeline()
    assets = _assets(tmp_path)
    assets["assets"]["overlay"] = {
        "file": "overlay.png", "type": "image/png", "resolution": "640x360"
    }
    width, height = (320, 360) if mutation == "wrong_size" else (640, 360)
    if mutation == "short_hold":
        timeline_data["clips"][0]["hold"] = 3.5
    elif mutation == "wrong_order":
        timeline_data["tracks"][0], timeline_data["tracks"][1] = timeline_data["tracks"][1], timeline_data["tracks"][0]
    probes = {
        "video.mp4": _video_probe(), "audio.wav": _audio_probe(),
        "overlay.png": MediaProbe(width=width, height=height, video_codec="png",
                                   pixel_format="rgba", video_stream_present=True,
                                   audio_stream_present=False),
    }
    report = _evaluate(tmp_path, timeline_data, assets, probes=probes,
                       asset_bytes={"overlay.png": _alpha_png(width, height, alpha=None if mutation == "opaque" else 128)})
    assert report.supported is True


def test_png_overlay_command_preserves_current_text_audio_input_order(tmp_path: Path) -> None:
    timeline_data = _png_overlay_timeline()
    assets = _assets(tmp_path)
    assets["assets"]["overlay"] = {
        "file": "overlay.png", "type": "image/png", "resolution": "640x360"
    }
    _evaluate(tmp_path, timeline_data, assets,
              probes={"video.mp4": _video_probe(), "audio.wav": _audio_probe(),
                      "overlay.png": MediaProbe(width=640, height=360,
                                                 video_codec="png", pixel_format="rgba",
                                                 video_stream_present=True,
                                                 audio_stream_present=False)},
              asset_bytes={"overlay.png": _alpha_png(640, 360)})
    argv = command.build_render_command(_request(tmp_path), tmp_path)
    filters = argv[argv.index("-filter_complex") + 1]
    assert "concat=n=1:v=1:a=0[vbase]" in filters
    assert "format=rgba[voverlay]" in filters
    assert "[vbase][voverlay]overlay=0:0:format=auto[vout]" in filters
    assert argv[argv.index("-c:v") + 1] == "libx264"


@pytest.mark.parametrize(
    ("case", "reason"),
    [
        ("unknown_track_kind", "unsupported kind"),
        ("unknown_clip_kind", "unsupported clip kind"),
        ("unknown_track", "unknown track"),
        ("invalid_bounds", "positive source bounds"),
        ("source_bound", "exceeds"),
        ("visual_overlap", "Visual overlap"),
        ("speed", "unsupported speed"),
        ("transform", "unsupported transforms"),
        ("track_transform", "transform semantics"),
        ("crop", "unsupported crop"),
        ("effects", "unsupported effects"),
        ("transition", "unsupported transition"),
        ("opacity", "non-default opacity"),
        ("discarded_visual_audio", "embedded audio"),
        ("missing_source", "source is missing"),
        ("missing_video_stream", "no video stream"),
        ("missing_audio_stream", "no audio stream"),
        ("missing_binary", "required binary is unavailable"),
        # A window this renderer cannot honour exactly is still refused; a
        # window it can honour is served by re-encoding the cut (see
        # test_ffmpeg_window_support.py).
        ("window_rate", "but the timeline renders at 30 fps"),
        ("window_beyond_clock", "beyond the timeline's"),
    ],
)
def test_support_fails_closed_for_every_unsupported_semantic(
    tmp_path: Path,
    case: str,
    reason: str,
) -> None:
    timeline_data = _timeline()
    assets = _assets(tmp_path)
    probes = {
        "video.mp4": _video_probe(),
        "audio.wav": _audio_probe(),
    }
    missing_files: set[str] = set()
    which = lambda binary: f"/usr/bin/{binary}"
    request = _request(tmp_path)

    if case == "unknown_track_kind":
        timeline_data["tracks"][1]["kind"] = "captions"
    elif case == "unknown_clip_kind":
        timeline_data["clips"][0]["clipType"] = "text-card"
    elif case == "unknown_track":
        timeline_data["clips"][0]["track"] = "missing"
    elif case == "invalid_bounds":
        timeline_data["clips"][0]["to"] = 0
    elif case == "source_bound":
        timeline_data["clips"][0]["to"] = 5
    elif case == "visual_gap":
        timeline_data["clips"][0]["at"] = 0.25
    elif case == "visual_overlap":
        timeline_data["clips"][0]["to"] = 2
        timeline_data["clips"].append(
            {
                **copy.deepcopy(timeline_data["clips"][0]),
                "id": "video_2",
                "at": 1.5,
                "from": 2,
                "to": 4,
            }
        )
    elif case == "speed":
        timeline_data["clips"][0]["speed"] = 1.25
    elif case == "transform":
        timeline_data["clips"][0]["x"] = 10
    elif case == "track_transform":
        timeline_data["tracks"][0]["scale"] = 1.2
    elif case == "crop":
        timeline_data["clips"][0]["cropTop"] = 10
    elif case == "effects":
        timeline_data["clips"][0]["effects"] = {"fade_in": 0.2}
    elif case == "transition":
        timeline_data["clips"][0]["transition"] = {"type": "fade"}
    elif case == "opacity":
        timeline_data["clips"][0]["opacity"] = 0.5
    elif case == "discarded_visual_audio":
        timeline_data["clips"][0]["volume"] = 1
        probes["video.mp4"] = _video_probe(audio=True)
    elif case == "missing_source":
        missing_files.add("video.mp4")
    elif case == "missing_video_stream":
        probes["video.mp4"] = _audio_probe()
    elif case == "missing_audio_stream":
        probes["audio.wav"] = _audio_probe(present=False)
    elif case == "missing_binary":
        which = lambda binary: None if binary == "ffmpeg" else "/usr/bin/ffprobe"
    elif case == "window_rate":
        request = _request(
            tmp_path,
            window=FrameWindow(start_frame=0, end_frame=24, fps_rational=(24, 1)),
        )
    elif case == "window_beyond_clock":
        request = _request(
            tmp_path,
            window=FrameWindow(start_frame=0, end_frame=600, fps_rational=(30, 1)),
        )

    report = _evaluate(
        tmp_path,
        timeline_data,
        assets,
        probes=probes,
        missing_files=missing_files,
        which=which,
        request=request,
    )

    assert report.supported is False
    assert any(reason in item for item in report.reasons)
    assert report.alternatives == ["rendering.remotion"]
    assert all("." in backend for backend in report.alternatives)


@pytest.mark.parametrize(
    ("target", "value"),
    [
        ("track", -0.1),
        ("track", 1.1),
        ("clip", -0.1),
    ],
)
def test_support_rejects_malformed_gains(
    tmp_path: Path,
    target: str,
    value: float,
) -> None:
    timeline_data = _timeline()
    if target == "track":
        timeline_data["tracks"][1]["volume"] = value
    else:
        timeline_data["clips"][1]["volume"] = value

    report = _evaluate(tmp_path, timeline_data, _assets(tmp_path))

    assert report.supported is False
    assert any("between 0 and 1" in reason for reason in report.reasons)


def test_track_and_clip_gain_multiply_into_filter(tmp_path: Path) -> None:
    argv = _build_command(tmp_path, _timeline(), _assets(tmp_path))
    filters = argv[argv.index("-filter_complex") + 1]

    assert "volume=0.200000" in filters


@pytest.mark.parametrize(("muted", "clip_volume"), [(True, 0.9), (False, 0.0)])
def test_track_mute_and_clip_zero_force_silence(
    tmp_path: Path,
    muted: bool,
    clip_volume: float,
) -> None:
    timeline_data = _timeline()
    timeline_data["tracks"][1]["muted"] = muted
    timeline_data["clips"][1]["volume"] = clip_volume

    argv = _build_command(tmp_path, timeline_data, _assets(tmp_path))
    filters = argv[argv.index("-filter_complex") + 1]

    assert "volume=0.000000" in filters


def test_non_overlapping_audio_clips_concat_with_positional_silence(
    tmp_path: Path,
) -> None:
    timeline_data, assets = _cr7_fixture(tmp_path)
    timeline_data["clips"][1]["to"] = 1
    timeline_data["clips"].append(
        {
            **copy.deepcopy(timeline_data["clips"][1]),
            "id": "audio_2",
            "at": 2,
            "from": 1,
            "to": 3,
        }
    )

    samples = _cr7_render(tmp_path, timeline_data, assets)
    assert _cr7_amplitude(samples, 400, 0.2, 0.4) == pytest.approx(0.02, abs=0.005)
    assert _cr7_amplitude(samples, 400, 0.7, 0.9) == pytest.approx(0.04, abs=0.005)
    assert _cr7_amplitude(samples, 400, 2.2, 2.4) == pytest.approx(0.04, abs=0.005)
    assert _cr7_peak(samples, 1.2, 1.8) < 0.005
    assert len(samples) / _CR7_RATE == pytest.approx(4, abs=0.025)


def test_overlapping_audio_clips_are_supported_and_mixed(tmp_path: Path) -> None:
    """Plan 136 SWN-10: overlapping audio is no longer refused; the clips
    are summed at their timeline positions (the overlap SWN-9 mixes)."""
    timeline_data = _timeline()
    timeline_data["clips"][1]["to"] = 2
    timeline_data["clips"].append(
        {
            **copy.deepcopy(timeline_data["clips"][1]),
            "id": "audio_2",
            "at": 1.5,
            "from": 2,
            "to": 4,
        }
    )

    report = _evaluate(tmp_path, timeline_data, _assets(tmp_path))
    argv = command.build_render_command(_request(tmp_path), tmp_path)
    filters = argv[argv.index("-filter_complex") + 1]

    assert report.supported is True, report.reasons
    assert not any("Overlapping audio" in reason for reason in report.reasons)
    assert "adelay=delays=0S:all=1[a0]" in filters
    assert "adelay=delays=72000S:all=1[a1]" in filters
    # audio_2 ends at 3.5 s, inside the 4 s picture: nothing is padded.
    assert "anullsrc=r=48000:cl=stereo,atrim=end_sample=192000[abed]" in filters
    assert "tpad=stop_mode=add" not in filters
    assert "[abed][a0][a1]amix=inputs=3:duration=longest:normalize=0[aout]" in filters


def test_audio_past_the_picture_renders_to_its_end_over_black(tmp_path: Path) -> None:
    """Plan 136 SWN-10: the render lasts until the end of the last clip on
    any track. A 2 s picture under 4 s of audio is padded with 2 s (60
    frames) of black, the mix runs 4 s, and nothing is stream-copied."""
    timeline_data = _timeline()
    timeline_data["clips"][0]["to"] = 2

    report = _evaluate(tmp_path, timeline_data, _assets(tmp_path))
    argv = command.build_render_command(_request(tmp_path), tmp_path)
    filters = argv[argv.index("-filter_complex") + 1]

    assert report.supported is True, report.reasons
    assert not any("ends outside the visual frame bounds" in reason for reason in report.reasons)
    assert report.features["stream_copy"] is False
    assert report.features["concat_copy"] is False
    assert command.picture_and_render_end_frames(timeline_data) == (60, 120)
    assert "[vpicture]tpad=stop_mode=add:stop=60:color=black[vout]" in filters
    assert "anullsrc=r=48000:cl=stereo,atrim=end_sample=192000[abed]" in filters
    assert argv[argv.index("-c:v") + 1] == "libx264"


def test_visual_only_command_has_no_synthesized_audio_and_reports_none(
    tmp_path: Path,
) -> None:
    timeline_data = _timeline(include_audio=False)
    assets = _assets(tmp_path)
    del assets["assets"]["audio"]

    report = _evaluate(
        tmp_path,
        timeline_data,
        assets,
        probes={"video.mp4": _video_probe()},
    )
    argv = command.build_render_command(_request(tmp_path), tmp_path)

    assert report.supported is True
    assert report.features["audio_ownership"] == "none"
    # Without probe evidence of whole-source compatibility, stream-copy must
    # NOT be trusted from registry metadata: the builder re-encodes via
    # filter_complex with no audio mapping (-an).
    assert "-filter_complex" in argv
    assert "-c:a" not in argv
    assert "-an" in argv
    assert argv[argv.index("-c:v") + 1] == "libx264"


def test_visual_only_request_can_delegate_audio_as_passthrough(tmp_path: Path) -> None:
    timeline_data = _timeline(include_audio=False)
    assets = _assets(tmp_path)
    del assets["assets"]["audio"]

    report = _evaluate(
        tmp_path,
        timeline_data,
        assets,
        probes={"video.mp4": _video_probe()},
        request=_request(tmp_path, audio=AudioOwnership.PASSTHROUGH),
    )

    assert report.supported is True
    assert report.features["audio_ownership"] == "passthrough"


def test_visual_only_protocol_result_declares_none(tmp_path: Path) -> None:
    timeline_data = _timeline(include_audio=False)
    assets = _assets(tmp_path)
    del assets["assets"]["audio"]
    _evaluate(
        tmp_path,
        timeline_data,
        assets,
        probes={"video.mp4": _video_probe()},
    )
    probe = MediaProbe(
        duration_seconds=4,
        width=640,
        height=360,
        fps=30,
        fps_rational=(30, 1),
        time_base=(1, 15360),
        resolution="640x360",
        video_codec="h264",
        video_profile="High",
        video_level="40",
        pixel_format="yuv420p",
        container="mp4",
        duration_rational=(4, 1),
        video_stream_present=True,
        audio_stream_present=False,
    )
    seen: dict[str, list[str]] = {}

    def fake_run(argv: list[str], **_kwargs) -> subprocess.CompletedProcess[str]:
        seen["argv"] = argv
        output = Path(argv[-1])
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_bytes(b"video")
        return subprocess.CompletedProcess(argv, 0)

    with (
        mock.patch.object(support_module.shutil, "which", return_value="/usr/bin/tool"),
        mock.patch.object(ffmpeg, "ffprobe_metadata_strict", return_value=probe),
        mock.patch.object(ffmpeg.subprocess, "run", side_effect=fake_run),
        mock.patch.object(
            ffmpeg.remotion_backend,
            "_render_provenance_payload",
            return_value={"registry_hash": "test-registry"},
        ),
        mock.patch.object(ffmpeg, "validate_render_result"),
    ):
        result = ffmpeg._protocol_render(_request(tmp_path), workspace=tmp_path)

    assert result.audio_ownership is AudioOwnership.NONE
    assert result.video.audio is AudioOwnership.NONE
    assert result.video.profile.has_audio is False
    assert "-an" in seen["argv"]
    assert "-c:a" not in seen["argv"]


def _reactive_timeline() -> dict:
    return {
        "theme": "banodoco-default",
        "theme_overrides": {
            "visual": {"canvas": {"width": 640, "height": 360, "fps": 30}}
        },
        "tracks": [
            {"id": "v", "kind": "visual", "label": "Colour"},
            {
                "id": "a",
                "kind": "audio",
                "label": "Audio",
                "volume": 0.5,
            },
        ],
        "clips": [
            {
                "id": "colour",
                "at": 0,
                "track": "v",
                "clipType": "audio-reactive-colour",
                "hold": 1,
                "params": {
                    "schemaVersion": 1,
                    "initialColor": "#102030",
                    "events": [
                        {"id": "one", "frame": 3, "color": "#D47795"},
                        {"id": "two", "frame": 8, "color": "#26A7D0"},
                    ],
                },
            },
            {
                "id": "audio",
                "at": 0,
                "track": "a",
                "clipType": "media",
                "asset": "audio",
                "from": 0,
                "to": 1,
                "volume": 0.4,
            },
        ],
    }


def test_audio_reactive_support_gain_and_protocol_provenance_fragments(
    tmp_path: Path,
) -> None:
    timeline_data = _reactive_timeline()
    assets = {
        "assets": {
            "audio": {
                "file": "audio.wav",
                "type": "audio/wav",
                "duration": 1,
            }
        }
    }
    report = _evaluate(
        tmp_path,
        timeline_data,
        assets,
        probes={"audio.wav": _audio_probe(duration=1)},
    )
    spec = audio_reactive_colour.match_and_validate(
        timeline_data,
        assets,
        tmp_path / "assets.json",
    )

    assert report.supported is True
    assert report.features["audio_reactive_colour"] is True
    assert report.features["specialization"] == "audio-reactive-colour/v1"
    assert spec is not None
    assert spec.audio_volume == pytest.approx(0.2)

    output_probe = MediaProbe(
        width=640,
        height=360,
        fps_rational=(30, 1),
        time_base=(1, 15360),
        video_codec="h264",
        video_profile="High",
        video_level="40",
        pixel_format="yuv420p",
        audio_codec="aac",
        audio_sample_rate=48000,
        audio_channel_layout="stereo",
        audio_channels=2,
        container="mp4",
        duration_rational=(1, 1),
        video_stream_present=True,
        audio_stream_present=True,
    )

    def fake_render(
        _spec: audio_reactive_colour.AudioReactiveColourSpec,
        output: Path,
    ) -> Path:
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_bytes(b"video")
        return output

    def probe(path: Path) -> MediaProbe:
        return (
            _audio_probe(duration=1)
            if Path(path).name == "audio.wav"
            else output_probe
        )

    with (
        mock.patch.object(support_module.shutil, "which", return_value="/usr/bin/tool"),
        mock.patch.object(ffmpeg, "ffprobe_metadata_strict", side_effect=probe),
        mock.patch.object(audio_reactive_colour, "render", side_effect=fake_render),
        mock.patch.object(
            ffmpeg.remotion_backend,
            "_render_provenance_payload",
            return_value={"registry_hash": "test-registry"},
        ),
        mock.patch.object(ffmpeg, "validate_render_result"),
    ):
        result = ffmpeg._protocol_render(_request(tmp_path), workspace=tmp_path)

    assert isinstance(result, RenderResult)
    assert result.audio_ownership is AudioOwnership.RENDERED
    fragment = result.backend_fragments[ffmpeg.BACKEND_ID]["specialization"]
    assert fragment["id"] == "audio-reactive-colour/v1"
    assert [marker["frame"] for marker in fragment["markers"]] == [3, 8]
    assert fragment["event_count"] == 2
    assert fragment["frame_count"] == 30
    assert fragment["fps"] == 30
    assert len(fragment["marker_sha256"]) == 64


def test_pinned_video_profile_and_level_are_rejected_as_unguaranteed(
    tmp_path: Path,
) -> None:
    """A request pinning video_profile/video_level cannot be guaranteed by
    the FFmpeg command (encoder default or stream-copy preserves source
    values), so support must fail closed instead of failing strict
    post-render validation."""
    request = _request(tmp_path)
    from astrid.core.rendering.contracts import RenderProfile

    base_profile = RenderProfile(
        width=640,
        height=360,
        fps_rational=(30, 1),
        time_base=(1, 15360),
        container="mp4",
        video_codec="h264",
        video_profile=None,
        video_level=None,
        pixel_format="yuv420p",
    )
    request = dataclasses.replace(
        request,
        profile=dataclasses.replace(
            base_profile,
            video_profile="High",
            video_level="40",
        ),
    )
    report = _evaluate(tmp_path, _timeline(), _assets(tmp_path), request=request)
    assert report.supported is False
    assert any("video_profile" in reason or "video_level" in reason for reason in report.reasons)


def _text_clip(**overrides: object) -> dict:
    clip = {
        "id": "title",
        "at": 0.5,
        "track": "v",
        "clipType": "text",
        "hold": 1,
        "text": {"content": "Hello"},
    }
    clip.update(overrides)
    return clip


def _with_font(monkeypatch: pytest.MonkeyPatch, path: str | None) -> None:
    """Pin the support-time font resolver: a fake path accepts, None rejects."""
    monkeypatch.setattr(
        support_module,
        "_resolve_font_path",
        (lambda bold: Path(path)) if path else (lambda bold: None),
    )


def test_support_accepts_text_overlay_without_fades(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _with_font(monkeypatch, "font.ttf")
    timeline_data = _timeline()
    timeline_data["clips"].append(_text_clip())

    report = _evaluate(tmp_path, timeline_data, _assets(tmp_path))

    assert report.supported is True
    assert report.reasons == []
    assert report.features["media_only"] is False
    assert report.features["text_overlay"] is True
    assert report.features["fade_envelope"] is False
    assert report.features["whole_media"] is False
    assert report.features["stream_copy"] is False


def test_support_accepts_text_overlay_with_fades_and_vetoes_stream_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _with_font(monkeypatch, "font.ttf")
    timeline_data = _timeline()
    timeline_data["clips"].append(
        _text_clip(effects={"fade_in": 0.25, "fade_out": 0.5})
    )

    report = _evaluate(tmp_path, timeline_data, _assets(tmp_path))

    assert report.supported is True
    assert report.features["media_only"] is False
    assert report.features["text_overlay"] is True
    assert report.features["fade_envelope"] is True
    assert report.features["whole_media"] is False
    assert report.features["stream_copy"] is False


def test_support_accepts_text_on_media_track_and_extra_text_only_track(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _with_font(monkeypatch, "font.ttf")
    timeline_data = _timeline()
    timeline_data["tracks"].append(
        {"id": "brand", "kind": "visual", "label": "Brand"}
    )
    timeline_data["clips"].append(_text_clip(id="title_v"))
    timeline_data["clips"].append(
        _text_clip(id="title_brand", track="brand", at=0.25)
    )

    report = _evaluate(tmp_path, timeline_data, _assets(tmp_path))

    assert report.supported is True
    assert report.reasons == []
    assert report.features["text_overlay"] is True
    assert report.features["media_only"] is False
    assert report.features["whole_media"] is False
    assert report.features["stream_copy"] is False


def test_support_accepts_text_window_boundaries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A text window ending exactly at media coverage and a fade envelope
    exactly filling its window are both legal."""
    _with_font(monkeypatch, "font.ttf")
    timeline_data = _timeline()
    timeline_data["clips"].append(_text_clip(at=3.0, hold=1.0))
    timeline_data["clips"].append(
        _text_clip(
            id="full_fade",
            at=1.0,
            hold=1.0,
            effects={"fade_in": 0.5, "fade_out": 0.5},
        )
    )

    report = _evaluate(tmp_path, timeline_data, _assets(tmp_path))

    assert report.supported is True
    assert report.reasons == []


@pytest.mark.parametrize(
    ("case", "reason"),
    [
        ("text_from", "must not declare from"),
        ("text_position", "unsupported transforms"),
        ("text_audio_track", "must sit on a visual track"),
        ("text_asset", "must not reference an asset"),
        ("text_hold_zero", "positive duration"),
        ("text_missing_content", "non-empty text.content"),
        ("text_unknown_param", "unsupported text params"),
        ("text_unknown_fade_key", "unsupported effect keys"),
        ("text_entrance_effect", "unsupported effects"),
        ("text_bad_color", "color"),
        ("text_bad_shadow", "textShadow"),
        ("missing_font", "no TTF font"),
        ("text_fade_envelope_too_long", "fade envelope"),
    ],
)
def test_support_fails_closed_for_text_semantics(
    tmp_path: Path,
    case: str,
    reason: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _with_font(monkeypatch, "font.ttf")
    timeline_data = _timeline()

    if case == "extra_visual_media_track":
        timeline_data["tracks"].append({"id": "v2", "kind": "visual", "label": "B"})
        timeline_data["clips"].append(
            {
                "id": "video_2",
                "at": 0,
                "track": "v2",
                "clipType": "media",
                "asset": "video",
                "from": 0,
                "to": 4,
                "speed": 1,
                "volume": 0,
            }
        )
    elif case == "text_from":
        timeline_data["clips"].append(_text_clip(**{"from": 0}))
    elif case == "text_position":
        timeline_data["clips"].append(_text_clip(x=10, y=20))
    elif case == "text_audio_track":
        timeline_data["clips"].append(_text_clip(track="a"))
    elif case == "text_asset":
        timeline_data["clips"].append(_text_clip(asset="video"))
    elif case == "text_hold_zero":
        timeline_data["clips"].append(_text_clip(hold=0))
    elif case == "text_missing_content":
        timeline_data["clips"].append(_text_clip(text={}))
    elif case == "text_unknown_param":
        timeline_data["clips"].append(_text_clip(params={"banana": 1}))
    elif case == "text_unknown_fade_key":
        timeline_data["clips"].append(_text_clip(effects={"slide_in": 0.3}))
    elif case == "text_entrance_effect":
        timeline_data["clips"].append(_text_clip(entrance={"type": "slide"}))
    elif case == "text_bad_color":
        timeline_data["clips"].append(
            _text_clip(text={"content": "Hello", "color": "not-a-color"})
        )
    elif case == "text_bad_shadow":
        timeline_data["clips"].append(_text_clip(params={"textShadow": "1 2"}))
    elif case == "text_fade_envelope_too_long":
        timeline_data["clips"].append(
            _text_clip(effects={"fade_in": 0.75, "fade_out": 0.5})
        )
    elif case == "missing_font":
        _with_font(monkeypatch, None)
        timeline_data["clips"].append(_text_clip())

    report = _evaluate(tmp_path, timeline_data, _assets(tmp_path))

    assert report.supported is False
    assert any(reason in item for item in report.reasons)
    assert report.alternatives == ["rendering.remotion"]


@pytest.mark.parametrize("case", ["text_only_no_media", "text_past_media"])
def test_text_extends_picture_on_theme_background(tmp_path: Path, case: str) -> None:
    """Titles own their picture duration, including after the last media frame."""
    timeline = _timeline(include_audio=False, duration=1)
    timeline["theme_overrides"]["visual"]["background"] = "#1a1a2e"
    title = _text_clip(at=0 if case == "text_only_no_media" else 0.5, hold=1.5)
    assets = {"assets": {}}
    if case == "text_only_no_media":
        timeline["clips"] = [title]
        duration = 1.5
    else:
        _lavfi(tmp_path, "video.mp4", "-f", "lavfi", "-i", "color=red:s=640x360:r=30:d=1",
               "-c:v", "libx264", "-pix_fmt", "yuv420p")
        assets = {"assets": {"video": {"file": "video.mp4", "type": "video/mp4"}}}
        timeline["clips"].append(title)
        duration = 2
    (tmp_path / "timeline.json").write_text(json.dumps(timeline))
    (tmp_path / "assets.json").write_text(json.dumps(assets))
    request = _request(tmp_path)
    report = ffmpeg.support(request, workspace=tmp_path)
    assert report.supported, report.reasons
    result = ffmpeg._protocol_render(request, workspace=tmp_path)
    output = tmp_path / result.video.path
    probe = json.loads(subprocess.run(
        ["ffprobe", "-v", "error", "-count_frames", "-select_streams", "v:0",
         "-show_entries", "stream=nb_read_frames", "-of", "json", str(output)],
        check=True, capture_output=True, text=True,
    ).stdout)
    assert int(probe["streams"][0]["nb_read_frames"]) == round(duration * 30)
    frame = subprocess.run(
        ["ffmpeg", "-v", "error", "-ss", str(duration - 0.25), "-i", str(output),
         "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
        check=True, capture_output=True,
    ).stdout
    assert tuple(frame[:3]) == pytest.approx((26, 26, 46), abs=3)
    assert sum(all(frame[n + channel] > 170 for channel in range(3))
               for n in range(0, len(frame), 3)) > 100


def test_clip_fit_refusal_names_clip_and_property():
    from astrid.packs.rendering.rendering.renderers.ffmpeg.support import _validate_clip_semantics

    track = {"id": "v", "fit": "contain", "app": {"clipPlacementVersion": 1}}
    assert not any('fit' in reason for reason in _validate_clip_semantics({'id': 'a', 'fit': 'contain'}, track))
    for clip, owner in [({'id': 'a', 'fit': 'cover'}, track),
                        ({'id': 'b'}, {**track, 'fit': 'cover'}),
                        ({'id': 'c', 'x': 0}, {'id': 'v'})]:
        assert any(clip['id'] in reason and 'fit' in reason for reason in _validate_clip_semantics(clip, owner))


def test_explicit_output_canvas_wins_over_theme_override():
    from astrid.packs.rendering.rendering.renderers.ffmpeg.command import timeline_canvas
    from astrid.packs.rendering.rendering.renderers.ffmpeg.support import _canvas
    from astrid.core.rendering.profile import _remotion_canvas

    timeline = {'output': {'resolution': '1280x720', 'fps': 24},
                'theme_overrides': {'visual': {'canvas': {'width': 1920, 'height': 1080, 'fps': 30}}}}
    assert timeline_canvas(timeline) == _canvas(timeline) == (1280, 720, 24)
    assert _remotion_canvas(timeline, {}) == {'width': 1280, 'height': 720, 'fps': 24}


# CR-7: decoded audio witnesses. Stereo sources are independently identifiable
# by frequency; the first half-second has a different amplitude to expose a
# lost source trim. The 4s picture is deliberately longer than the sound.
_CR7_RATE = 48000


def _cr7_fixture(tmp_path: Path) -> tuple[dict, dict]:
    assert shutil.which("ffmpeg") and shutil.which("ffprobe")
    data = _timeline()
    data["theme_overrides"]["visual"]["canvas"].update(width=320, height=180)
    assets = _assets(tmp_path)
    assets["assets"]["video"]["resolution"] = "320x180"
    _lavfi(tmp_path, "video.mp4", "-f", "lavfi", "-i", "color=c=gray:size=320x180:rate=30:duration=4",
           "-c:v", "libx264", "-pix_fmt", "yuv420p")
    for key, hz in (("audio", 400), ("narration", 700)):
        expression = f"if(lt(t,0.5),0.1,0.2)*sin(2*PI*{hz}*t)"
        _lavfi(tmp_path, f"{key}.wav", "-f", "lavfi", "-i",
               f"aevalsrc=exprs='{expression}|{expression}':s={_CR7_RATE}:d=8",
               "-c:a", "pcm_s16le")
        assets["assets"][key] = {"file": f"{key}.wav", "type": "audio/wav", "duration": 8}
    return data, assets


def _cr7_decode(path: Path) -> tuple[float, ...]:
    raw = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(path), "-map", "0:a:0",
         "-ac", "2", "-ar", str(_CR7_RATE), "-f", "f32le", "-"],
        capture_output=True, check=True, timeout=30,
    ).stdout
    return struct.unpack(f"<{len(raw) // 4}f", raw)[::2]


def _cr7_render(tmp_path: Path, data: dict, assets: dict) -> tuple[float, ...]:
    (tmp_path / "timeline.json").write_text(json.dumps(data), encoding="utf-8")
    (tmp_path / "assets.json").write_text(json.dumps(assets), encoding="utf-8")
    report = ffmpeg.support(_request(tmp_path), workspace=tmp_path)
    assert report.supported is True, report.reasons
    result = ffmpeg._protocol_render(_request(tmp_path), workspace=tmp_path)
    return _cr7_decode(tmp_path / result.video.path)


def _cr7_amplitude(samples: tuple[float, ...], hz: int, start: float, stop: float) -> float:
    segment = samples[round(start * _CR7_RATE):round(stop * _CR7_RATE)]
    assert segment
    step = 2 * math.pi * hz / _CR7_RATE
    real = sum(value * math.cos(index * step) for index, value in enumerate(segment))
    imag = sum(value * math.sin(index * step) for index, value in enumerate(segment))
    return 2 * math.hypot(real, imag) / len(segment)


def _cr7_peak(samples: tuple[float, ...], start: float, stop: float) -> float:
    return max(abs(value) for value in samples[round(start * _CR7_RATE):round(stop * _CR7_RATE)])


def _cr7_overlap(data: dict, *, same_track: bool = False) -> None:
    music = data["clips"][1]
    music.update(at=0.5, **{"from": 0.5, "to": 2.5})
    if not same_track:
        data["tracks"].append({"id": "voice", "kind": "audio", "label": "Narration", "volume": 0.8})
    data["clips"].append({
        **music, "id": "narration", "asset": "narration", "at": 1.5,
        "track": "a" if same_track else "voice", "volume": 1.5,
    })


@pytest.mark.parametrize("same_track", [False, True])
def test_cr7_overlapping_audio_decoded_authored_gains(tmp_path: Path, same_track: bool) -> None:
    data, assets = _cr7_fixture(tmp_path)
    _cr7_overlap(data, same_track=same_track)
    samples = _cr7_render(tmp_path, data, assets)
    music, voice = 0.2 * 0.5 * 0.4, 0.2 * (0.5 if same_track else 0.8) * 1.5
    for start, expected in ((0.8, (music, 0)), (1.8, (music, voice)), (2.8, (0, voice))):
        for hz, gain in zip((400, 700), expected, strict=True):
            assert _cr7_amplitude(samples, hz, start, start + 0.2) == pytest.approx(gain, abs=0.009)
    assert _cr7_peak(samples, 0.1, 0.3) < 0.005
    assert _cr7_peak(samples, 3.7, 3.9) < 0.005
    assert len(samples) / _CR7_RATE == pytest.approx(4, abs=0.025)


@pytest.mark.parametrize("curve", ["linear", "equal-power", "exponential-fast", "exponential-slow", "s-curve"])
@pytest.mark.parametrize("direction", ["fadeIn", "fadeOut"])
def test_cr7_decoded_audio_fade_curve(tmp_path: Path, curve: str, direction: str) -> None:
    from astrid.core.timeline.audio_curves import gain

    data, assets = _cr7_fixture(tmp_path)
    data["clips"][1].update(at=0.5, volume=1.5, **{"from": 0.5, "to": 2.5})
    data["clips"][1]["params"] = {direction: 1, f"{direction}Curve": curve}
    samples = _cr7_render(tmp_path, data, assets)
    for progress in (0.25, 0.5, 0.75):
        center = 0.5 + progress + (1 if direction == "fadeOut" else 0)
        expected = 0.15 * gain(curve, progress, fade_in=direction == "fadeIn")
        assert _cr7_amplitude(samples, 400, center - 0.02, center + 0.02) == pytest.approx(expected, abs=0.009)
    steady = 1.75 if direction == "fadeIn" else 0.75
    assert _cr7_amplitude(samples, 400, steady - 0.05, steady + 0.05) == pytest.approx(0.15, abs=0.009)


def test_cr7_overlapping_fades_multiply_and_round_lengths(tmp_path: Path) -> None:
    from astrid.core.timeline.audio_curves import gain

    data, assets = _cr7_fixture(tmp_path)
    data["clips"][1].update(at=0.5, volume=1.5, **{"from": 0.5, "to": 2.5})
    data["clips"][1]["params"] = {"fadeIn": 1.49, "fadeOut": 1.49,
                                  "fadeInCurve": "equal-power", "fadeOutCurve": "s-curve"}
    samples = _cr7_render(tmp_path, data, assets)
    # 1.49 s rounds to 45 frames at 30 fps, so both gains are active at 1s.
    expected = 0.15 * gain("equal-power", 1 / 1.5) * gain("s-curve", 0.5 / 1.5, fade_in=False)
    assert _cr7_amplitude(samples, 400, 1.48, 1.52) == pytest.approx(expected, abs=0.009)


@pytest.mark.parametrize("gain", [1.1, 1.5])
def test_cr7_decoded_clip_gain_above_unity(tmp_path: Path, gain: float) -> None:
    data, assets = _cr7_fixture(tmp_path)
    data["clips"][1].update(at=0.5, volume=gain, **{"from": 0.5, "to": 2.5})
    samples = _cr7_render(tmp_path, data, assets)
    assert _cr7_amplitude(samples, 400, 0.8, 1) == pytest.approx(0.2 * 0.5 * gain, abs=0.008)


@pytest.mark.parametrize("target", ["clip", "track"])
def test_cr7_decoded_mute(tmp_path: Path, target: str) -> None:
    data, assets = _cr7_fixture(tmp_path)
    data["clips"][1].update(volume=1.5)
    (data["clips"][1] if target == "clip" else data["tracks"][1])["muted"] = True
    samples = _cr7_render(tmp_path, data, assets)
    assert _cr7_peak(samples, 0.2, 3.8) < 0.001
    assert len(samples) / _CR7_RATE == pytest.approx(4, abs=0.025)


@pytest.mark.parametrize("speed", [0.5, 1.5, 3.0])
def test_cr7_audio_speed_preserves_pitch_trim_and_position(tmp_path: Path, speed: float) -> None:
    data, assets = _cr7_fixture(tmp_path)
    data["clips"][1].update(at=0.5, speed=speed, **{"from": 0.5, "to": 0.5 + 2 * speed})
    samples = _cr7_render(tmp_path, data, assets)
    for start in (0.8, 2.1):
        assert _cr7_amplitude(samples, 400, start, start + 0.2) == pytest.approx(0.04, abs=0.009)
        assert _cr7_amplitude(samples, int(400 * speed), start, start + 0.2) < 0.009
    assert _cr7_peak(samples, 0.1, 0.3) < 0.005
    assert _cr7_peak(samples, 2.7, 3.8) < 0.005
    assert len(samples) / _CR7_RATE == pytest.approx(4, abs=0.025)


def test_cr7_malformed_audio_semantics_still_refused(tmp_path: Path) -> None:
    for fields in ({"speed": 0}, {"speed": -1}, {"muted": "yes"},
                   {"params": {"fadeIn": 1, "fadeInCurve": "unknown"}},
                   {"params": {"fadeOut": -1}}, {"volume": -0.1}):
        data = _timeline()
        data["clips"][1].update(fields)
        assert not _evaluate(tmp_path, data, _assets(tmp_path)).supported, fields


@pytest.mark.remotion
@pytest.mark.timeout(600)
def test_cr7_ffmpeg_remotion_audio_parity(tmp_path: Path, remotion_runtime_environment: None) -> None:
    """Two actual encodes of the same four-second picture and audio timeline."""
    import hashlib
    import os
    import sys

    from astrid.packs.rendering.rendering.renderers.remotion import run as remotion

    data, assets = _cr7_fixture(tmp_path)
    _cr7_overlap(data)
    data["clips"][1]["params"] = {"fadeIn": 0.5, "fadeOut": 0.5,
                                  "fadeInCurve": "equal-power", "fadeOutCurve": "exponential-slow"}
    data["clips"][2]["params"] = {"fadeIn": 0.5, "fadeOut": 0.5,
                                  "fadeInCurve": "s-curve", "fadeOutCurve": "exponential-fast"}
    ff_samples = _cr7_render(tmp_path, data, assets)

    # Remotion's normal path requires managed source identity; these are the
    # same local bytes FFmpeg just read, not a second authored fixture.
    records, objects = {}, {}
    for key, entry in assets["assets"].items():
        path = tmp_path / entry["file"]
        identity = f"object-{key}"
        objects[identity] = str(path)
        records[key] = {k: v for k, v in entry.items() if k != "file"}
        records[key].update(media_id=identity, content_sha256=hashlib.sha256(path.read_bytes()).hexdigest())
    registry = tmp_path / "remotion.assets.json"
    registry.write_text(json.dumps({"assets": records}), encoding="utf-8")
    request = RenderRequest(
        schema_version=SCHEMA_VERSION, timeline_path=str(tmp_path / "timeline.json"),
        assets_registry_path=str(registry), output_name="remotion-parity.mp4",
        materialized_root=str(tmp_path), materialized_objects=objects,
    )
    request_path, result_path = tmp_path / "remotion-request.json", tmp_path / "remotion-result.json"
    request_path.write_text(json.dumps(request.to_dict()), encoding="utf-8")
    root = Path(__file__).resolve().parents[3]
    completed = subprocess.run(
        [sys.executable, remotion.__file__, "render", "--request", str(request_path), "--result", str(result_path)],
        cwd=root, env=dict(os.environ), capture_output=True, text=True, timeout=540,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
    remotion_samples = _cr7_decode(tmp_path / json.loads(result_path.read_text())["video"]["path"])

    # AAC encoders and their frame padding differ. Compare per-tone amplitude
    # with a 0.015 absolute tolerance, onset/offset with a 50 ms tolerance,
    # and decoded duration with 25 ms (about one AAC frame at 48 kHz).
    assert len(ff_samples) / _CR7_RATE == pytest.approx(4, abs=0.025)
    assert len(remotion_samples) / _CR7_RATE == pytest.approx(4, abs=0.025)
    for hz, start, stop in ((400, 0.5, 2.5), (700, 1.5, 3.5)):
        for t in (start + 0.25, start + 0.75, start + 1.25, stop - 0.25):
            actual = _cr7_amplitude(ff_samples, hz, t - 0.025, t + 0.025)
            expected = _cr7_amplitude(remotion_samples, hz, t - 0.025, t + 0.025)
            assert actual == pytest.approx(expected, abs=0.015), (hz, t, actual, expected)
        def active_span(samples: tuple[float, ...]) -> tuple[float, float]:
            active = [i / 50 for i in range(200)
                      if _cr7_amplitude(samples, hz, i / 50, (i + 1) / 50) > 0.012]
            assert active
            return active[0], active[-1]
        assert active_span(ff_samples) == pytest.approx(active_span(remotion_samples), abs=0.05)
    for samples in (ff_samples, remotion_samples):
        assert _cr7_peak(samples, 0.1, 0.3) < 0.005
        assert _cr7_peak(samples, 3.7, 3.9) < 0.005


# --- rendering.ffmpeg accepts Astrid's own Remotion-family output ------------

_EMBEDDED_AUDIO_REASON = "requests embedded audio that rendering.ffmpeg would discard"


@pytest.fixture(autouse=False)
def _fresh_silence_cache():
    cache = getattr(support_module, "_SILENCE_CACHE", {})
    cache.clear()
    yield
    cache.clear()


def _visual_clip_timeline() -> dict:
    return {
        "theme": "banodoco-default",
        "theme_overrides": {"visual": {"canvas": {"width": 64, "height": 64, "fps": 30}}},
        "tracks": [{"id": "V1", "kind": "visual", "label": "V1"}],
        "clips": [{"id": "picture", "at": 0, "track": "V1", "clipType": "media", "asset": "pic",
                   "from": 0, "to": 1, "speed": 1}],
    }


def _picture_registry() -> dict:
    return {"assets": {"pic": {"file": "pic.mp4", "type": "video/mp4", "duration": 1.0,
                               "resolution": "64x64", "fps": 30}}}


def _pic_with_audio(tmp_path: Path, audio_source: str) -> Path:
    return _lavfi(
        tmp_path, "pic.mp4",
        "-f", "lavfi", "-i", "color=black:s=64x64:r=30:d=1",
        "-f", "lavfi", "-i", audio_source,
        "-t", "1", "-shortest", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac",
    )


def _support_for_real_file(tmp_path: Path, **kwargs):
    (tmp_path / "timeline.json").write_text(json.dumps(_visual_clip_timeline()), encoding="utf-8")
    (tmp_path / "assets.json").write_text(json.dumps(_picture_registry()), encoding="utf-8")
    return evaluate_support(_request(tmp_path), _visual_clip_timeline(), _picture_registry(), **kwargs)


def test_visual_clip_with_silent_aac_track_is_accepted(tmp_path: Path, _fresh_silence_cache) -> None:
    _pic_with_audio(tmp_path, "anullsrc=r=48000:cl=stereo")
    report = _support_for_real_file(tmp_path)
    assert report.supported, report.reasons


def test_visual_clip_with_tone_track_is_still_refused(tmp_path: Path, _fresh_silence_cache) -> None:
    _pic_with_audio(tmp_path, "sine=frequency=1000:sample_rate=48000")
    report = _support_for_real_file(tmp_path)
    assert not report.supported
    assert any(_EMBEDDED_AUDIO_REASON in reason for reason in report.reasons)


def test_silence_probe_failure_fails_closed(tmp_path: Path, _fresh_silence_cache) -> None:
    _pic_with_audio(tmp_path, "anullsrc=r=48000:cl=stereo")

    def broken(_path):
        raise RuntimeError("ffmpeg exploded")

    report = _support_for_real_file(tmp_path, silence_probe=broken)
    assert any(_EMBEDDED_AUDIO_REASON in reason for reason in report.reasons)


def test_silence_probe_is_cached_by_asset_digest(tmp_path: Path, _fresh_silence_cache) -> None:
    _pic_with_audio(tmp_path, "anullsrc=r=48000:cl=stereo")
    calls: list[Path] = []

    def counting(path):
        calls.append(path)
        return True

    assert _support_for_real_file(tmp_path, silence_probe=counting).supported
    assert _support_for_real_file(tmp_path, silence_probe=counting).supported
    assert len(calls) == 1


def _profile_request(tmp_path: Path, time_base: tuple[int, int]) -> RenderRequest:
    from astrid.core.rendering.contracts import RenderProfile

    return dataclasses.replace(
        _request(tmp_path),
        profile=RenderProfile(width=64, height=64, fps_rational=(30, 1), time_base=time_base,
                              video_codec="h264", pixel_format="yuv420p"),
    )


def test_profile_time_base_90000_is_accepted_and_bogus_is_refused(tmp_path: Path) -> None:
    timeline_data = _timeline(include_audio=False)
    timeline_data["theme_overrides"] = {"visual": {"canvas": {"width": 640, "height": 360, "fps": 30}}}
    assets = _assets(tmp_path)
    del assets["assets"]["audio"]
    kwargs = dict(probes={"video.mp4": _video_probe()})

    def profile(time_base):
        from astrid.core.rendering.contracts import RenderProfile

        return dataclasses.replace(
            _request(tmp_path),
            profile=RenderProfile(width=640, height=360, fps_rational=(30, 1), time_base=time_base,
                                  video_codec="h264", pixel_format="yuv420p"),
        )

    for ok in ((1, 15360), (1, 90000)):
        report = _evaluate(tmp_path, timeline_data, assets, request=profile(ok), **kwargs)
        assert report.supported, (ok, report.reasons)
    report = _evaluate(tmp_path, timeline_data, assets, request=profile((1, 7)), **kwargs)
    assert not report.supported
    assert any("time_base" in reason for reason in report.reasons)


def test_real_render_with_90000_profile_over_silent_aac_clip_validates(
    tmp_path: Path, _fresh_silence_cache
) -> None:
    """Astrid's threejs output shape (silent AAC, 1/90000 profile) renders through ffmpeg."""
    _pic_with_audio(tmp_path, "anullsrc=r=48000:cl=stereo")
    (tmp_path / "timeline.json").write_text(json.dumps(_visual_clip_timeline()), encoding="utf-8")
    (tmp_path / "assets.json").write_text(json.dumps(_picture_registry()), encoding="utf-8")

    result = ffmpeg._protocol_render(_profile_request(tmp_path, (1, 90000)), workspace=tmp_path)

    assert result.audio_ownership is AudioOwnership.NONE
    # The report carries the timescale actually written, not the requested alias.
    assert tuple(result.video.profile.time_base) == (1, 15360)
    streams = json.loads(subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "stream=codec_type", "-of", "json",
         str(tmp_path / result.video.path)], capture_output=True, check=True, text=True).stdout)["streams"]
    assert [item["codec_type"] for item in streams] == ["video"]

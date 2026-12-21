"""``astrid media trim``: frame-exact cut, audio by sample, provenance, dry run."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from astrid.core.cli.domain_product import run_product_family
from astrid.core.media import ffprobe_metadata_strict
from astrid.core.media import MediaProbe, ffprobe_metadata_strict
from astrid.core.media_trim import (
    audio_encoder_args,
    audio_output_suffix,
    clip_args,
    media_kind,
    parse_range,
    trim_media,
    trim_plan,
)
from astrid.sdk.contracts import DomainResult, ErrorObject
from tests.v10.test_media_crop import _FakeClient

FFMPEG = shutil.which("ffmpeg") and shutil.which("ffprobe")
needs_ffmpeg = pytest.mark.skipif(not FFMPEG, reason="ffmpeg/ffprobe not installed")

W, H, FPS, SECONDS, SR = 160, 120, 24, 8, 48000


def _source(path: Path) -> Path:
    """Lossless source: every frame differs (testsrc2 counter) and the audio is a sine at 48 kHz mono."""
    subprocess.run([
        "ffmpeg", "-nostdin", "-v", "error", "-y",
        "-f", "lavfi", "-i", f"testsrc2=size={W}x{H}:rate={FPS}:duration={SECONDS}",
        "-f", "lavfi", "-i", f"sine=frequency=440:sample_rate={SR}:duration={SECONDS}",
        "-c:v", "ffv1", "-c:a", "flac", "-shortest", str(path),
    ], check=True)
    return path


def _decode_frames(path: Path) -> np.ndarray:
    raw = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-i", str(path), "-f", "rawvideo",
                          "-pix_fmt", "rgb24", "-"], capture_output=True, check=True).stdout
    return np.frombuffer(raw, dtype=np.uint8).reshape(-1, H, W, 3).astype(np.int16)


def _decode_audio_samples(path: Path) -> int:
    raw = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-i", str(path), "-map", "0:a:0", "-ac", "1",
                          "-ar", str(SR), "-f", "s16le", "-"], capture_output=True, check=True).stdout
    return len(raw) // 2


def _row(path: Path, object_id: str = "O-src") -> dict[str, Any]:
    import hashlib
    return {"object_id": object_id, "digest": hashlib.sha256(path.read_bytes()).hexdigest(),
            "filename": path.name, "media_type": "video/x-matroska"}


def test_parse_range_requires_forward_non_negative_seconds() -> None:
    assert parse_range("3.25,6.5") == (3.25, 6.5)
    for bad in ("6,3", "-1,2", "1", "a,b", "2,2"):
        with pytest.raises(ValueError):
            parse_range(bad)


def test_trim_plan_is_exact_in_frames_and_samples() -> None:
    from astrid.core.media import MediaProbe

    probe = MediaProbe(duration_seconds=8.0, fps_rational=(24, 1), audio_codec="flac", audio_sample_rate=48000)
    plan = trim_plan(probe, 3.25, 6.5)
    assert plan["bounds"] == {"start_frame": 78, "end_frame": 156, "frames": 78, "fps": [24, 1],
                              "start_sample": 156000, "end_sample": 312000, "samples": 156000,
                              "sample_rate": 48000}
    with pytest.raises(ValueError, match="frame boundary"):
        trim_plan(probe, 3.2, 6.5)
    with pytest.raises(ValueError, match="past the video duration"):
        trim_plan(probe, 3.25, 9.0)



@pytest.mark.parametrize("fps,start,end", [((24000, 1001), 88.0, 88.55), ((24, 1), 3.2, 6.5)])
def test_off_frame_range_names_nearest_frames_that_round_trip(fps, start, end) -> None:
    import re

    from astrid.core.media import MediaProbe

    probe = MediaProbe(duration_seconds=600.0, fps_rational=fps)
    with pytest.raises(ValueError, match="frame boundary") as refused:
        trim_plan(probe, start, end)
    hint = re.search(r"nearest frames: (\S+)\.\.(\S+?)\)?$", str(refused.value))
    assert hint, str(refused.value)
    # Pasting the suggested times back is accepted and lands on the nearest frames.
    plan = trim_plan(probe, *parse_range(f"{hint[1]},{hint[2]}"))
    rate = fps[0] / fps[1]
    assert plan["bounds"]["start_frame"] == round(start * rate)
    assert plan["bounds"]["end_frame"] == round(end * rate)
@needs_ffmpeg
def test_trim_is_frame_exact_and_audio_matches_samples(tmp_path: Path) -> None:
    src = _source(tmp_path / "src.mkv")
    source_frames = _decode_frames(src)
    client = _FakeClient({"M-src": (_row(src), src.read_bytes())})

    result = trim_media(client, project="P", ref="M-src", start=3.25, end=6.5)

    assert result.ok, result.error
    bounds = result.data["bounds"]
    assert (bounds["start_frame"], bounds["end_frame"], bounds["frames"]) == (78, 156, 78)
    (payload,) = client.media.imported.values()
    out = tmp_path / "out.mp4"
    out.write_bytes(payload)
    clip = _decode_frames(out)
    # The first clip frame is the first generated frame (source frame 78), not a neighbour.
    distances = [np.abs(clip[0] - source_frames[index]).mean() for index in (77, 78, 79)]
    assert int(np.argmin(distances)) == 1, distances
    assert abs(clip.shape[0] - 78) <= 1
    # Audio is cut by sample: 3.25 s..6.5 s at 48 kHz is 156000 samples. AAC encoder padding can add
    # up to one AAC frame (1024 samples) when decoded, so the length is within that bound.
    assert abs(_decode_audio_samples(out) - bounds["samples"]) <= 1024
    # The source is untouched and never re-encoded.
    assert client.media.rows["M-src"][1] == src.read_bytes()


@needs_ffmpeg
def test_trim_records_provenance_and_dry_run_imports_nothing(tmp_path: Path) -> None:
    src = _source(tmp_path / "src.mkv")
    client = _FakeClient({"M-src": (_row(src), src.read_bytes())})

    dry = trim_media(client, project="P", ref="M-src", start=3.25, end=6.5, dry_run=True)
    assert dry.ok and dry.data["dry_run"] is True and dry.data["bounds"]["frames"] == 78
    assert "import_file" not in [verb for verb, _ in client.media.calls]

    result = trim_media(client, project="P", ref="M-src", start=3.25, end=6.5)
    assert result.ok, result.error
    relate = [args for verb, args in client.media.calls if verb == "relate"][0]
    assert relate["kind"] == "derived_from"
    assert relate["to_object_id"] == "O-src"
    assert relate["metadata"]["operation"] == "trim"
    assert relate["metadata"]["range"] == {"start": 3.25, "end": 6.5}
    assert relate["metadata"]["source_digest"] == _row(src)["digest"]
    assert result.data["provenance_recorded"] == "new"


@needs_ffmpeg
def test_trim_refuses_range_past_the_end_and_non_video(tmp_path: Path) -> None:
    src = _source(tmp_path / "src.mkv")
    client = _FakeClient({"M-src": (_row(src), src.read_bytes())})
    result = trim_media(client, project="P", ref="M-src", start=1, end=60)
    assert not result.ok and result.error.code == "validation_error"
    assert "import_file" not in [verb for verb, _ in client.media.calls]

    still = {"object_id": "O-img", "digest": "d", "filename": "a.png", "media_type": "image/png"}
    client = _FakeClient({"M-img": (still, b"x")})
    result = trim_media(client, project="P", ref="M-img", start=0, end=1)
    assert not result.ok and result.error.code == "unsupported_operation"


@needs_ffmpeg
def test_cli_trim_json_envelope_and_range_validation(tmp_path: Path, capsys) -> None:
    src = _source(tmp_path / "src.mkv")
    client = _FakeClient({"M-src": (_row(src), src.read_bytes())})
    rc = run_product_family("media", ["trim", "--project", "P", "M-src", "--range", "3.25,6.5",
                                      "--dry-run", "--json"], client=client)
    assert rc == 0
    envelope = json.loads(capsys.readouterr().out)
    assert envelope["ok"] is True and envelope["data"]["bounds"]["frames"] == 78

    with pytest.raises(SystemExit) as excinfo:
        run_product_family("media", ["trim", "--project", "P", "M-src"], client=client)
    assert excinfo.value.code == 2


# --- audio-only media: the Chromium-free partial-range audio bounce ----------


def _audio_source(path: Path, *, seconds: float = SECONDS) -> Path:
    """Lossless 48 kHz mono FLAC: a trimmed bounce can be compared sample-exactly."""
    subprocess.run([
        "ffmpeg", "-nostdin", "-v", "error", "-y",
        "-f", "lavfi", "-i", f"sine=frequency=440:sample_rate={SR}:duration={seconds}",
        "-c:a", "flac", str(path),
    ], check=True)
    return path


def _audio_row(path: Path, object_id: str = "O-aud") -> dict[str, Any]:
    import hashlib
    return {"object_id": object_id, "digest": hashlib.sha256(path.read_bytes()).hexdigest(),
            "filename": path.name, "media_type": "audio/flac"}



@pytest.mark.parametrize(("media_type", "filename", "expected"), [
    ("audio/flac", "sfx.flac", "audio"),
    ("audio/x-wav", "bed.wav", "audio"),
    ("", "room-to-sky.mp3", "audio"),
    ("", "take.m4a", "audio"),
    ("", "cue.ogg", "audio"),
    ("", "sfx.aac", "audio"),
    ("video/mp4", "film.mp4", "video"),
    ("image/png", "still.png", "image"),
    ("text/plain", "notes.txt", None),
])
def test_media_kind_names_video_audio_and_image_rows(media_type, filename, expected) -> None:
    assert media_kind(media_type, filename) == expected


def test_an_audio_only_trim_plan_is_exact_in_samples_and_has_no_frame_rate() -> None:
    probe = MediaProbe(duration_seconds=8.0, audio_codec="flac", audio_sample_rate=48000)
    plan = trim_plan(probe, 1.0, 3.5)
    assert plan["fps"] is None
    assert plan["bounds"] == {"start_sample": 48000, "end_sample": 168000, "samples": 120000,
                              "sample_rate": 48000}
    with pytest.raises(ValueError, match="past the audio duration"):
        trim_plan(probe, 1.0, 9.0)
    # A stream with neither a frame rate nor audio cannot be cut at all.
    with pytest.raises(ValueError, match="neither a frame rate nor an audio stream"):
        trim_plan(MediaProbe(duration_seconds=8.0), 0.0, 1.0)


def test_audio_only_clip_args_cut_by_sample_without_any_picture_codec() -> None:
    args = clip_args(Path("in.flac"), Path("out.flac"), start=1.0, end=3.5, fps=None,
                     sample_rate=48000, has_audio=True)
    assert args[0] == "ffmpeg" and "-vn" in args
    assert "[0:a:0]atrim=start_sample=48000:end_sample=168000,asetpts=PTS-STARTPTS[a]" in args
    assert "libx264" not in args and "-pix_fmt" not in args
    assert args[-3:] == ["-c:a", "flac", "out.flac"]
    with pytest.raises(ValueError, match="needs an audio stream"):
        clip_args(Path("in.flac"), Path("out.flac"), start=0.0, end=1.0, fps=None,
                  sample_rate=None, has_audio=False)


def test_the_audio_container_is_kept_when_it_is_lossless_and_flac_otherwise() -> None:
    assert audio_output_suffix("bed.wav") == ".wav"
    assert audio_output_suffix("sfx.FLAC") == ".flac"
    assert audio_output_suffix("odd.wma") == ".flac"
    assert audio_encoder_args(Path("x.wav")) == ["-c:a", "pcm_s16le"]
    assert audio_encoder_args(Path("x.mp3")) == ["-c:a", "libmp3lame", "-b:a", "192k"]


@needs_ffmpeg
def test_audio_only_trim_bounces_the_exact_requested_samples(tmp_path: Path) -> None:
    src = _audio_source(tmp_path / "sfx.flac")
    client = _FakeClient({"M-aud": (_audio_row(src), src.read_bytes())})

    # A partial-range bounce of the 8 s source: 1.0 s..3.5 s is 48000..168000.
    dry = trim_media(client, project="P", ref="M-aud", start=1.0, end=3.5, dry_run=True)
    assert dry.ok, dry.error
    assert dry.data["kind"] == "audio"
    assert dry.data["bounds"] == {"start_sample": 48000, "end_sample": 168000, "samples": 120000,
                                  "sample_rate": 48000}
    assert "import_file" not in [verb for verb, _ in client.media.calls]

    result = trim_media(client, project="P", ref="M-aud", start=1.0, end=3.5)
    assert result.ok, result.error
    assert result.data["kind"] == "audio"
    (payload,) = client.media.imported.values()
    out = tmp_path / "bounce.flac"
    out.write_bytes(payload)
    # FLAC is lossless, so the bounce is sample-for-sample the requested range.
    assert _decode_audio_samples(out) == result.data["bounds"]["samples"] == 120000
    assert client.media.rows["M-aud"][1] == src.read_bytes()
    relate = [args for verb, args in client.media.calls if verb == "relate"][0]
    assert relate["kind"] == "derived_from" and relate["metadata"]["kind"] == "audio"


@needs_ffmpeg
def test_audio_only_trim_still_refuses_media_it_cannot_cut(tmp_path: Path) -> None:
    src = _audio_source(tmp_path / "sfx.flac")
    client = _FakeClient({"M-txt": ({"object_id": "O-txt", "digest": "d", "filename": "notes.txt",
                                     "media_type": "text/plain"}, src.read_bytes())})
    result = trim_media(client, project="P", ref="M-txt", start=0.0, end=1.0)
    assert not result.ok and result.error.code == "unsupported_operation"
    assert "import_file" not in [verb for verb, _ in client.media.calls]


@needs_ffmpeg
def test_cli_trim_accepts_audio_only_media(tmp_path: Path, capsys) -> None:
    src = _audio_source(tmp_path / "sfx.flac")
    client = _FakeClient({"M-aud": (_audio_row(src), src.read_bytes())})
    rc = run_product_family("media", ["trim", "--project", "P", "M-aud", "--range", "1,3.5",
                                      "--dry-run", "--json"], client=client)
    assert rc == 0
    envelope = json.loads(capsys.readouterr().out)
    assert envelope["ok"] is True
    assert envelope["data"]["kind"] == "audio" and envelope["data"]["bounds"]["samples"] == 120000

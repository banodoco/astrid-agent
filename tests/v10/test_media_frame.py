"""``astrid media frame``: one plain still of a media item at a time, on its own clock."""

from __future__ import annotations

import hashlib
import io
import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from PIL import Image

from astrid.core.cli.domain_product import run_product_family
from tests.v10.test_media_crop import _FakeClient

FFMPEG = shutil.which("ffmpeg") and shutil.which("ffprobe")
needs_ffmpeg = pytest.mark.skipif(not FFMPEG, reason="ffmpeg/ffprobe not installed")

W, H, FPS, SECONDS = 160, 120, 24, 8


def _source(path: Path) -> Path:
    subprocess.run([
        "ffmpeg", "-nostdin", "-v", "error", "-y",
        "-f", "lavfi", "-i", f"testsrc2=size={W}x{H}:rate={FPS}:duration={SECONDS}",
        "-c:v", "ffv1", "-shortest", str(path),
    ], check=True)
    return path


def _decode_frames(path: Path) -> np.ndarray:
    raw = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-i", str(path), "-f", "rawvideo",
                          "-pix_fmt", "rgb24", "-"], capture_output=True, check=True).stdout
    return np.frombuffer(raw, dtype=np.uint8).reshape(-1, H, W, 3).astype(np.int16)


def _video_row(path: Path, object_id: str = "O-src") -> dict[str, Any]:
    return {"object_id": object_id, "digest": hashlib.sha256(path.read_bytes()).hexdigest(),
            "filename": path.name, "media_type": "video/x-matroska"}


def _image_row(data: bytes) -> tuple[dict[str, Any], bytes]:
    row = {"object_id": "O-img", "digest": hashlib.sha256(data).hexdigest(),
           "filename": "still.png", "media_type": "image/png"}
    return row, data


def _png(width: int = 64, height: int = 48) -> bytes:
    rng = np.random.default_rng(7)
    arr = rng.integers(60, 256, size=(height, width, 3), dtype=np.uint8)
    out = io.BytesIO()
    Image.fromarray(arr, "RGB").save(out, format="PNG")
    return out.getvalue()


def test_parse_at_requires_non_negative_seconds() -> None:
    from astrid.core.media_frame import parse_at

    assert parse_at("3.25") == 3.25
    assert parse_at("0") == 0.0
    for bad in ("-1", "a", ""):
        with pytest.raises(ValueError):
            parse_at(bad)


@needs_ffmpeg
def test_frame_extracts_plain_still_at_source_time(tmp_path: Path) -> None:
    from astrid.core.media_frame import frame_media

    src = _source(tmp_path / "src.mkv")
    source_frames = _decode_frames(src)
    client = _FakeClient({"M-src": (_video_row(src), src.read_bytes())})

    result = frame_media(client, project="P", ref="M-src", at=3.25)

    assert result.ok, result.error
    assert result.data["at"] == 3.25
    assert result.data["output"] == {"width": W, "height": H}
    (payload,) = client.media.imported.values()
    still = np.asarray(Image.open(io.BytesIO(payload)).convert("RGB")).astype(np.int16)
    assert still.shape == (H, W, 3)
    distances = [np.abs(still - source_frames[index]).mean() for index in (77, 78, 79)]
    assert int(np.argmin(distances)) == 1, distances
    assert client.media.rows["M-src"][1] == src.read_bytes()  # source untouched


@needs_ffmpeg
def test_frame_records_provenance_and_dry_run_imports_nothing(tmp_path: Path) -> None:
    from astrid.core.media_frame import frame_media

    src = _source(tmp_path / "src.mkv")
    client = _FakeClient({"M-src": (_video_row(src), src.read_bytes())})

    dry = frame_media(client, project="P", ref="M-src", at=3.25, dry_run=True)
    assert dry.ok and dry.data["dry_run"] is True and dry.data["output"] == {"width": W, "height": H}
    assert "import_file" not in [verb for verb, _ in client.media.calls]

    result = frame_media(client, project="P", ref="M-src", at=3.25)
    assert result.ok, result.error
    relate = [args for verb, args in client.media.calls if verb == "relate"][0]
    assert relate["kind"] == "derived_from"
    assert relate["to_object_id"] == "O-src"
    assert relate["metadata"]["operation"] == "frame"
    assert relate["metadata"]["at"] == 3.25
    assert relate["metadata"]["source_digest"] == _video_row(src)["digest"]
    assert result.data["provenance_recorded"] == "new"
    assert [args["name"] for verb, args in client.media.calls if verb == "import_file"] == ["src-frame.png"]


def test_frame_of_still_image_is_the_image_itself() -> None:
    from astrid.core.media_frame import frame_media

    data = _png()
    client = _FakeClient({"M-img": _image_row(data)})
    result = frame_media(client, project="P", ref="M-img", at=0)
    assert result.ok, result.error
    assert result.data["output"] == {"width": 64, "height": 48}
    (payload,) = client.media.imported.values()
    expected = np.asarray(Image.open(io.BytesIO(data)).convert("RGB"))
    got = np.asarray(Image.open(io.BytesIO(payload)).convert("RGB"))
    assert np.array_equal(got, expected)


@needs_ffmpeg
def test_frame_refuses_past_the_end_and_non_visual_media(tmp_path: Path) -> None:
    from astrid.core.media_frame import frame_media

    src = _source(tmp_path / "src.mkv")
    client = _FakeClient({"M-src": (_video_row(src), src.read_bytes())})
    result = frame_media(client, project="P", ref="M-src", at=60)
    assert not result.ok and result.error.code == "validation_error"
    assert "import_file" not in [verb for verb, _ in client.media.calls]

    audio = {"object_id": "O-aud", "digest": "d", "filename": "a.mp3", "media_type": "audio/mpeg"}
    client = _FakeClient({"M-aud": (audio, b"x")})
    result = frame_media(client, project="P", ref="M-aud", at=0)
    assert not result.ok and result.error.code == "unsupported_operation"


@needs_ffmpeg
def test_cli_frame_json_envelope_and_at_validation(tmp_path: Path, capsys) -> None:
    src = _source(tmp_path / "src.mkv")
    client = _FakeClient({"M-src": (_video_row(src), src.read_bytes())})
    rc = run_product_family("media", ["frame", "--project", "P", "M-src", "--at", "3.25",
                                     "--dry-run", "--json"], client=client)
    assert rc == 0
    envelope = json.loads(capsys.readouterr().out)
    assert envelope["ok"] is True and envelope["data"]["at"] == 3.25

    with pytest.raises(SystemExit) as excinfo:
        run_product_family("media", ["frame", "--project", "P", "M-src"], client=client)
    assert excinfo.value.code == 2

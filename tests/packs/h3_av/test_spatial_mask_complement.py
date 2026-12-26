"""CT-11c: preserve the scalar check's evidence and first failure, within its CPU budget."""

from __future__ import annotations

import subprocess
from pathlib import Path
from time import perf_counter

import numpy as np
import pytest
from PIL import Image

from astrid.packs.h3_av.shared import compose


pytestmark = pytest.mark.ffmpeg
REFERENCE = Path(__file__).with_name("fixtures") / "spatial_mask_complement_1da4863.py.txt"


def _scalar_reference(**kwargs):
    namespace = dict(vars(compose))
    exec(compile(REFERENCE.read_text(), str(REFERENCE), "exec"), namespace)
    return namespace["_verify_spatial_mask_complement"](**kwargs)


def _outcome(check, **kwargs):
    try:
        return check(**kwargs), None
    except compose.CompositionError as exc:
        return None, str(exc)


def _video(
    path: Path, frames: list[bytes], *, width: int, height: int, fps: int, codec: str = "ffv1",
) -> Path:
    subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
         "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{width}x{height}",
         "-r", str(fps), "-i", "-", "-an", "-c:v", codec,
         "-pix_fmt", "rgb24" if codec == "rawvideo" else "bgr0",
         "-threads", "1", str(path)],
        input=b"".join(frames), check=True, capture_output=True, timeout=60,
    )
    return path


def _mask(path: Path, pixels: np.ndarray, *, during, **fields):
    Image.fromarray(pixels).save(path)
    return {"asset": path.name, "path": str(path), "during": during,
            "kind": "image", "prepared": True, **fields}


@pytest.mark.parametrize("case", [
    "pass", "tolerance", "all_editable", "one_pixel", "last_frame",
    "first_pixel_order", "positive_255", "negative_255",
])
def test_static_mask_matches_scalar_reference(tmp_path, case):
    width, height, count, fps = 8, 6, 88, 22
    source = np.empty((count, height, width, 3), dtype=np.uint8)
    source[:] = [0, 127, 255]
    candidate = source.copy()
    candidate[:, :, :2] = [200, 13, 7]
    permission = np.zeros((height, width, 3), dtype=np.uint8)
    # Only red grants permission, and every nonzero red value grants it.
    permission[:, 0, 0] = 1
    permission[:, 1, 0] = 127
    permission[:, :, 1:] = 255
    tolerance = 0
    failure = None
    if case == "tolerance":
        candidate[0, 0, 2] = [4, 123, 251]
        tolerance = 4
    elif case == "all_editable":
        permission[:, :, 0] = 1
        candidate[:] = [255, 0, 0]
    elif case == "one_pixel":
        candidate[0, 1, 3] = [0, 127, 254]
        failure = (0, 3, 1, [0, 127, 254], 1)
    elif case == "last_frame":
        candidate[-1, -1, -1] = [0, 126, 255]
        failure = (87, 7, 5, [0, 126, 255], 1)
    elif case == "first_pixel_order":
        candidate[0, 0, 3] = [0, 128, 255]
        candidate[0, 1, 2] = [255, 0, 0]
        failure = (0, 3, 0, [0, 128, 255], 1)
    elif case == "positive_255":
        candidate[0, 1, 3] = [255, 127, 255]
        failure = (0, 3, 1, [255, 127, 255], 255)
    elif case == "negative_255":
        candidate[0, 1, 3] = [0, 127, 0]
        failure = (0, 3, 1, [0, 127, 0], 255)
    kwargs = {
        "source": _video(tmp_path / "source.mkv", [f.tobytes() for f in source],
                         width=width, height=height, fps=fps),
        "candidate": _video(tmp_path / "candidate.mkv", [f.tobytes() for f in candidate],
                            width=width, height=height, fps=fps),
        "masks": [_mask(tmp_path / "mask.png", permission, during=[0, 4])],
        "source_offset": 0, "fps": fps, "tolerance": tolerance,
    }
    expected = _outcome(_scalar_reference, **kwargs)
    actual = _outcome(compose._verify_spatial_mask_complement, **kwargs)
    assert actual == expected
    evidence, error = actual
    if failure is not None:
        frame, x, y, rgb, delta = failure
        assert error == (
            "candidate changes source pixels outside the declared regional video mask "
            f"at frame {frame}, pixel ({x}, {y}): "
            f"source=[0, 127, 255], candidate={rgb}, max_delta={delta}"
        )
    else:
        assert error is None
        assert evidence[0]["frame_count"] == count
        assert evidence[0]["protected_pixel_count_per_frame"] == (
            0 if case == "all_editable" else height * (width - 2)
        )
        assert evidence[0]["max_abs_channel_difference"] == tolerance


@pytest.mark.parametrize("tamper", [False, True], ids=["pass", "stale_permission"])
def test_moving_mask_union_matches_scalar_reference(tmp_path, tamper):
    width, height, count, fps = 8, 6, 4, 24
    source = np.empty((count + 2, height, width, 3), dtype=np.uint8)
    for frame_index, frame in enumerate(source):
        frame[:] = [frame_index, 127, 255]
    candidate = source[2:].copy()
    # An unprepared 4x3 static mask is resized to 8x6 by the production path.
    still = np.zeros((height // 2, width // 2, 3), dtype=np.uint8)
    still[:, 0, 0] = 1
    still[:, :, 1:] = 255
    masks = [_mask(tmp_path / "static.png", still, during=[0, count / fps], prepared=False)]
    candidate[:, :, :2] = [200, 13, 7]
    for member in range(2):
        moving = np.zeros((count, height, width, 3), dtype=np.uint8)
        moving[:, :, :, 1:] = 255
        for frame_index in range(count):
            moving[frame_index, 1, 2 + frame_index + member, 0] = frame_index + 1
        if member == 1:
            moving[2, :, :, 0] = 255  # No protected pixels, then protection returns.
        candidate[moving[:, :, :, 0] != 0] = [200, 13, 7]
        path = _video(tmp_path / f"moving-{member}.mkv", [f.tobytes() for f in moving],
                      width=width, height=height, fps=fps)
        masks.append({"asset": path.name, "path": str(path), "kind": "video",
                      "during": [0, count / fps], "frames": count})
    if tamper:
        # This pixel was editable on frame 0, but is protected on frame 3.
        candidate[-1, 1, 2] = [5, 128, 255]
    kwargs = {
        "source": _video(tmp_path / "source.mkv", [f.tobytes() for f in source],
                         width=width, height=height, fps=fps),
        "candidate": _video(tmp_path / "candidate.mkv", [f.tobytes() for f in candidate],
                            width=width, height=height, fps=fps),
        "masks": masks, "source_offset": 2 / fps, "fps": fps,
    }
    expected = _outcome(_scalar_reference, **kwargs)
    actual = _outcome(compose._verify_spatial_mask_complement, **kwargs)
    assert actual == expected
    evidence, error = actual
    if tamper:
        assert error == (
            "candidate changes source pixels outside the declared regional video mask "
            "at frame 3, pixel (2, 1): source=[5, 127, 255], "
            "candidate=[5, 128, 255], max_delta=1"
        )
    else:
        assert error is None
        assert evidence[0]["mask_kind"] == "video"
        assert evidence[0]["protected_pixel_count_per_frame"] == [34, 34, 0, 34]
        assert evidence[0]["max_abs_channel_difference"] == 0
        assert len(evidence[0]["mask_union"]) == 3


def test_four_second_88_frame_check_under_five_seconds(tmp_path):
    # 22 fps gives exactly four seconds and 88 decoded frames. At 1024x576,
    # nearly 52 million protected pixels exercise the original scalar cost.
    width, height, count, fps = 1024, 576, 88, 22
    y, x = np.indices((height, width))
    source = np.stack((x % 256, y % 256, (x + y) % 256), axis=-1).astype(np.uint8)
    candidate = source.copy()
    candidate[96:120, 128:160] = 255 - candidate[96:120, 128:160]
    permission = np.zeros((height, width, 3), dtype=np.uint8)
    permission[96:120, 128:160] = 255
    # Lossless raw RGB keeps codec decompression cost out of this pixel-check
    # budget; the timed check still runs both real probes and both decoders.
    source_path = _video(tmp_path / "source.nut", [source.tobytes()] * count,
                         width=width, height=height, fps=fps, codec="rawvideo")
    candidate_path = _video(tmp_path / "candidate.nut", [candidate.tobytes()] * count,
                            width=width, height=height, fps=fps, codec="rawvideo")
    masks = [_mask(tmp_path / "mask.png", permission, during=[0, 4])]
    started = perf_counter()
    evidence = compose._verify_spatial_mask_complement(
        source=source_path, candidate=candidate_path, masks=masks, source_offset=0, fps=fps,
    )
    elapsed = perf_counter() - started
    print(f"CT-11c regional mask check: 4 s, 88 frames, 1024x576: {elapsed:.3f} s")
    assert evidence[0]["frame_count"] == count
    assert evidence[0]["protected_pixel_count_per_frame"] == width * height - 32 * 24
    assert evidence[0]["max_abs_channel_difference"] == 0
    assert elapsed < 5, f"regional mask check took {elapsed:.3f} s; budget is under 5 s"

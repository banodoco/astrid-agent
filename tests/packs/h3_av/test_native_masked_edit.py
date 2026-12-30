from __future__ import annotations

import hashlib
import json
import subprocess
from fractions import Fraction
from pathlib import Path

import pytest

from astrid.packs.h3_av.shared.compile import CompilationError, compile_preparation
from astrid.packs.h3_av.shared.request import normalize_request
from astrid.packs.h3_av.shared.prepare import PreparationError, prepare_request

PILL = {
    "version": 2, "duration": 5,
    "prompt": "The pill in the open palm is deep blue, not red; keep hand, lighting and motion identical.",
    "media": [
        {"id": "src", "asset": "matrix-clip", "role": "timeline", "modality": "video",
         "at": {"frame": 0}, "range": [90, 95],
         "edit": [{"stream": "video", "during": [1.5, 3.5], "mask": {"asset": "pill-mask"}, "guides": ["blue"]}]},
        {"id": "blue", "asset": "blue-pill-ref", "role": "reference", "modality": "image"}],
}
WATERMARK = {
    "version": 2, "duration": 12,
    "prompt": "Clean background in the lower-left corner, no logo or text.",
    "media": [{"id": "src", "asset": "clip", "role": "timeline", "modality": "video",
               "at": {"frame": 0}, "range": [0, 12],
               "edit": [{"stream": "video", "during": [0, 12], "mask": {"asset": "wm-mask"}}]}],
}


def _prepare(raw: dict, tmp_path: Path, *, asset_overrides: dict[str, str] | None = None) -> dict:
    request = normalize_request(raw)
    assets = {}
    width, height = raw.get("output", {}).get("size", [1024, 576])
    masks = {
        e["mask"]["asset"] for m in raw["media"] for e in m.get("edit", [])
        if "asset" in e.get("mask", {})
    }
    from PIL import Image
    for asset in masks:
        path = tmp_path / f"{asset}.png"
        Image.new("L", (width, height), 255).save(path)
        assets[asset] = str(path)
    for media in raw["media"]:
        asset = media["asset"]
        modality = media["modality"]
        if modality == "image":
            path = tmp_path / f"{asset}.png"
            Image.new("RGB", (128, 128), (32, 64, 128)).save(path)
        else:
            end = Fraction(media.get("range", [0, raw["duration"]])[1])
            if media["role"] == "reference" and "range" not in media:
                end = max(end, Fraction(2))
            path = tmp_path / f"{asset}.mkv" if modality == "video" else tmp_path / f"{asset}.wav"
            inputs = (["-f", "lavfi", "-i", f"color=c=blue:s={width}x{height}:r=24"]
                      if modality == "video" else [])
            subprocess.run(
                ["ffmpeg", "-v", "error", "-y", *inputs,
                 "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo",
                 "-t", str(float(end)), *(["-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
                                           "-threads", "6"]
                                           if modality == "video" else []),
                 "-c:a", "pcm_s16le", "-fflags", "+bitexact", str(path)],
                check=True, capture_output=True,
            )
        assets[asset] = str(path)
    assets.update(asset_overrides or {})
    return prepare_request(request, asset_map=assets)



def _graph(manifest: dict) -> str:
    return "\n".join(Path(row["path"]).read_text() for name, row in manifest["workflow"].items()
                     if name.endswith((".py", ".json")))


@pytest.mark.parametrize("raw", [PILL, WATERMARK], ids=["pill_recolour", "watermark"])
def test_doc_examples_compile_to_native_nodes(raw, tmp_path):
    manifest = compile_preparation(_prepare(raw, tmp_path), out_dir=tmp_path / "out")
    assert manifest["status"] == "compiled"
    text = _graph(manifest)
    for needed in ("H3V2VGranularFractionalDenoise", "VHS_LoadVideoFFmpeg"):
        assert needed in text
    assert "LanPaint" not in text


def _v2v_block(manifest: dict) -> str:
    text = Path(manifest["workflow"]["workflow.py"]["path"]).read_text()
    start = text.index("raw_call('H3V2VGranularFractionalDenoise'")
    return text[start:text.index(")\n", text.index("source_mask=", start))]


def test_mask_node_is_spatial_crop_disabled_audio_untouched(tmp_path):
    manifest = compile_preparation(_prepare(WATERMARK, tmp_path), out_dir=tmp_path / "out")
    block = _v2v_block(manifest)
    for fragment in ("mode='spatial'", "crop='disabled'", "audio_strength=0,",
                     "inside_strength=1.0,", "outside_strength=0,",
                     "source_mask=loadimagemask.out("):
        assert fragment in block, fragment
    from vibecomfy.cli_loader import load_workflow_any
    api = load_workflow_any(manifest["workflow"]["workflow.py"]["path"]).compile(
        "api", run_inputs=manifest["workflow_inputs"])
    edit = next(row["inputs"] for row in api.values() if row["class_type"] == "H3V2VGranularFractionalDenoise")
    audio = api[edit["source_audio"][0]]
    assert audio["class_type"] == "AudioConcat"
    assert audio["inputs"]["audio1"] == ["99", 2]
    assert audio["inputs"]["direction"] == "after"
    silence = api[audio["inputs"]["audio2"][0]]
    assert silence["class_type"] == "EmptyAudio"
    assert silence["inputs"]["duration"] == manifest["capabilities"]["generation_timing"]["trim_tail_frames"] / 24
    text = Path(manifest["workflow"]["workflow.py"]["path"]).read_text()
    assert "LoadImageMask(channel='red'" in text
    # The sampler and scheduler take the V2V node's model and latent.
    assert "latent_image=h3v2vgranularfractionaldenoise.out('latent')" in text
    assert "model=h3v2vgranularfractionaldenoise.out('model')" in text


def test_source_window_comes_from_range(tmp_path):
    manifest = compile_preparation(_prepare(PILL, tmp_path), out_dir=tmp_path / "out")
    text = Path(manifest["workflow"]["workflow.py"]["path"]).read_text()
    assert "start_time=90.0" in text and "frame_load_cap=120" in text


def test_rectangle_masks_bind_resolved_static_region(tmp_path):
    raw = json.loads(json.dumps(WATERMARK))
    raw["media"][0]["edit"][0]["mask"] = {"rectangle": [0, 0, 10, 10]}
    manifest = compile_preparation(_prepare(raw, tmp_path), out_dir=tmp_path / "out")
    from vibecomfy.cli_loader import load_workflow_any
    workflow = load_workflow_any(manifest["workflow"]["workflow.py"]["path"])
    api = workflow.compile("api", run_inputs=manifest["workflow_inputs"])
    mask = next(row for row in api.values() if row["class_type"] == "LoadImageMask")
    assert mask["inputs"]["channel"] == "red"
    assert manifest["capabilities"]["edit_binding"]["during_frames"] == [0, 288]


def _video_mask_prepare(tmp_path: Path, frames: int, *, mask_path: Path | None = None) -> dict:
    from tests.packs.h3_av.test_moving_masks import _mask_video

    raw = json.loads(json.dumps(PILL))
    raw["media"][0]["edit"][0]["mask"] = {"asset": "pill-mask"}
    mask = mask_path or tmp_path / "pill-mask.mkv"
    if mask_path is None:
        _mask_video(mask, frames=frames)
        if frames == 120:
            # Public preparation admits permission only inside the authored edit.
            decoded = subprocess.run(
                ["ffmpeg", "-v", "error", "-i", str(mask), "-f", "rawvideo", "-pix_fmt", "gray", "-"],
                check=True, capture_output=True,
            ).stdout
            frame_bytes = 1024 * 576
            bounded = b"\x00" * (36 * frame_bytes) + decoded[36 * frame_bytes:84 * frame_bytes] + b"\x00" * (36 * frame_bytes)
            subprocess.run(
                ["ffmpeg", "-v", "error", "-y", "-f", "rawvideo", "-pix_fmt", "gray", "-s", "1024x576", "-r", "24",
                 "-i", "-", "-c:v", "ffv1", "-pix_fmt", "gray", str(mask)],
                input=bounded, check=True, capture_output=True,
            )
    return _prepare(raw, tmp_path, asset_overrides={"pill-mask": str(mask)})



@pytest.mark.ffmpeg
def test_native_masked_edit_video_mask_binding(tmp_path):
    import zipfile

    # The legacy 12px fixture below vanishes; use visible moving support here.
    import subprocess
    mask = tmp_path / "large-moving-mask.mkv"
    frames = []
    for index in range(120):
        pixels = bytearray(1024 * 576)
        x0 = 2 * index
        for y in range(8, 40) if 36 <= index < 84 else ():
            pixels[y * 1024 + x0:y * 1024 + x0 + 32] = b"\xff" * 32
        frames.append(bytes(pixels))
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "rawvideo", "-pix_fmt", "gray", "-s", "1024x576", "-r", "24", "-i", "-", "-c:v", "ffv1", "-pix_fmt", "gray", str(mask)], input=b"".join(frames), check=True, capture_output=True)
    prepared = _video_mask_prepare(tmp_path, 120, mask_path=mask)
    manifest = compile_preparation(prepared, out_dir=tmp_path / "out")
    text = Path(manifest["workflow"]["workflow.py"]["path"]).read_text()
    assert "start_time=0.0" in text and text.count("frame_load_cap=120") == 2
    assert "imagetomask = ImageToMask(" in text
    from vibecomfy.cli_loader import load_workflow_any
    api = load_workflow_any(manifest["workflow"]["workflow.py"]["path"]).compile(
        "api", run_inputs=manifest["workflow_inputs"])
    mask = next(row for row in api.values() if row["class_type"] == "ImageToMask")
    batch = api[mask["inputs"]["image"][0]]
    assert batch["class_type"] == "ImageBatch"
    loader = api[batch["inputs"]["image1"][0]]
    assert loader["class_type"] == "VHS_LoadVideoFFmpeg"
    assert loader["inputs"]["start_time"] == 0
    assert loader["inputs"]["frame_load_cap"] == 120
    preserve = api[batch["inputs"]["image2"][0]]
    assert preserve["class_type"] == "EmptyImage"
    assert preserve["inputs"]["color"] == 0
    assert preserve["inputs"]["batch_size"] == 4
    assert "channel='red'" in text and "LoadImageMask" not in text
    block = _v2v_block(manifest)
    assert "mode='spatial'" in block and "source_mask=imagetomask.out('MASK')" in block
    assert "node=ref('vhs_loadvideoffmpeg_2'), field='video'" in text and "'video_mask_0'" in text
    assert "vhs_loadvideoffmpeg_2.out('MASK')" not in text
    assert manifest["capabilities"]["mask_binding"] == "per-frame video mask"
    archives = [Path(row["path"]) for row in _all_files(manifest) if str(row["path"]).endswith("managed-assets.zip")]
    assert archives, "managed-assets.zip missing"
    row = next(row for row in manifest["managed_assets"]["manifest"]["assets"]
               if row["binding"] == "video_mask_0")
    with zipfile.ZipFile(archives[0]) as zf:
        assert hashlib.sha256(zf.read(row["member"])).hexdigest() == row["sha256"]


@pytest.mark.ffmpeg
def test_legacy_moving_mask_vanishing_grant_is_refused(tmp_path):
    with pytest.raises(CompilationError, match=r"grant occurrence-1\.edit\[0\] vanishes"):
        compile_preparation(_video_mask_prepare(tmp_path, 120), out_dir=tmp_path / "out")


def _all_files(manifest: dict):
    stack = [manifest]
    while stack:
        item = stack.pop()
        if isinstance(item, dict):
            if "path" in item and isinstance(item["path"], str):
                yield item
            stack.extend(item.values())
        elif isinstance(item, list):
            stack.extend(item)


@pytest.mark.ffmpeg
def test_native_masked_edit_video_mask_frame_mismatch_raises(tmp_path):
    with pytest.raises(PreparationError) as caught:
        compile_preparation(_video_mask_prepare(tmp_path, 100), out_dir=tmp_path / "out")
    assert str(caught.value) == "mask video 'pill-mask': regional video mask 'pill-mask' has 100 frames; expected 120"
    assert not (tmp_path / "out").exists()


def _multi_grant_request():
    return {"version": 2, "duration": 1, "prompt": "A scene", "media": [{
        "id": "source", "asset": "clip", "role": "timeline", "modality": "video",
        "at": {"frame": 0}, "range": [0, 1], "edit": [
            {"stream": "video", "during": [0, 1], "mask": {"rectangle": [0, 0, 128, 128]}, "strength": 0.25},
            {"stream": "video", "during": [0, 1], "mask": {"rectangle": [64, 0, 128, 128]}, "strength": 0.75},
        ],
    }]}


def test_multiple_grants_emit_independent_sampler_strength_mask(tmp_path):
    import io
    import subprocess
    import zipfile
    from PIL import Image

    raw = _multi_grant_request()
    raw["media"][0]["edit"][0]["during"] = [0, 0.75]
    raw["media"][0]["edit"][1]["during"] = [0.25, 1]
    compiled = compile_preparation(_prepare(raw, tmp_path), out_dir=tmp_path / "out")
    assert compiled["capabilities"]["sampler_mask_precision"] == "8-bit"
    row = next(row for row in compiled["managed_assets"]["manifest"]["assets"] if row["binding"] == "video_mask_0")
    with zipfile.ZipFile(compiled["managed_assets"]["path"]) as archive:
        mask = tmp_path / "strength.mkv"
        mask.write_bytes(archive.read(row["member"]))
    frame = subprocess.run(["ffmpeg", "-v", "error", "-i", str(mask), "-frames:v", "1", "-f", "image2pipe", "-vcodec", "png", "-"], check=True, capture_output=True).stdout
    with Image.open(io.BytesIO(frame)) as image:
        image = image.convert("L")
        assert image.getpixel((32, 32)) == 64
        assert image.getpixel((96, 32)) == 64
        assert image.getpixel((300, 32)) == 0
    overlap = subprocess.run(["ffmpeg", "-v", "error", "-i", str(mask), "-vf", "select=eq(n\\,12)", "-frames:v", "1", "-f", "image2pipe", "-vcodec", "png", "-"], check=True, capture_output=True).stdout
    with Image.open(io.BytesIO(overlap)) as image:
        assert image.convert("L").getpixel((96, 32)) == 191


def test_zero_strength_keeps_source_but_does_not_suppress_overlap():
    from astrid.packs.h3_av.shared.prepare import _v2_mask_schedule
    raw = _multi_grant_request()
    raw["media"][0]["edit"][0]["strength"] = 0
    schedule = _v2_mask_schedule(normalize_request(raw))
    assert len(schedule["video"]["changes"]) == 1
    assert schedule["video"]["generated_intervals"] == [[0.0, 1.0]]
    raw["media"][0]["edit"][1]["strength"] = 0
    schedule = _v2_mask_schedule(normalize_request(raw))
    assert schedule["video"]["changes"] == []
    assert schedule["video"]["protected_intervals"] == [[0.0, 1.0]]


def test_grant_that_vanishes_on_model_grid_names_the_grant(tmp_path):
    raw = _multi_grant_request()
    raw["media"][0]["edit"] = [raw["media"][0]["edit"][0]]
    raw["media"][0]["edit"][0]["mask"] = {"rectangle": [0, 0, 1, 1]}
    with pytest.raises(CompilationError, match=r"grant occurrence-1\.edit\[0\] vanishes"):
        compile_preparation(_prepare(raw, tmp_path), out_dir=tmp_path / "out")


@pytest.mark.ffmpeg
def test_visible_moving_mask_composes_pixels_on_both_sides(tmp_path):
    import subprocess
    from tests.packs.h3_av.test_moving_masks import _fixtures, _prepare as prepare_composition
    from astrid.packs.h3_av.shared.compose import compose_candidate

    source, generated = _fixtures(tmp_path)
    mask = tmp_path / "visible-mask.mkv"
    frames = []
    for index in range(24):
        frame = bytearray(b"\x00\x00\x00" * (1024 * 576))
        for y in range(8, 40):
            x = index * 2
            offset = (y * 1024 + x) * 3
            frame[offset:offset + 32 * 3] = b"\xff\xff\xff" * 32
        frames.append(bytes(frame))
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", "1024x576", "-r", "24", "-i", "-", "-c:v", "ffv1", "-pix_fmt", "gbrp", str(mask)], input=b"".join(frames), check=True, capture_output=True)
    preparation = prepare_composition(source, mask)
    result = compose_candidate(preparation=preparation, generated=generated, source=source, out_dir=tmp_path / "composed")
    def first_frame(path):
        return subprocess.run(["ffmpeg", "-v", "error", "-i", str(path), "-frames:v", "1", "-vf", "scale=1024:576:flags=lanczos,format=gbrp,format=rgb24", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"], check=True, capture_output=True).stdout
    original, replacement, delivered = map(first_frame, (source, generated, result["candidate"]["path"]))
    def pixel(data, x, y):
        offset = (y * 1024 + x) * 3
        return data[offset:offset + 3]
    assert pixel(delivered, 12, 12) == pixel(replacement, 12, 12)
    assert pixel(delivered, 80, 12) == pixel(original, 80, 12)
    from astrid.packs.h3_av.shared.verify import verify_candidate
    verification = verify_candidate(preparation=preparation, composition=result, source=source)
    evidence = verification["preservation"]["spatial_complement"][0]
    assert evidence["protected_pixel_count_per_frame"] == [1024 * 576 - 32 * 32] * 24


@pytest.mark.parametrize("conflict", ["seed", "references"])
def test_shared_pass_refuses_conflicting_grant_controls(tmp_path, conflict):
    raw = _multi_grant_request()
    if conflict == "seed":
        raw["media"][0]["edit"][0]["seed"] = 1
        raw["media"][0]["edit"][1]["seed"] = 2
    else:
        raw["media"].extend([
            {"id": "a", "asset": "a", "role": "reference", "modality": "image"},
            {"id": "b", "asset": "b", "role": "reference", "modality": "image"},
        ])
        raw["media"][0]["edit"][0]["guides"] = ["a"]
        raw["media"][0]["edit"][1]["guides"] = ["b"]
    with pytest.raises(CompilationError, match="separate sequential passes"):
        compile_preparation(_prepare(raw, tmp_path), out_dir=tmp_path / "out")


@pytest.mark.ffmpeg
def test_zero_strength_composition_keeps_source_and_positive_overlap_wins(tmp_path):
    import subprocess
    from tests.packs.h3_av.test_moving_masks import _fixtures
    from astrid.packs.h3_av.shared.compose import compose_candidate
    from astrid.packs.h3_av.shared.prepare import prepare_request

    source, generated = _fixtures(tmp_path)
    raw = _multi_grant_request()
    raw["media"][0]["edit"][0]["strength"] = 0
    def decode(path):
        return subprocess.run(["ffmpeg", "-v", "error", "-i", str(path), "-frames:v", "1", "-vf", "scale=1024:576:flags=lanczos,format=gbrp,format=rgb24", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"], check=True, capture_output=True).stdout
    def pixel(data, x, y):
        offset = (y * 1024 + x) * 3
        return data[offset:offset + 3]
    prepared = prepare_request(normalize_request(raw), asset_map={"clip": str(source)})
    result = compose_candidate(preparation=prepared, generated=generated, source=source, out_dir=tmp_path / "positive")
    original, replacement, delivered = map(decode, (source, generated, result["candidate"]["path"]))
    assert pixel(delivered, 32, 32) == pixel(original, 32, 32)
    assert pixel(delivered, 96, 32) == pixel(replacement, 96, 32)
    assert pixel(delivered, 300, 32) == pixel(original, 300, 32)
    raw["media"][0]["edit"][1]["strength"] = 0
    prepared = prepare_request(normalize_request(raw), asset_map={"clip": str(source)})
    result = compose_candidate(preparation=prepared, generated=generated, source=source, out_dir=tmp_path / "zero")
    assert Path(result["candidate"]["path"]).read_bytes() == source.read_bytes()


def test_mask_verification_uses_only_the_red_permission_channel():
    from astrid.packs.h3_av.shared.compose import _protected_from_rgb
    # Black, green-only and blue-only pixels are protected; red is editable.
    assert _protected_from_rgb(bytes((0, 0, 0, 0, 255, 0, 0, 0, 255, 255, 0, 0))) == [0, 1, 2]


def test_partial_window_mask_preprocessing_preserves_red_and_green_channels(tmp_path):
    import subprocess
    from astrid.packs.h3_av.shared.compile import _bounded_edit_mask

    raw = bytearray(b"\x00\xff\x00" * (1024 * 576))
    for y in range(8, 40):
        start = (y * 1024 + 8) * 3
        raw[start:start + 32 * 3] = b"\xff\x00\x00" * 32
    mask = tmp_path / "colored-mask.mkv"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", "1024x576", "-r", "24", "-i", "-", "-c:v", "ffv1", "-pix_fmt", "gbrp", str(mask)], input=bytes(raw) * 3, check=True, capture_output=True)
    bounded = _bounded_edit_mask(mask, kind="video", frames=3, during=(1, 2), destination=tmp_path)
    decoded = subprocess.run(["ffmpeg", "-v", "error", "-i", str(bounded), "-f", "rawvideo", "-pix_fmt", "rgb24", "-"], check=True, capture_output=True).stdout
    frame_bytes = 1024 * 576 * 3
    def pixel(frame, x, y):
        offset = frame * frame_bytes + (y * 1024 + x) * 3
        return decoded[offset:offset + 3]
    assert pixel(0, 12, 12) == b"\x00\x00\x00"
    assert pixel(1, 12, 12) == b"\xff\x00\x00"
    assert pixel(1, 80, 12) == b"\x00\xff\x00"
    assert pixel(2, 12, 12) == b"\x00\x00\x00"
    assert set(decoded[0::3]) <= {0, 255}


@pytest.mark.ffmpeg
def test_intermediate_red_video_permission_is_refused(tmp_path):
    import subprocess

    raw = _multi_grant_request()
    raw["media"][0]["edit"] = [raw["media"][0]["edit"][0]]
    raw["media"][0]["edit"][0]["mask"] = {"asset": "mask"}
    mask = tmp_path / "nonbinary-mask.mkv"
    # Plan 59 daa019ad requires equal channels before checking binary values.
    frame = bytes((128, 128, 128)) * (1024 * 576)
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", "1024x576", "-r", "24", "-i", "-", "-c:v", "ffv1", "-pix_fmt", "gbrp", str(mask)], input=frame * 24, check=True, capture_output=True)
    with pytest.raises(PreparationError) as caught:
        prepared = _prepare(raw, tmp_path, asset_overrides={"mask": str(mask)})
        compile_preparation(prepared, out_dir=tmp_path / "out")
    assert str(caught.value) == "mask video 'mask' frame 0 has values other than 0 and 255"
    assert not (tmp_path / "out").exists()


def test_masked_edit_accepts_nine_images_and_video_reference(tmp_path):
    from vibecomfy.cli_loader import load_workflow_any
    raw = _multi_grant_request()
    raw["media"][0]["edit"] = [raw["media"][0]["edit"][0]]
    raw["media"].extend({"id": f"image-{i}", "asset": f"image-{i}", "role": "reference", "modality": "image"} for i in range(9))
    raw["media"].append({"id": "video", "asset": "video", "role": "reference", "modality": "video", "audio": False})
    compilation = compile_preparation(_prepare(raw, tmp_path), out_dir=tmp_path / "out")
    caps = compilation["capabilities"]
    assert caps["effective_reference_count"] == 10
    assert caps["reference_modality_counts"] == {"image": 9, "video": 1, "audio": 0}
    workflow = load_workflow_any(compilation["workflow"]["workflow.py"]["path"])
    api = workflow.compile("api", run_inputs=compilation["workflow_inputs"])
    target = next(node for node in api.values() if node["class_type"] == "MiniMaxH3ReferenceToVideo")
    assert sum(name.startswith("ref_images.") for name in target["inputs"]) == 9
    assert "ref_videos.ref_video_0" in target["inputs"]


@pytest.mark.parametrize("images,videos,audios,limit", [(10, 0, 0, "builder slots"), (0, 4, 0, "builder slots"), (0, 0, 4, "builder slots"), (9, 3, 1, "conditioning files")])
def test_masked_edit_enforces_each_reference_limit(tmp_path, images, videos, audios, limit):
    raw = _multi_grant_request()
    raw["media"][0]["edit"] = [raw["media"][0]["edit"][0]]
    for modality, count in (("image", images), ("video", videos), ("audio", audios)):
        for index in range(count):
            item = {"id": f"{modality}-{index}", "asset": f"{modality}-{index}", "role": "reference", "modality": modality}
            if modality == "video":
                item["audio"] = False
            raw["media"].append(item)
    with pytest.raises(PreparationError) as caught:
        compile_preparation(_prepare(raw, tmp_path), out_dir=tmp_path / "out")

    prefix = "builder slots {'image': 9, 'video': 3, 'audio': 3}: "
    expected = {
        (10, 0, 0): prefix + "image has 10 references (limit 9)",
        (0, 4, 0): prefix + "video has 4 references (limit 3)",
        (0, 0, 4): prefix + "audio has 4 references (limit 3)",
        (9, 3, 1): "conditioning files 12: supplied conditioning occurrences exceed 12",
    }
    assert str(caught.value) == expected[images, videos, audios]
    assert not (tmp_path / "out").exists()


@pytest.mark.ffmpeg
@pytest.mark.parametrize("red_outside", [False, True])
def test_public_preparation_validates_only_red_mask_channel(tmp_path, red_outside):
    import subprocess
    from tests.packs.h3_av.test_moving_masks import _fixtures
    from astrid.packs.h3_av.shared.prepare import PreparationError, prepare_request

    source, _ = _fixtures(tmp_path)
    # Plan 59 daa019ad requires equal RGB channels for video masks.
    mask = tmp_path / "grayscale-mask.mkv"
    frames = []
    for index in range(24):
        if 6 <= index < 18:
            pixel = b"\xff\xff\xff"  # all channels grant permission
        elif red_outside and index == 0:
            pixel = b"\xff\xff\xff"
        else:
            pixel = b"\x00\x00\x00"  # no permission
        frames.append(pixel * (1024 * 576))
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", "1024x576", "-r", "24", "-i", "-", "-c:v", "ffv1", "-pix_fmt", "gbrp", str(mask)], input=b"".join(frames), check=True, capture_output=True)
    raw = {"version": 2, "duration": 1, "prompt": "Edit", "media": [{
        "asset": "source", "role": "timeline", "modality": "video", "at": {"frame": 0}, "range": [0, 1],
        "edit": [{"stream": "video", "during": [0.25, 0.75], "mask": {"asset": "mask"}}],
    }]}
    request = normalize_request(raw)
    if red_outside:
        with pytest.raises(PreparationError, match="non-zero outside"):
            prepare_request(request, asset_map={"source": str(source), "mask": str(mask)})
    else:
        prepared = prepare_request(request, asset_map={"source": str(source), "mask": str(mask)})
        assert prepared["mask_schedule"]["video"]["generated_intervals"] == [[0.25, 0.75]]

@pytest.mark.parametrize("size", [(1024, 576), (512, 288), (768, 448)])
def test_masked_canvas_is_emitted(tmp_path, size):
    from vibecomfy.cli_loader import load_workflow_any
    raw = json.loads(json.dumps(WATERMARK))
    raw["output"] = {"size": list(size)}
    compiled = compile_preparation(_prepare(raw, tmp_path), out_dir=tmp_path / "out")
    api = load_workflow_any(compiled["workflow"]["workflow.py"]["path"]).compile("api", run_inputs=compiled["workflow_inputs"])
    sized = [(row["class_type"], key, value) for row in api.values() for key, value in row["inputs"].items() if key in ("width", "height")]
    assert sorted(sized) == sorted([("MiniMaxH3ReferenceToVideo", "width", size[0]), ("MiniMaxH3ReferenceToVideo", "height", size[1])])
    assert compiled["size"] == {"width": size[0], "height": size[1]}



def test_mixed_audio_composition_is_sample_exact_per_stereo_channel(tmp_path):
    import struct
    import subprocess
    import wave
    from astrid.packs.h3_av.shared.compose import _compose_media, _decode_exact_pcm, _exact_audio_for_request

    rate = 48000
    def write_audio(path, samples):
        with wave.open(str(path), "wb") as stream:
            stream.setnchannels(2)
            stream.setsampwidth(2)
            stream.setframerate(rate)
            stream.writeframes(b"".join(struct.pack("<hh", left, right) for left, right in samples))
    source_wav, generated_wav, fixed_wav = (tmp_path / name for name in ("source.wav", "generated.wav", "fixed.wav"))
    source_samples = [(100 + i % 100, -500 - i % 100) for i in range(rate * 2)]
    generated_samples = [(1000 + i % 100, -1500 - i % 100) for i in range(rate * 2)]
    fixed_samples = [(2000 + i % 100, -2500 - i % 100) for i in range(rate)]
    write_audio(source_wav, source_samples)
    write_audio(generated_wav, generated_samples)
    write_audio(fixed_wav, fixed_samples)
    source, generated = tmp_path / "source.mkv", tmp_path / "generated.mkv"
    for audio, output in ((source_wav, source), (generated_wav, generated)):
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "color=size=32x32:rate=24:duration=2",
                        "-i", str(audio), "-c:v", "ffv1", "-c:a", "pcm_s16le", str(output)], check=True)
    preparation = {"request": {"version": 2, "media": [
        {"occurrence_id": "occurrence-1", "role": "timeline", "edit": [
            {"stream": "audio", "action": "generate", "resolved": {"range": [10000, 30001]}, "guides": ["fixed"]},
            {"stream": "audio", "action": "generate", "resolved": {"range": [50001, 70000]}},
        ]},
        {"id": "fixed", "occurrence_id": "occurrence-2", "asset": "voice", "role": "reference", "use": "replacement",
         "resolved_range": [1, rate]},
    ]}, "assets": [{"asset": "voice", "path": str(fixed_wav), "status": "resolved"}]}
    prepared = _exact_audio_for_request(preparation, source=source, generated=generated,
                                        destination=tmp_path / "prepared.wav", duration=2, source_offset=0)
    expected = source_samples[:10000] + fixed_samples[1:20002] + source_samples[30001:50001] + generated_samples[50001:70000] + source_samples[70000:]
    assert prepared is not None
    output = tmp_path / "delivered.mkv"
    _compose_media(source=source, generated=generated, destination=output, duration=2, generated_video=[],
                   generated_audio=[[10000 / rate, 30001 / rate], [50001 / rate, 70000 / rate]],
                   source_offset=0, exact_audio_path=prepared[0])
    decoded, channels = _decode_exact_pcm(output)
    assert channels == 2
    assert decoded == b"".join(struct.pack("<hh", left, right) for left, right in expected)
"""Focused source/generated audio segment coverage for masked edits."""

from astrid.packs.h3_av.shared.compose import _segments


def test_audio_window_retains_the_source_on_both_sides():
    assert _segments(5, [[1, 2], [3, 4]]) == [
        (0.0, 1.0, False), (1.0, 2.0, True), (2.0, 3.0, False),
        (3.0, 4.0, True), (4.0, 5.0, False),
    ]


def test_asymmetric_stereo_pcm_splices_exact_samples_and_fixed_wins():
    import struct
    from astrid.packs.h3_av.shared.compose import _splice_exact_pcm

    def pcm(samples):
        return b"".join(struct.pack("<hh", left, right) for left, right in samples)

    source = pcm([(1, -11), (2, -12), (3, -13), (4, -14), (5, -15), (6, -16)])
    generated = pcm([(101, -101), (102, -102), (103, -103), (104, -104), (105, -105), (106, -106)])
    fixed = pcm([(201, -201), (202, -202), (203, -203)])
    delivered = _splice_exact_pcm(source, channels=2, total_samples=6, generated=generated,
                                  generated_spans=[(1, 5)], fixed_spans=[(2, 4, fixed, 1)])
    assert delivered == pcm([(1, -11), (102, -102), (202, -202), (203, -203), (105, -105), (6, -16)])


def test_pcm_decode_rejects_noncanonical_kept_rate_and_wrong_layout(tmp_path):
    import wave
    import pytest
    from astrid.packs.h3_av.shared.compose import CompositionError, _decode_exact_pcm

    clip = tmp_path / "mono.wav"
    with wave.open(str(clip), "wb") as output:
        output.setnchannels(1)
        output.setsampwidth(2)
        output.setframerate(44100)
        output.writeframes(b"\x00\x00" * 100)
    with pytest.raises(CompositionError, match="48000 Hz"):
        _decode_exact_pcm(clip)
    with pytest.raises(CompositionError, match="layout"):
        _decode_exact_pcm(clip, expected_channels=2, generated=True)


def test_fixed_audio_is_spliced_into_managed_v2v_source(tmp_path):
    import copy
    import subprocess
    from astrid.packs.h3_av.shared.compose import _decode_exact_pcm
    from vibecomfy.cli_loader import load_workflow_any

    source, voice = tmp_path / "scene.mkv", tmp_path / "voice.wav"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "color=size=1024x576:rate=24:duration=2",
                    "-f", "lavfi", "-i", "sine=frequency=330:sample_rate=48000:duration=2",
                    "-c:v", "ffv1", "-c:a", "pcm_s16le", str(source)], check=True)
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=frequency=880:sample_rate=48000:duration=2",
                    "-c:a", "pcm_s16le", str(voice)], check=True)
    raw = {"version": 2, "duration": 2, "prompt": "Edit", "media": [
        {"id": "source", "asset": "scene", "role": "timeline", "modality": "video", "at": {"frame": 0},
         "range": [0, 2], "edit": [
             {"stream": "video", "during": [0, 2], "mask": {"rectangle": [0, 0, 128, 128]}, "guides": []},
             {"stream": "audio", "during": [0.5, 1.5], "guides": ["fixed"]}]},
        {"id": "fixed", "asset": "voice", "role": "reference", "modality": "audio", "range": [0, 2]},
    ]}
    request = normalize_request(raw)
    preparation = prepare_request(request, asset_map={"scene": str(source), "voice": str(voice)})
    manifest = compile_preparation(preparation, out_dir=tmp_path / "out")
    api = load_workflow_any(manifest["workflow"]["workflow.py"]["path"]).compile("api", run_inputs=manifest["workflow_inputs"])
    v2v = next(row["inputs"] for row in api.values() if row["class_type"] == "H3V2VGranularFractionalDenoise")
    concat = api[v2v["source_audio"][0]]
    loader = api[concat["inputs"]["audio1"][0]]
    assert loader["class_type"] == "LoadAudio"
    assert v2v["audio_strength"] == 0
    source_pcm, _ = _decode_exact_pcm(source)
    voice_pcm, _ = _decode_exact_pcm(voice)
    prepared_pcm, _ = _decode_exact_pcm(tmp_path / "out" / "source-with-fixed-audio.wav")
    assert prepared_pcm == source_pcm[:24000 * 2] + voice_pcm[:48000 * 2] + source_pcm[72000 * 2:]


def test_zero_strength_audio_keeps_source_and_positive_overlap_wins(tmp_path):
    import copy

    raw = copy.deepcopy(WATERMARK)
    prepared = _prepare(raw, tmp_path)
    raw["media"][0]["edit"].append({"stream": "audio", "during": [1, 3], "strength": 0})
    prepared = _prepare(raw, tmp_path)
    manifest = compile_preparation(prepared, out_dir=tmp_path / "zero")
    assert manifest["status"] == "compiled"
    block = _v2v_block(manifest)
    assert "audio_strength=0," in block
    raw["media"][0]["edit"].append({"stream": "audio", "during": [2, 4], "strength": 0.5})
    prepared = _prepare(raw, tmp_path)
    manifest = compile_preparation(prepared, out_dir=tmp_path / "overlap")
    requested = manifest["capabilities"]["audio_time_mask"]["requested_frame_values"]
    assert requested[24:48] == [0] * 24
    assert requested[48:96] == [0.5] * 48
    from vibecomfy.cli_loader import load_workflow_any
    api = load_workflow_any(manifest["workflow"]["workflow.py"]["path"]).compile("api", run_inputs=manifest["workflow_inputs"])
    setter = next(row["inputs"] for row in api.values() if row["class_type"] == "MiniMaxH3SetAVNoiseMask")
    assert "video_mask" not in setter
    assert api[setter["latent"][0]]["class_type"] == "H3V2VGranularFractionalDenoise"
    sampler = next(row["inputs"] for row in api.values() if row["class_type"] == "SamplerCustomAdvanced")
    assert sampler["latent_image"][0] == next(key for key, row in api.items() if row["class_type"] == "MiniMaxH3SetAVNoiseMask")


def test_audio_mask_sample_overlap_and_managed_binding(tmp_path):
    import copy
    import struct
    import subprocess
    import zipfile
    from vibecomfy.cli_loader import load_workflow_any

    raw = copy.deepcopy(WATERMARK)
    prepared = _prepare(raw, tmp_path)
    raw["media"][0]["edit"].append({"stream": "audio", "during": ["2001/48000", "3999/48000"], "strength": 0.5})
    prepared = _prepare(raw, tmp_path)
    output = tmp_path / "compiled"
    manifest = compile_preparation(prepared, out_dir=output)
    values = manifest["capabilities"]["audio_time_mask"]
    assert values["requested_frame_values"][:3] == [0, pytest.approx(1998 * 0.5 / 2000), 0]
    assert values["decoded_frame_values"][1] == pytest.approx(values["requested_frame_values"][1], abs=0.5 / 65535)
    binding = next(row for row in manifest["managed_assets"]["manifest"]["assets"] if row["binding"] == "audio_time_mask")
    member = binding["member"]
    graph_filename = manifest["workflow_inputs"]["audio_time_mask"]
    assert Path(member).name == graph_filename
    with zipfile.ZipFile(manifest["managed_assets"]["path"]) as archive:
        packaged = archive.read(member)
        assert packaged == (output / "audio-time-mask.mkv").read_bytes()
        assert hashlib.sha256(packaged).hexdigest() == binding["sha256"]
    api = load_workflow_any(manifest["workflow"]["workflow.py"]["path"]).compile("api", run_inputs=manifest["workflow_inputs"])
    loader_id, loader = next((key, row) for key, row in api.items() if row["class_type"] == "VHS_LoadVideoFFmpeg" and row["inputs"].get("video") == graph_filename)
    converter_id, converter = next((key, row) for key, row in api.items() if row["class_type"] == "ImageToMask" and row["inputs"].get("image") == [loader_id, 0])
    assert converter["inputs"]["channel"] == "red"
    crop_id, crop = next((key, row) for key, row in api.items() if row["class_type"] == "CropMask" and row["inputs"].get("mask") == [converter_id, 0])
    assert (crop["inputs"]["width"], crop["inputs"]["height"]) == (1, 1)
    setter = next(row for row in api.values() if row["class_type"] == "MiniMaxH3SetAVNoiseMask")
    assert setter["inputs"]["audio_mask"] == [crop_id, 0]
    assert "video_mask" not in setter["inputs"]
    raw_bytes = subprocess.run(["ffmpeg", "-v", "error", "-i", str(output / "audio-time-mask.mkv"),
                                "-pix_fmt", "rgba64le", "-f", "rawvideo", "-"], check=True, capture_output=True).stdout
    assert len(raw_bytes) == len(values["decoded_frame_values"]) * 512
    observed = [struct.unpack_from("<H", raw_bytes, index * 512)[0] / 65535 for index in range(len(values["decoded_frame_values"]))]
    assert observed == values["decoded_frame_values"]


@pytest.mark.ffmpeg
def test_mixed_fixed_and_generated_audio_delivers_exact_pcm_and_masked_picture(tmp_path):
    import subprocess
    from astrid.packs.h3_av.shared.compose import compose_candidate, _decode_exact_pcm
    from astrid.packs.h3_av.shared.prepare import prepare_request
    from tests.packs.h3_av.test_moving_masks import _fixtures

    source, generated = _fixtures(tmp_path)
    distinct_source = tmp_path / "distinct-source.mkv"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(source), "-f", "lavfi", "-i",
                    "sine=frequency=440:sample_rate=48000:duration=0.5", "-f", "lavfi", "-i",
                    "sine=frequency=550:sample_rate=48000:duration=0.5", "-filter_complex", "[1:a][2:a]concat=n=2:v=0:a=1[a]",
                    "-map", "0:v:0", "-map", "[a]", "-c:v", "copy", "-c:a", "pcm_s16le", str(distinct_source)], check=True)
    source = distinct_source
    voice = tmp_path / "voice.wav"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                    "sine=frequency=660:sample_rate=48000:duration=4", "-c:a", "pcm_s16le", str(voice)], check=True)
    raw = {"version": 2, "duration": 1, "prompt": "Edit the mouth", "media": [
        {"id": "source", "asset": "scene", "role": "timeline", "modality": "video", "at": {"frame": 0},
         "range": [0, 1], "edit": [
             {"stream": "video", "during": [0, 1], "mask": {"rectangle": [0, 0, 128, 128]}, "guides": ["speaker"]},
             {"stream": "audio", "during": ["5000/48000", "15001/48000"], "guides": ["fixed"]},
             {"stream": "audio", "during": ["25001/48000", "35003/48000"]},
         ]},
        {"id": "fixed", "asset": "voice", "role": "reference", "modality": "audio", "range": ["1/48000", "10002/48000"]},
        {"id": "speaker", "asset": "voice", "role": "reference", "modality": "audio", "range": [2, 4]},
    ]}
    request = normalize_request(raw)
    preparation = prepare_request(request, asset_map={"scene": str(source), "voice": str(voice)})
    manifest = compile_preparation(preparation, out_dir=tmp_path / "compiled")
    assert manifest["capabilities"]["reference_modality_counts"]["audio"] == 1
    mask = manifest["capabilities"]["audio_time_mask"]
    assert mask["requested_frame_values"][5] == 0
    assert mask["requested_frame_values"][12] == pytest.approx(999 / 2000)
    result = compose_candidate(preparation=preparation, generated=generated, source=source, out_dir=tmp_path / "composed")
    source_pcm, channels = _decode_exact_pcm(source)
    generated_pcm, _ = _decode_exact_pcm(generated, expected_channels=channels, generated=True)
    voice_pcm, _ = _decode_exact_pcm(voice, expected_channels=channels)
    delivered, _ = _decode_exact_pcm(Path(result["candidate"]["path"]), expected_channels=channels)
    stride = channels * 2
    expected = (source_pcm[:5000 * stride] + voice_pcm[1 * stride:10002 * stride] +
                source_pcm[15001 * stride:25001 * stride] + generated_pcm[25001 * stride:35003 * stride] +
                source_pcm[35003 * stride:48000 * stride])
    assert delivered == expected
    delivered_spans = result["composition"]["exact_audio"]["delivered_spans"]
    assert [row["source"] for row in delivered_spans] == ["source", "fixed", "source", "generated", "source"]
    assert manifest["capabilities"]["expected_delivered_audio_spans"] == delivered_spans
    assert [(row["samples"], row["use"]) for row in manifest["capabilities"]["requested_audio_grants"]] == [
        ([5000, 15001], "fixed"), ([25001, 35003], "generated")]
    def decode_frames(path):
        return subprocess.run(["ffmpeg", "-v", "error", "-i", str(path), "-vf",
                               "scale=1024:576:flags=lanczos,format=gbrp,format=rgb24", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
                              check=True, capture_output=True).stdout
    original, standin, actual = map(decode_frames, (source, generated, result["candidate"]["path"]))
    row_bytes, frame_bytes = 1024 * 3, 1024 * 576 * 3
    assert len(original) == len(standin) == len(actual) == 24 * frame_bytes
    for frame in range(24):
        for row in range(576):
            start = frame * frame_bytes + row * row_bytes
            inside_end = start + (128 * 3 if row < 128 else 0)
            end = start + row_bytes
            assert actual[inside_end:end] == original[inside_end:end]
            if row < 128:
                assert actual[start:inside_end] == standin[start:inside_end]


def test_audio_mask_fixed_pcm_wins_over_fractional_generated_overlap(tmp_path):
    from astrid.packs.h3_av.shared.compile import _audio_time_mask
    path, requested, decoded = _audio_time_mask([(2001, 3999, 0.5), (4000, 6000, 1.0)],
                                                 [(3000, 3500)], frames=5, destination=tmp_path)
    assert path.is_file()
    assert requested == [0, pytest.approx(1498 * 0.5 / 2000), 1, 0, 0]
    assert decoded[1] == pytest.approx(requested[1], abs=0.5 / 65535)


@pytest.mark.ffmpeg
def test_mono_source_and_fixed_pcm_with_stereo_generated_audio(tmp_path):
    import struct
    import subprocess
    from astrid.packs.h3_av.shared.compose import compose_candidate, _decode_exact_pcm
    from astrid.packs.h3_av.shared.prepare import prepare_request
    from tests.packs.h3_av.test_moving_masks import _fixtures

    source, original_generated = _fixtures(tmp_path)
    generated = tmp_path / "stereo-generated.mkv"
    voice = tmp_path / "fixed.wav"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(original_generated), "-f", "lavfi", "-i",
                    "aevalsrc=0.125|0.375:s=48000:d=1", "-map", "0:v:0", "-map", "1:a:0",
                    "-c:v", "copy", "-c:a", "pcm_s16le", str(generated)], check=True)
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                    "sine=frequency=660:sample_rate=48000:duration=1", "-c:a", "pcm_s16le", str(voice)], check=True)
    raw = {"version": 2, "duration": 1, "prompt": "Edit the mouth", "media": [
        {"asset": "scene", "role": "timeline", "modality": "video", "at": {"frame": 0}, "range": [0, 1],
         "edit": [
             {"stream": "video", "during": [0, 1], "mask": {"rectangle": [0, 0, 128, 128]}, "guides": []},
             {"stream": "audio", "during": ["5000/48000", "15001/48000"], "guides": ["fixed"]},
             {"stream": "audio", "during": ["25001/48000", "35003/48000"]},
         ]},
        {"id": "fixed", "asset": "voice", "role": "reference", "modality": "audio", "range": ["1/48000", "10002/48000"]},
    ]}
    preparation = prepare_request(normalize_request(raw), asset_map={"scene": str(source), "voice": str(voice)})
    result = compose_candidate(preparation=preparation, generated=generated, source=source, out_dir=tmp_path / "composed")
    source_pcm, channels = _decode_exact_pcm(source)
    fixed_pcm, fixed_channels = _decode_exact_pcm(voice)
    stereo_pcm, generated_channels = _decode_exact_pcm(generated)
    delivered, delivered_channels = _decode_exact_pcm(Path(result["candidate"]["path"]))
    assert (channels, fixed_channels, generated_channels, delivered_channels) == (1, 1, 2, 1)
    assert stereo_pcm[25001 * 4:25002 * 4] == struct.pack("<hh", 4096, 12288)
    expected = (source_pcm[:5000 * 2] + fixed_pcm[1 * 2:10002 * 2] +
                source_pcm[15001 * 2:25001 * 2] + struct.pack("<h", 8192) * (35003 - 25001) +
                source_pcm[35003 * 2:48000 * 2])
    assert delivered == expected
    assert [row["source"] for row in result["composition"]["exact_audio"]["delivered_spans"]] == [
        "source", "fixed", "source", "generated", "source"]


def test_generated_audio_rejects_truncation_beyond_40hz_rounding():
    from astrid.packs.h3_av.shared.compose import CompositionError, _splice_exact_pcm
    source = b"\x01\x00" * 10000
    generated = b"\x02\x00" * 9600
    result = _splice_exact_pcm(source, channels=1, total_samples=10000, generated=generated,
                               generated_spans=[(0, 10000)])
    assert result == generated + b"\x00\x00" * 400
    with pytest.raises(CompositionError, match="does not cover"):
        _splice_exact_pcm(source, channels=1, total_samples=10000, generated=generated[:5000 * 2],
                          generated_spans=[(0, 10000)])
    result = _splice_exact_pcm(source, channels=1, total_samples=10000, generated=generated[:5000 * 2],
                               generated_spans=[(0, 5000)])
    assert result[:5000 * 2] == generated[:5000 * 2]
    assert result[5000 * 2:] == source[5000 * 2:]


@pytest.mark.ffmpeg
@pytest.mark.parametrize("explicit_fixed", [False, True])
def test_silent_character_swap_source_delivers_implicit_and_explicit_audio(tmp_path, explicit_fixed):
    import subprocess
    from PIL import Image
    from astrid.core.execution.build_commitment import retain_context
    from astrid.packs.h3_av.shared.compose import compose_candidate, _decode_exact_pcm
    from astrid.packs.h3_av.shared.prepare import prepare_request
    from tests.packs.h3_av.test_moving_masks import _fixtures

    source_with_audio, generated = _fixtures(tmp_path)
    source, reference, voice, image = (tmp_path / name for name in ("silent.mkv", "reference.mp4", "voice.wav", "face.png"))
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(source_with_audio), "-map", "0:v:0", "-c:v", "copy", str(source)], check=True)
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "color=size=32x32:rate=24:duration=2",
                    "-c:v", "libx264", "-pix_fmt", "yuv420p", str(reference)], check=True)
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=frequency=660:sample_rate=48000:duration=1",
                    "-c:a", "pcm_s16le", str(voice)], check=True)
    Image.new("RGB", (32, 32), "white").save(image)
    edits = [{"stream": "video", "during": [0, 1], "mask": {"rectangle": [0, 0, 128, 128]}, "guides": ["performance", "face"]}]
    if explicit_fixed:
        edits.extend([{"stream": "audio", "during": ["10000/48000", "20000/48000"]},
                      {"stream": "audio", "during": ["24000/48000", "34000/48000"], "guides": ["fixed"]}])
    media = [
        {"asset": "scene", "role": "timeline", "modality": "video", "at": {"frame": 0}, "range": [0, 1], "edit": edits},
        {"id": "performance", "asset": "performance", "role": "reference", "modality": "video", "audio": False},
        {"id": "face", "asset": "face", "role": "reference", "modality": "image"},
    ]
    if explicit_fixed:
        media.append({"id": "fixed", "asset": "voice", "role": "reference", "modality": "audio"})
    raw = {"version": 2, "duration": 1, "prompt": "Edit", "settings": {"adapter": {"id": "character_swap_v1"}}, "media": media}
    prep = prepare_request(normalize_request(raw), asset_map={"scene": str(source), "performance": str(reference), "face": str(image), "voice": str(voice)})
    assert prep["mask_schedule"]["audio"]["baseline_intervals"] == []
    assert prep["mask_schedule"]["audio"]["generated_intervals"] == [[0.0, 1.0]]
    # Exercise the real public build hook and its managed graph bindings.
    import importlib.util
    from astrid.core.generation.engine_facts import comfyui_facts
    hook_path = Path(__file__).parents[3] / "astrid/packs/h3_av/extensions/vibecomfy.workflows/hooks.py"
    hook_spec = importlib.util.spec_from_file_location("h3_silent_source_hooks", hook_path)
    hooks = importlib.util.module_from_spec(hook_spec)
    hook_spec.loader.exec_module(hooks)
    request_file = tmp_path / "request.json"
    request_file.write_text(json.dumps(raw))
    built = hooks.build({"request": str(request_file), "asset_map": {"scene": str(source), "performance": str(reference), "face": str(image), "voice": str(voice)}}, {}, tmp_path / "hook", engine=comfyui_facts())
    graph = built["workflow"].compile("api", run_inputs=built["bindings"])
    v2v = next(row for row in graph.values() if row["class_type"] == "H3V2VGranularFractionalDenoise")
    assert v2v["inputs"]["audio_strength"] == 0
    assert any(row["class_type"] == "MiniMaxH3SetAVNoiseMask" for row in graph.values())
    assert "audio_time_mask" in built["assets"]
    from astrid.packs.h3_av.shared.compose import _probe, _streams
    assert len(_streams(_probe(built["assets"]["source_video"]), "audio")) == 1
    compilation = json.loads((tmp_path / "hook/h3/plan/compile/compilation.json").read_text())
    second = hooks.build({"request": str(request_file), "asset_map": {"scene": str(source), "performance": str(reference), "face": str(image), "voice": str(voice)}}, {}, tmp_path / "hook-again", engine=comfyui_facts())
    compilation_again = json.loads((tmp_path / "hook-again/h3/plan/compile/compilation.json").read_text())
    assert hashlib.sha256(built["assets"]["source_video"].read_bytes()).digest() == hashlib.sha256(second["assets"]["source_video"].read_bytes()).digest()
    assert compilation["compilation_digest"] == compilation_again["compilation_digest"]
    spans = compilation["capabilities"]["expected_delivered_audio_spans"]
    assert {span["source"] for span in spans} == ({"generated", "fixed"} if explicit_fixed else {"generated"})
    mask_values = compilation["capabilities"]["audio_time_mask"]["decoded_frame_values"]
    expected_mask = [1.0] * 24 + [0.0] * (len(mask_values) - 24)
    if explicit_fixed:
        expected_mask[12:17] = [0.0] * 5
        model_pcm, model_channels = _decode_exact_pcm(built["assets"]["source_audio_prepared"])
        voice_pcm, _ = _decode_exact_pcm(voice, expected_channels=model_channels)
        stride = model_channels * 2
        assert model_pcm == bytes(24000 * stride) + voice_pcm[:10000 * stride] + bytes(14000 * stride)
    assert mask_values == expected_mask
    mask_node = next(row for row in graph.values() if row["class_type"] == "MiniMaxH3SetAVNoiseMask")
    assert graph[mask_node["inputs"]["latent"][0]]["class_type"] == "H3V2VGranularFractionalDenoise"
    result = compose_candidate(preparation=prep, generated=generated, source=source, out_dir=tmp_path / "composed")
    delivered, channels = _decode_exact_pcm(Path(result["candidate"]["path"]))
    generated_pcm, _ = _decode_exact_pcm(generated, expected_channels=channels, generated=True)
    expected = generated_pcm[:48000 * channels * 2]
    if explicit_fixed:
        fixed_pcm, _ = _decode_exact_pcm(voice, expected_channels=channels)
        stride = channels * 2
        expected = expected[:24000 * stride] + fixed_pcm[:10000 * stride] + expected[34000 * stride:]
    assert delivered == expected
    admitted = retain_context({"build_commitment": built["transport"].build_commitment},
                              task_id="task", attempt_id="attempt")
    settled = hooks.after_outputs(tmp_path / "hook", {}, {}, [str(generated)], engine=comfyui_facts(),
                                  execution_context=admitted.for_role("vibecomfy_run:0"))
    settled_pcm, settled_channels = _decode_exact_pcm(Path(settled[0]))
    assert settled_channels == channels
    assert settled_pcm == expected
    assert (tmp_path / "hook/h3/verify.json").is_file()


@pytest.mark.ffmpeg
def test_v2_continuation_composes_shorter_source_and_generated_suffix(tmp_path):
    from astrid.packs.h3_av.shared.compose import compose_candidate
    from astrid.packs.h3_av.shared.prepare import prepare_request
    from astrid.packs.h3_av.shared.take import is_continuation
    from tests.packs.h3_av.test_native_v2_contract import _av

    source, generated = tmp_path / "source.mkv", tmp_path / "generated.mkv"
    # Plan 59 c518417a10 requires at least 39 continuation source frames.
    _av(source, frames=42, color="blue", frequency=440)
    request = normalize_request({"version": 2, "prompt": "Continue", "duration": 2,
        "media": [{"asset": "source", "role": "timeline", "modality": "video", "at": {"frame": 0}, "range": [0, 1.75]}]})
    preparation = prepare_request(request, asset_map={"source": str(source)})
    assert "continuation" not in preparation["request"]
    assert is_continuation(preparation["request"])
    assert preparation["mask_schedule"]["audio"]["protected_intervals"] == [[0.0, 1.75]]
    assert preparation["mask_schedule"]["audio"]["generated_intervals"] == [[1.75, 2.0]]
    manifest = compile_preparation(preparation, out_dir=tmp_path / "compiled")
    timing = manifest["continuation_timing"]
    assert (timing["source_frames"], timing["requested_new_frames"]) == (42, 6)
    _av(generated, frames=timing["expected_graph_output_frames"], color="red", frequency=880)
    result = compose_candidate(preparation=preparation, generated=generated, source=source, out_dir=tmp_path / "composed")
    assert result["coverage"]["candidate"]["video"]["frames"] == 48
    assert [segment["source"] for segment in result["composition"]["audio_segments"]] == ["source", "generated"]


@pytest.mark.ffmpeg
def test_full_generated_audio_does_not_require_44100hz_source_pcm(tmp_path):
    import subprocess
    from astrid.packs.h3_av.shared.compose import CompositionError, compose_candidate, _decode_exact_pcm
    from astrid.packs.h3_av.shared.prepare import prepare_request
    from tests.packs.h3_av.test_moving_masks import _fixtures

    original, generated = _fixtures(tmp_path)
    source = tmp_path / "source-44100.mkv"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(original), "-map", "0:v:0", "-map", "0:a:0",
                    "-c:v", "copy", "-c:a", "pcm_s16le", "-ar", "44100", str(source)], check=True)
    with pytest.raises(CompositionError, match="48000 Hz"):
        _decode_exact_pcm(source)
    request = normalize_request({"version": 2, "prompt": "Edit", "duration": 1, "media": [
        {"asset": "scene", "role": "timeline", "modality": "video", "at": {"frame": 0}, "range": [0, 1],
         "edit": [{"stream": "video", "during": [0, 1], "mask": {"rectangle": [0, 0, 128, 128]}},
                  {"stream": "audio", "during": [0, 1]}]}]})
    preparation = prepare_request(request, asset_map={"scene": str(source)})
    assert preparation["mask_schedule"]["audio"]["protected_intervals"] == []
    result = compose_candidate(preparation=preparation, generated=generated, source=source, out_dir=tmp_path / "composed")
    delivered, channels = _decode_exact_pcm(Path(result["candidate"]["path"]))
    candidate, _ = _decode_exact_pcm(generated, expected_channels=channels, generated=True)
    assert delivered == candidate[:48000 * channels * 2]
    assert result["composition"]["exact_audio"]["delivered_spans"] == [{"samples": [0, 48000], "source": "generated"}]


def test_pcm_source_coverage_only_requires_kept_spans_and_fixed_wins_overlap():
    import struct
    from astrid.packs.h3_av.shared.compose import CompositionError, _splice_exact_pcm

    def pcm(values):
        return b"".join(struct.pack("<h", value) for value in values)
    source = pcm(range(600))
    generated = pcm([1000] * 1000)
    fixed = pcm([2000] * 100)
    # The source starts 100 samples into its file and is retained only for
    # destination samples 0..500. Its missing tail is wholly generated.
    result = _splice_exact_pcm(source, channels=1, total_samples=1000, source_start=100,
                               generated=generated, generated_spans=[(500, 1000)],
                               fixed_spans=[(700, 800, fixed, 0)])
    assert result == pcm(list(range(100, 600)) + [1000] * 200 + [2000] * 100 + [1000] * 200)
    with pytest.raises(CompositionError, match="source audio does not cover"):
        _splice_exact_pcm(source[:-2], channels=1, total_samples=1000, source_start=100,
                          generated=generated, generated_spans=[(500, 1000)], fixed_spans=[(700, 800, fixed, 0)])


@pytest.mark.ffmpeg
@pytest.mark.parametrize("source_audio", ["silent", "44100"])
def test_pre_splice_reserves_generated_audio_without_requiring_source_pcm(tmp_path, source_audio):
    import subprocess
    from astrid.packs.h3_av.shared.compose import _decode_exact_pcm
    from astrid.packs.h3_av.shared.prepare import prepare_request
    from tests.packs.h3_av.test_moving_masks import _fixtures

    original, _ = _fixtures(tmp_path)
    source, voice = tmp_path / "prepared-source.mkv", tmp_path / "fixed.wav"
    if source_audio == "silent":
        command = ["ffmpeg", "-v", "error", "-y", "-i", str(original), "-map", "0:v:0", "-c:v", "copy", str(source)]
    else:
        command = ["ffmpeg", "-v", "error", "-y", "-i", str(original), "-map", "0:v:0", "-map", "0:a:0",
                   "-c:v", "copy", "-c:a", "pcm_s16le", "-ar", "44100", str(source)]
    subprocess.run(command, check=True)
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                    "sine=frequency=660:sample_rate=48000:duration=1", "-c:a", "pcm_s16le", str(voice)], check=True)
    raw = {"version": 2, "duration": 1, "prompt": "Edit", "media": [
        {"asset": "scene", "role": "timeline", "modality": "video", "at": {"frame": 0}, "range": [0, 1],
         "edit": [{"stream": "video", "during": [0, 1], "mask": {"rectangle": [0, 0, 128, 128]}, "guides": []},
                  {"stream": "audio", "during": [0, "1/2"], "guides": ["fixed"]},
                  {"stream": "audio", "during": ["1/2", 1]}]},
        {"id": "fixed", "asset": "voice", "role": "reference", "modality": "audio"},
    ]}
    preparation = prepare_request(normalize_request(raw), asset_map={"scene": str(source), "voice": str(voice)})
    manifest = compile_preparation(preparation, out_dir=tmp_path / "compiled")
    assert "source_audio_prepared" in manifest["workflow_inputs"]
    prepared, channels = _decode_exact_pcm(tmp_path / "compiled" / "source-with-fixed-audio.wav")
    fixed, _ = _decode_exact_pcm(voice, expected_channels=channels)
    stride = channels * 2
    assert prepared == fixed[:24000 * stride] + bytes(24000 * stride)
    mask = manifest["capabilities"]["audio_time_mask"]["requested_frame_values"]
    assert mask[:12] == [0] * 12
    assert mask[12:24] == [1] * 12


@pytest.mark.ffmpeg
def test_pre_splice_preserves_available_source_for_fractional_generation(tmp_path):
    import subprocess
    from astrid.packs.h3_av.shared.compose import _decode_exact_pcm
    from astrid.packs.h3_av.shared.prepare import prepare_request
    from tests.packs.h3_av.test_moving_masks import _fixtures

    source, _ = _fixtures(tmp_path)
    voice = tmp_path / "fixed.wav"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                    "sine=frequency=660:sample_rate=48000:duration=1", "-c:a", "pcm_s16le", str(voice)], check=True)
    raw = {"version": 2, "duration": 1, "prompt": "Edit", "media": [
        {"asset": "scene", "role": "timeline", "modality": "video", "at": {"frame": 0}, "range": [0, 1],
         "edit": [{"stream": "video", "during": [0, 1], "mask": {"rectangle": [0, 0, 128, 128]}, "guides": []},
                  {"stream": "audio", "during": [0, "1/2"], "guides": ["fixed"]},
                  {"stream": "audio", "during": ["1/2", 1], "strength": 0.5}]},
        {"id": "fixed", "asset": "voice", "role": "reference", "modality": "audio"},
    ]}
    preparation = prepare_request(normalize_request(raw), asset_map={"scene": str(source), "voice": str(voice)})
    manifest = compile_preparation(preparation, out_dir=tmp_path / "compiled")
    assert "source_audio_prepared" in manifest["workflow_inputs"]
    prepared, channels = _decode_exact_pcm(tmp_path / "compiled" / "source-with-fixed-audio.wav")
    source_pcm, _ = _decode_exact_pcm(source, expected_channels=channels)
    fixed, _ = _decode_exact_pcm(voice, expected_channels=channels)
    stride = channels * 2
    assert prepared == fixed[:24000 * stride] + source_pcm[24000 * stride:48000 * stride]
    mask = manifest["capabilities"]["audio_time_mask"]["requested_frame_values"]
    assert mask[:12] == [0] * 12
    assert mask[12:24] == [0.5] * 12


@pytest.mark.ffmpeg
def test_fractional_pre_splice_conforms_unowned_44100_source_context(tmp_path):
    import subprocess
    from astrid.packs.h3_av.shared.compose import _decode_exact_pcm
    from astrid.packs.h3_av.shared.prepare import prepare_request
    from tests.packs.h3_av.test_moving_masks import _fixtures

    original, _ = _fixtures(tmp_path)
    source, voice = tmp_path / "source-44100.mkv", tmp_path / "fixed.wav"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(original), "-map", "0:v:0", "-map", "0:a:0",
                    "-c:v", "copy", "-c:a", "pcm_s16le", "-ar", "44100", str(source)], check=True)
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                    "sine=frequency=660:sample_rate=48000:duration=1", "-c:a", "pcm_s16le", str(voice)], check=True)
    raw = {"version": 2, "duration": 1, "prompt": "Edit", "media": [
        {"asset": "scene", "role": "timeline", "modality": "video", "at": {"frame": 0}, "range": [0, 1],
         "edit": [{"stream": "video", "during": [0, 1], "mask": {"rectangle": [0, 0, 128, 128]}, "guides": []},
                  {"stream": "audio", "during": [0, "1/2"], "guides": ["fixed"]},
                  {"stream": "audio", "during": ["1/2", 1], "strength": 0.5}]},
        {"id": "fixed", "asset": "voice", "role": "reference", "modality": "audio"},
    ]}
    preparation = prepare_request(normalize_request(raw), asset_map={"scene": str(source), "voice": str(voice)})
    manifest = compile_preparation(preparation, out_dir=tmp_path / "compiled")
    assert "source_audio_prepared" in manifest["workflow_inputs"]
    prepared, channels = _decode_exact_pcm(tmp_path / "compiled" / "source-with-fixed-audio.wav")
    assert channels == 1
    fixed, _ = _decode_exact_pcm(voice, expected_channels=channels)
    conformed = subprocess.run(["ffmpeg", "-v", "error", "-i", str(source), "-map", "0:a:0", "-ar", "48000",
                                "-c:a", "pcm_s16le", "-f", "s16le", "-"], check=True, capture_output=True).stdout
    assert any(conformed[24000 * 2:48000 * 2])
    assert prepared == fixed[:24000 * 2] + conformed[24000 * 2:48000 * 2]
    mask = manifest["capabilities"]["audio_time_mask"]["requested_frame_values"]
    assert mask[:12] == [0] * 12
    assert mask[12:24] == [0.5] * 12


@pytest.mark.ffmpeg
def test_fractional_pre_splice_duplicates_mono_context_for_stereo_fixed_pcm(tmp_path):
    import struct
    import subprocess
    from astrid.packs.h3_av.shared.compose import _decode_exact_pcm
    from astrid.packs.h3_av.shared.prepare import prepare_request
    from tests.packs.h3_av.test_moving_masks import _fixtures

    source, _ = _fixtures(tmp_path)
    voice = tmp_path / "stereo-fixed.wav"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                    "aevalsrc=0.125|0.375:s=48000:d=1", "-c:a", "pcm_s16le", str(voice)], check=True)
    raw = {"version": 2, "duration": 1, "prompt": "Edit", "media": [
        {"asset": "scene", "role": "timeline", "modality": "video", "at": {"frame": 0}, "range": [0, 1],
         "edit": [{"stream": "video", "during": [0, 1], "mask": {"rectangle": [0, 0, 128, 128]}, "guides": []},
                  {"stream": "audio", "during": [0, "1/2"], "guides": ["fixed"]},
                  {"stream": "audio", "during": ["1/2", 1], "strength": 0.5}]},
        {"id": "fixed", "asset": "voice", "role": "reference", "modality": "audio"},
    ]}
    preparation = prepare_request(normalize_request(raw), asset_map={"scene": str(source), "voice": str(voice)})
    manifest = compile_preparation(preparation, out_dir=tmp_path / "compiled")
    assert "source_audio_prepared" in manifest["workflow_inputs"]
    prepared, channels = _decode_exact_pcm(tmp_path / "compiled" / "source-with-fixed-audio.wav")
    assert channels == 2
    fixed, _ = _decode_exact_pcm(voice, expected_channels=2)
    mono, _ = _decode_exact_pcm(source, expected_channels=1)
    samples = struct.unpack("<48000h", mono[:48000 * 2])
    duplicated = b"".join(struct.pack("<hh", sample, sample) for sample in samples[24000:48000])
    assert any(duplicated)
    assert prepared == fixed[:24000 * 4] + duplicated
    mask = manifest["capabilities"]["audio_time_mask"]["requested_frame_values"]
    assert mask[:12] == [0] * 12
    assert mask[12:24] == [0.5] * 12

@pytest.mark.ffmpeg
def test_timeline_still_uses_source_backed_generation_and_exact_first_frame(tmp_path):
    import subprocess
    from PIL import Image
    from astrid.packs.h3_av.shared.compose import compose_candidate, _decode_exact_pcm
    from astrid.packs.h3_av.shared.prepare import prepare_request, PreparationError
    from vibecomfy.cli_loader import load_workflow_any

    still = tmp_path / "still.png"
    pixels = bytes((x * 7 + y * 13 + channel * 71) % 256 for y in range(576) for x in range(1024) for channel in range(3))
    Image.frombytes("RGB", (1024, 576), pixels).save(still)
    generated = tmp_path / "standin.mkv"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=size=1024x576:rate=24",
                    "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000", "-frames:v", "24",
                    "-t", "1", "-c:v", "ffv1", "-pix_fmt", "gbrp", "-c:a", "pcm_s16le", str(generated)], check=True)
    raw = {"version": 2, "duration": 1, "prompt": "Animate", "media": [
        {"asset": "still", "role": "timeline", "modality": "image", "at": {"frame": 0}}]}
    preparation = prepare_request(normalize_request(raw), asset_map={"still": str(still)})
    manifest = compile_preparation(preparation, out_dir=tmp_path / "compiled")
    source = tmp_path / "compiled" / "prepared-still-source.mkv"
    assert source.is_file()
    mask = manifest["capabilities"]["audio_time_mask"]
    assert len(mask["decoded_frame_values"]) == manifest["capabilities"]["generation_timing"]["raw_frames"]
    assert all(value == 1 for value in mask["decoded_frame_values"])
    assert len(mask["resampled_40hz"]) == round(len(mask["decoded_frame_values"]) * 40 / 24)
    assert all(value == 1 for value in mask["resampled_40hz"])
    assert mask["padding"] == "generated"
    api = load_workflow_any(manifest["workflow"]["workflow.py"]["path"]).compile(
        "api", run_inputs=manifest["workflow_inputs"])
    v2v = next(row for row in api.values() if row["class_type"] == "H3V2VGranularFractionalDenoise")
    assert v2v["inputs"]["audio_strength"] == 0
    source_batch = api[v2v["inputs"]["source_frames"][0]]
    assert source_batch["class_type"] == "ImageBatch"
    source_loader = api[source_batch["inputs"]["image1"][0]]
    source_row = next(row for row in manifest["managed_assets"]["manifest"]["assets"] if row["binding"] == "source_video")
    assert source_loader["inputs"]["video"] == manifest["workflow_inputs"]["source_video"] == Path(source_row["member"]).name
    mask_node = api[v2v["inputs"]["source_mask"][0]]
    mask_batch = api[mask_node["inputs"]["image"][0]]
    mask_loader = api[mask_batch["inputs"]["image1"][0]]
    mask_row = next(row for row in manifest["managed_assets"]["manifest"]["assets"] if row["binding"] == "video_mask_0")
    assert mask_loader["inputs"]["video"] == manifest["workflow_inputs"]["video_mask_0"] == Path(mask_row["member"]).name
    import zipfile
    with zipfile.ZipFile(manifest["managed_assets"]["path"]) as archive:
        assert archive.read(source_row["member"]) == source.read_bytes()
        managed_mask = tmp_path / "managed-mask.mkv"
        managed_mask.write_bytes(archive.read(mask_row["member"]))
    decoded_mask = subprocess.run(["ffmpeg", "-v", "error", "-i", str(managed_mask), "-frames:v", "2", "-pix_fmt", "gray", "-f", "rawvideo", "-"], check=True, capture_output=True).stdout
    mask_size = 1024 * 576
    assert decoded_mask[:mask_size] == bytes(mask_size)
    assert decoded_mask[mask_size:] == bytes([255]) * mask_size
    assert any(row["class_type"] == "MiniMaxH3SetAVNoiseMask" for row in api.values())

    result = compose_candidate(preparation=preparation, generated=generated, source=source, out_dir=tmp_path / "composed")
    def frames(path):
        return subprocess.run(["ffmpeg", "-v", "error", "-i", str(path), "-vf", "scale=1024:576:flags=lanczos,format=gbrp,format=rgb24", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"], check=True, capture_output=True).stdout
    original, standin, actual = map(frames, (source, generated, result["candidate"]["path"]))
    size = 1024 * 576 * 3
    assert len(original) == 24 * size
    assert original[:size] == pixels
    assert standin[:size] != standin[size:2 * size]
    assert original[:size] != standin[:size]
    assert actual[:size] == pixels
    assert actual[size:2 * size] == standin[size:2 * size]
    delivered, channels = _decode_exact_pcm(Path(result["candidate"]["path"]))
    soundtrack, _ = _decode_exact_pcm(generated, expected_channels=channels, generated=True)
    silence, source_channels = _decode_exact_pcm(source)
    assert len(silence) == 48000 * source_channels * 2 and not any(silence)
    assert len(delivered) == 48000 * channels * 2
    assert delivered == soundtrack[:len(delivered)]
    for frame, held in ((1, [1, 5]), (23, [22, 24])):
        raw["media"][0]["at"] = {"frame": frame}
        placed = prepare_request(normalize_request(raw), asset_map={"still": str(still)})
        assert placed["job"]["placed"][0]["interval"] == held
        assert placed["job"]["placed"][0]["still"]["requested_frame"] == frame
    raw["media"][0]["at"] = {"frame": 24}
    with pytest.raises(PreparationError, match="past the measured end|delivered canvas"):
        prepare_request(normalize_request(raw), asset_map={"still": str(still)})


@pytest.mark.ffmpeg
def test_timeline_still_preparation_uses_requested_canvas_dimensions(tmp_path):
    import json
    import subprocess
    from PIL import Image
    from astrid.packs.h3_av.shared.prepare import prepare_request

    still = tmp_path / "still-small.png"
    Image.new("RGB", (320, 180), (38, 126, 211)).save(still)
    raw = {"version": 2, "duration": 1, "prompt": "Animate", "output": {"size": [512, 288]},
           "media": [{"asset": "still", "role": "timeline", "modality": "image", "at": {"frame": 0}}]}
    preparation = prepare_request(normalize_request(raw), asset_map={"still": str(still)})
    out_dir = tmp_path / "compiled-nondefault-canvas"
    manifest = compile_preparation(preparation, out_dir=out_dir)
    assert manifest["size"] == {"width": 512, "height": 288}
    prepared = out_dir / "prepared-still-source.mkv"
    probe = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                            "stream=width,height,codec_name,pix_fmt", "-of", "json", str(prepared)],
                           check=True, capture_output=True, text=True)
    stream = json.loads(probe.stdout)["streams"][0]
    assert (stream["width"], stream["height"]) == (512, 288)
    assert stream["codec_name"] == "ffv1"
    frame = subprocess.run(["ffmpeg", "-v", "error", "-i", str(prepared), "-frames:v", "1",
                            "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
                           check=True, capture_output=True).stdout
    assert len(frame) == 512 * 288 * 3
    center = (144 * 512 + 256) * 3
    assert tuple(frame[center:center + 3]) == (38, 126, 211)


def test_timeline_still_rejects_latent_pin():
    from astrid.packs.h3_av.shared.request import H3RequestError
    raw = {"version": 2, "duration": 1, "prompt": "Animate", "media": [
        {"asset": "still", "role": "timeline", "modality": "image", "at": {"frame": 0}, "latent_pin": True}]}
    with pytest.raises(H3RequestError, match="latent_pin"):
        normalize_request(raw)


@pytest.mark.ffmpeg
def test_fixed_only_audio_does_not_create_generation_mask(tmp_path):
    import subprocess
    from astrid.packs.h3_av.shared.prepare import prepare_request
    from tests.packs.h3_av.test_moving_masks import _fixtures
    from vibecomfy.cli_loader import load_workflow_any

    source, _ = _fixtures(tmp_path)
    voice = tmp_path / "voice.wav"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                    "sine=frequency=660:sample_rate=48000:duration=1", "-c:a", "pcm_s16le", str(voice)], check=True)
    raw = {"version": 2, "duration": 1, "prompt": "Edit", "media": [
        {"asset": "scene", "role": "timeline", "modality": "video", "at": {"frame": 0}, "range": [0, 1],
         "edit": [{"stream": "video", "during": [0, 1], "mask": {"rectangle": [0, 0, 128, 128]}},
                  {"stream": "audio", "during": [0.5, 0.75], "guides": ["fixed"]}]},
        {"id": "fixed", "asset": "voice", "role": "reference", "modality": "audio"}]}
    prep = prepare_request(normalize_request(raw), asset_map={"scene": str(source), "voice": str(voice)})
    manifest = compile_preparation(prep, out_dir=tmp_path / "compiled")
    api = load_workflow_any(manifest["workflow"]["workflow.py"]["path"]).compile("api", run_inputs=manifest["workflow_inputs"])
    assert "audio_time_mask" not in manifest["workflow_inputs"]
    assert not any(row["class_type"] == "MiniMaxH3SetAVNoiseMask" for row in api.values())


@pytest.mark.ffmpeg
def test_silent_b_frame_subrange_passes_hook_preflight_with_exact_frames(tmp_path):
    import importlib.util
    import subprocess
    from PIL import Image
    from astrid.core.generation.engine_facts import comfyui_facts

    source, reference, face = (tmp_path / name for name in ("source.mp4", "reference.mp4", "face.png"))
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                    "testsrc2=size=1024x576:rate=24:duration=2", "-c:v", "libx264", "-bf", "3",
                    "-pix_fmt", "yuv420p", str(source)], check=True)
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                    "color=size=32x32:rate=24:duration=2", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(reference)], check=True)
    Image.new("RGB", (32, 32), "white").save(face)
    raw = {"version": 2, "duration": 1, "prompt": "Edit", "settings": {"adapter": {"id": "character_swap_v1"}}, "media": [
        {"asset": "scene", "role": "timeline", "modality": "video", "at": {"frame": 0}, "range": [0, 1],
         "edit": [{"stream": "video", "during": [0, 1], "mask": {"rectangle": [0, 0, 128, 128]}, "guides": ["performance", "face"]}]},
        {"id": "performance", "asset": "performance", "role": "reference", "modality": "video", "audio": False},
        {"id": "face", "asset": "face", "role": "reference", "modality": "image"}]}
    hook_path = Path(__file__).parents[3] / "astrid/packs/h3_av/extensions/vibecomfy.workflows/hooks.py"
    spec = importlib.util.spec_from_file_location("h3_b_frame_hooks", hook_path)
    hooks = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(hooks)
    request_file = tmp_path / "request.json"
    request_file.write_text(json.dumps(raw))
    result = hooks.build({"request": str(request_file), "asset_map": {"scene": str(source), "performance": str(reference), "face": str(face)}}, {}, tmp_path / "hook", engine=comfyui_facts())
    assert result["plan"]["source_av"]["video_frames"] == 24
    assert result["plan"]["source_av"]["audio_samples"] == 32000
    def frames(path):
        return subprocess.run(["ffmpeg", "-v", "error", "-i", str(path), "-frames:v", "24", "-pix_fmt", "yuv420p", "-f", "rawvideo", "-"], check=True, capture_output=True).stdout
    assert frames(result["assets"]["source_video"]) == frames(source)
def _cc8_still_canvas_inputs(tmp_path, frames, positions, *, hold="chunk"):
    """Independent preparation inputs; public off-zero admission is tested separately."""
    import hashlib

    from PIL import Image

    from astrid.packs.h3_av.shared.prepare import _still_holds

    value = {"duration": Fraction(frames, 24), "media": [
        {"occurrence_id": f"occurrence-{index}", "id": f"still-{index}", "asset": f"image-{index}",
         "role": "timeline", "modality": "image", "at": {"frame": frame},
         "resolved_at": {"value": frame}, "hold": hold}
        for index, frame in enumerate(positions)]}
    stills = _still_holds(value)
    assets, bindings, placed, pixels = [], [], [], []
    for index, row in enumerate(stills):
        pixel = ((211, 37, 93), (43, 107, 223))[index % 2]
        path = tmp_path / f"still-{index}.png"
        Image.new("RGB", (64, 64), pixel).save(path)
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        asset = f"image-{index}"
        assets.append({"asset": asset, "path": str(path), "sha256": digest, "status": "resolved"})
        bindings.append({"occurrence": row["occurrence"], "asset": asset, "prepared_asset": asset,
                         "prepared_sha256": digest, "prepared_local_offset": 0})
        placed.append({"occurrence": row["occurrence"], "id": row["id"], "modality": "image",
                       "stream": "video", "hard": False, "interval": row["delivered_hold"],
                       "source_offset": 0, "clock": 24, "still": row})
        pixels.append(bytes(pixel) * (64 * 64))
    return ({"canvas": {"width": 64, "height": 64, "frames": frames}, "placed": placed,
             "grants": [], "conditioning": [], "prompt": "Animate the gaps", "model": {}, "sampling": {}},
            {"assets": assets, "occurrence_bindings": bindings}, pixels)


@pytest.mark.parametrize("frames,positions,held", [
    (124, [0], [[0, 1]]),
    (124, [51], [[51, 52]]),
    (124, [61], [[60, 64]]),
    (63, [62], [[60, 63]]),
    (63, [0, 62], [[0, 1], [60, 63]]),
], ids=["frame-0", "singleton-51", "chunk-61", "clipped-last", "both-ends"])
def test_cc8_full_canvas_has_each_still_and_only_standins_in_gaps(tmp_path, frames, positions, held):
    from astrid.packs.h3_av.shared.compose import _decode_exact_pcm, _decoded_rgb
    from astrid.packs.h3_av.shared.generation import still_frame_mask
    from astrid.packs.h3_av.shared.prepare import _prepare_still_canvas

    job, bindings, pixels = _cc8_still_canvas_inputs(tmp_path, frames, positions)
    result = _prepare_still_canvas(job, bindings, tmp_path / "canvas")
    rows = result["stills"]
    assert [row["requested_frame"] for row in rows] == positions
    assert [row["delivered_hold"] for row in rows] == held
    assert all(row["source_offset"] == 0 for row in rows)
    assert result["requested_frame_count"] == result["delivered_frame_count"] == frames
    assert result["sampled_frame_count"] == (124 if frames == 124 else 73)
    actual = list(_decoded_rgb(Path(result["path"]), first=0, count=result["sampled_frame_count"], width=64, height=64))
    mask = still_frame_mask(rows, raw_frames=len(actual))
    for frame, picture in enumerate(actual):
        owner = next((index for index, row in enumerate(rows) if row["snapped_chunk"][0] <= frame < row["snapped_chunk"][1]), None)
        assert picture == (bytes(64 * 64 * 3) if owner is None else pixels[owner]), frame
        assert mask[frame] == (1.0 if owner is None else 0.0), frame
    if frames == 63:
        assert actual[63] == pixels[-1] and mask[63] == 0  # frozen, never delivered
        assert mask[64:] == [1.0] * 9
    pcm, channels = _decode_exact_pcm(Path(result["path"]))
    assert channels == 2
    assert pcm == bytes(len(actual) * 2000 * channels * 2)


def test_cc8_frame_hold_never_freezes_its_other_chunk_frames(tmp_path):
    from dataclasses import replace

    from astrid.packs.h3_av.shared.compose import _decoded_rgb
    from astrid.packs.h3_av.shared.generation import (
        REF2VA_MODEL,
        bind_still_guides,
        build_generation_workflow,
        generation_inputs_from_bindings,
        still_frame_mask,
    )
    from astrid.packs.h3_av.shared.prepare import _prepare_still_canvas

    job, bindings, pixels = _cc8_still_canvas_inputs(tmp_path, 63, [61], hold="frame")
    result = _prepare_still_canvas(job, bindings, tmp_path / "canvas")
    row, = result["stills"]
    assert row["snapped_chunk"] == [60, 64] and row["delivered_hold"] == [61, 62]
    assert row["frozen_chunk"] is None and "small jump" in row["warning"]
    assert still_frame_mask([row], raw_frames=73) == [1.0] * 73
    pictures = list(_decoded_rgb(Path(result["path"]), first=60, count=4, width=64, height=64))
    assert pictures == [bytes(64 * 64 * 3), pixels[0], bytes(64 * 64 * 3), bytes(64 * 64 * 3)]
    guides = bind_still_guides([row], {row["occurrence"]: "still_guide_0"})
    inputs = generation_inputs_from_bindings(references=[], prompt="Animate", frames=73,
        model=REF2VA_MODEL, steps=8, seed=7, canvas_size=(64, 64))
    graph = build_generation_workflow(replace(inputs, guides=guides))
    api = graph.compile("api")
    guide, = [node for node in api.values() if node["class_type"] == "MiniMaxH3AddGuide"]
    assert guide["inputs"]["frame_idx"] == 61
    assert api[guide["inputs"]["image"][0]]["class_type"] == "LoadImage"
    assert api[guide["inputs"]["latent"][0]]["class_type"] == "MiniMaxH3ReferenceToVideo"
    assert not any(node["class_type"] in {"H3V2VGranularFractionalDenoise", "MiniMaxH3SetAVNoiseMask"} for node in api.values())


def test_cc8_canvas_keeps_declared_clip_offsets_and_pcm(tmp_path):
    from astrid.packs.h3_av.shared.compose import _decode_exact_pcm, _decoded_rgb
    from astrid.packs.h3_av.shared.prepare import _prepare_still_canvas

    job, bindings, _ = _cc8_still_canvas_inputs(tmp_path, 63, [62])
    clip = tmp_path / "clip.mkv"
    pixels = [bytes((20 + 20 * index, 41, 97)) * (64 * 64) for index in range(8)]
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "rawvideo", "-pix_fmt", "rgb24",
                    "-s", "64x64", "-r", "24", "-i", "pipe:0", "-f", "lavfi", "-i",
                    "sine=frequency=440:sample_rate=48000", "-frames:v", "8", "-t", str(8 / 24),
                    "-c:v", "ffv1", "-pix_fmt", "gbrp", "-c:a", "pcm_s16le", str(clip)],
                   input=b"".join(pixels), check=True, capture_output=True)
    digest = hashlib.sha256(clip.read_bytes()).hexdigest()
    bindings["assets"].append({"asset": "clip", "path": str(clip), "sha256": digest, "status": "resolved"})
    bindings["occurrence_bindings"].append({"occurrence": "clip-occurrence", "asset": "clip",
        "prepared_sha256": digest, "prepared_offsets": {"video": 2, "audio": 4000}})
    job["placed"].extend([
        {"occurrence": "clip-occurrence", "id": "trimmed-clip", "modality": "video", "hard": False,
         "stream": "video", "interval": [10, 14], "source_offset": 2, "clock": 24},
        {"occurrence": "clip-occurrence", "id": "trimmed-clip", "modality": "video", "hard": False,
         "stream": "audio", "interval": [20000, 28000], "source_offset": 4000, "clock": 48000},
    ])
    result = _prepare_still_canvas(job, bindings, tmp_path / "canvas")
    actual = list(_decoded_rgb(Path(result["path"]), first=10, count=4, width=64, height=64))
    assert actual == pixels[2:6]
    source_pcm, source_channels = _decode_exact_pcm(clip)
    actual_pcm, channels = _decode_exact_pcm(Path(result["path"]))
    assert channels == source_channels == 1
    assert actual_pcm[:20000 * 2] == bytes(20000 * 2)
    assert actual_pcm[20000 * 2:28000 * 2] == source_pcm[4000 * 2:12000 * 2]
    assert any(actual_pcm[20000 * 2:28000 * 2])
    assert actual_pcm[28000 * 2:] == bytes((73 * 2000 - 28000) * 2)


@pytest.mark.parametrize("corruption", ["bytes", "hold", "overlap"])
def test_cc8_canvas_refuses_changed_binding_or_ownership_before_writes(tmp_path, corruption):
    import copy

    from astrid.packs.h3_av.shared.prepare import _prepare_still_canvas

    job, bindings, _ = _cc8_still_canvas_inputs(tmp_path, 63, [0])
    if corruption == "bytes":
        Path(bindings["assets"][0]["path"]).write_bytes(b"changed")
        reason = "prepared occurrence bytes changed"
    elif corruption == "hold":
        job["placed"][0]["still"]["frozen_chunk"] = [0, 5]
        reason = "metadata differs"
    else:
        owner = copy.deepcopy(job["placed"][0])
        owner.update(occurrence="same-asset-again", id="second-owner", modality="video")
        del owner["still"]
        job["placed"].append(owner)
        binding = dict(bindings["occurrence_bindings"][0], occurrence="same-asset-again")
        bindings["occurrence_bindings"].append(binding)
        reason = "still-0 and second-owner overlap"
    destination = tmp_path / "refused"
    with pytest.raises(PreparationError, match=reason):
        _prepare_still_canvas(job, bindings, destination)
    assert not destination.exists()


def _cc8_public_media(tmp_path, sampled):
    """Different endpoint pixels, independently marked generated RGB and stereo PCM."""
    import struct
    import wave

    from PIL import Image

    images, assets, pixels = [], {}, []
    for index, color in enumerate(((211, 37, 93), (43, 107, 223))):
        path = tmp_path / f"endpoint-{index}.png"
        image = Image.new("RGB", (64, 64), color)
        image.putpixel((index, index), (13 + index, 239 - index, 71))
        image.save(path)
        images.append(path)
        assets[f"image-{index}"] = str(path)
        pixels.append(image.tobytes())
    frames = [bytes((17 + index % 151, 181 - index % 97, 33 + index % 103)) * (64 * 64)
              for index in range(sampled)]
    pcm = b"".join(struct.pack("<hh", index * 3 % 18000 - 9000, index * 7 % 22000 - 11000)
                   for index in range(sampled * 2000))
    sound = tmp_path / "standin.wav"
    with wave.open(str(sound), "wb") as writer:
        writer.setnchannels(2)
        writer.setsampwidth(2)
        writer.setframerate(48000)
        writer.writeframes(pcm)
    generated = tmp_path / "standin.mkv"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "rawvideo", "-pixel_format", "rgb24",
                    "-video_size", "64x64", "-framerate", "24", "-i", "pipe:0", "-i", str(sound),
                    "-map", "0:v:0", "-map", "1:a:0", "-c:v", "ffv1", "-pix_fmt", "gbrp",
                    "-c:a", "pcm_s16le", str(generated)], input=b"".join(frames), check=True, capture_output=True)
    return assets, pixels, generated, frames, pcm


@pytest.mark.parametrize("delivered,positions,held,mode", [
    (124, [0], [[0, 1]], "chunk"),
    (124, [51], [[51, 52]], "chunk"),
    (124, [61], [[60, 64]], "chunk"),
    (63, [-1], [[60, 63]], "chunk"),
    (63, [0, -1], [[0, 1], [60, 63]], "chunk"),
    (63, [61], [[61, 62]], "frame"),
], ids=["frame-0", "singleton-51", "chunk-61", "last-delivered", "both-ends", "frame-hold"])
def test_cc8_public_stills_deliver_every_rgb_frame_and_generated_stereo_sample(
        tmp_path, delivered, positions, held, mode):
    from astrid.packs.h3_av.shared.compose import _decode_exact_pcm, _decoded_rgb, compose_candidate
    from astrid.packs.h3_av.shared.generation import generation_timing
    from astrid.packs.h3_av.shared.stages import _sealed_plan, compile_stages
    from vibecomfy.cli_loader import load_workflow_any

    sampled = generation_timing(Fraction(delivered, 24))["raw_frames"]
    assets, pixels, generated, standin, pcm = _cc8_public_media(tmp_path, sampled)
    raw = {"version": 2, "duration": f"{delivered}/24", "prompt": "Animate the unowned gaps.",
           "output": {"size": [64, 64]}, "settings": {}, "media": [
               {"id": f"exact-{index}", "asset": f"image-{index}", "role": "timeline", "modality": "image",
                "at": {"frame": position}, **({"hold": mode} if mode == "frame" else {})}
               for index, position in enumerate(positions)]}
    _, prepared, compiled = compile_stages(normalize_request(raw), assets, tmp_path / "public")
    view = _sealed_plan(compiled, preparation=prepared)
    assert compiled["status"] == "compiled" and prepared["status"] == "prepared"
    stills = view["resolved_job_view"]["stills"]
    assert [row["requested_frame"] for row in stills] == [delivered - 1 if x == -1 else x for x in positions]
    assert [row["delivered_hold"] for row in stills] == held
    assert [row["occurrence"] for row in stills] == [f"occurrence-{index + 1}" for index in range(len(positions))]
    assert all(row["source_offset"] == 0 for row in stills)
    assert all(row["requested_frame_count"] == row["delivered_frame_count"] == delivered for row in stills)
    assert all(row["sampled_frame_count"] == sampled for row in stills)
    assert all(row["stream"] == "video" for row in prepared["job"]["placed"])
    assert prepared["mask_schedule"]["audio"]["generated_intervals"] == [[0, delivered / 24]]
    assert prepared["mask_schedule"]["audio"]["protected_intervals"] == []
    api = load_workflow_any(compiled["workflow"]["workflow.py"]["path"]).compile("api", run_inputs=compiled["workflow_inputs"])
    assert sum(row["class_type"] == "SamplerCustomAdvanced" for row in api.values()) == 1
    assert sum(row["class_type"] == "VHS_VideoCombine" for row in api.values()) == 1
    assert any(row["class_type"] == "MiniMaxH3SetAVNoiseMask" for row in api.values())
    v2v = next(row for row in api.values() if row["class_type"] == "H3V2VGranularFractionalDenoise")
    assert v2v["inputs"]["mask_temporal_reduce"] == "max"
    if mode == "frame":
        assert compiled["capabilities"]["video_time_mask"]["frame_values"] == [1.0] * sampled
        guide, = [row for row in api.values() if row["class_type"] == "MiniMaxH3AddGuide"]
        assert guide["inputs"]["frame_idx"] == 61
        assert "guide" in prepared["job"]["contribution_snapshot"]["document"]["used_kinds"]
        assert not prepared["job"].get("guides")  # no second authored occurrence
        assert "small jump" in stills[0]["warning"]
        assert any("small jump" in row["message"] for row in prepared["warnings"])
    if positions != [0] and mode == "chunk":
        mask = compiled["capabilities"]["video_time_mask"]["frame_values"]
        for frame in range(sampled):
            frozen = any(row["snapped_chunk"][0] <= frame < row["snapped_chunk"][1] for row in stills)
            assert mask[frame] == (0 if frozen else 1), frame
        if delivered == 63:
            assert mask[63] == 0 and mask[64:] == [1] * 9
    source = tmp_path / "public" / "compile" / "prepared-still-source.mkv"
    result = compose_candidate(preparation=prepared, generated=generated, source=source, out_dir=tmp_path / "composed")
    candidate = Path(result["candidate"]["path"])
    actual = list(_decoded_rgb(candidate, first=0, count=delivered, width=64, height=64))
    assert pixels[0] != pixels[1] and all(pixel not in standin for pixel in pixels)
    for frame in range(delivered):
        owner = next((index for index, span in enumerate(held) if span[0] <= frame < span[1]), None)
        assert actual[frame] == (standin[frame] if owner is None else pixels[owner]), frame
    soundtrack, channels = _decode_exact_pcm(candidate)
    assert channels == 2
    assert soundtrack == pcm[:delivered * 2000 * 4]
    assert len(actual) == delivered
    assert result["status"] == "composed"


def test_cc8_public_still_and_declared_clip_keep_occurrence_rgb_and_pcm_offsets(tmp_path):
    from astrid.packs.h3_av.shared.compose import _decode_exact_pcm, _decoded_rgb, compose_candidate
    from astrid.packs.h3_av.shared.prepare import prepare_request

    assets, pixels, generated, standin, pcm = _cc8_public_media(tmp_path, 73)
    assets["clip"] = str(generated)
    raw = {"version": 2, "duration": "63/24", "prompt": "Animate the gaps.",
           "output": {"size": [64, 64]}, "media": [
               {"id": "trimmed", "asset": "clip", "role": "timeline", "modality": "video",
                "at": {"frame": 10}, "range": [{"frame": 7}, {"frame": 24}]},
               {"id": "last", "asset": "image-0", "role": "timeline", "modality": "image", "at": {"frame": -1}}]}
    prepared = prepare_request(normalize_request(raw), asset_map=assets)
    compiled = compile_preparation(prepared, out_dir=tmp_path / "compile")
    assert compiled["status"] == "compiled"
    bound, = [row for row in prepared["occurrence_bindings"] if row["occurrence"] == "occurrence-1"]
    assert bound["prepared_offsets"] == {"video": 7, "audio": 14000}
    source = tmp_path / "compile" / "prepared-still-source.mkv"
    assert list(_decoded_rgb(source, first=10, count=17, width=64, height=64)) == standin[7:24]
    result = compose_candidate(preparation=prepared, generated=generated, source=source, out_dir=tmp_path / "composed")
    actual = list(_decoded_rgb(Path(result["candidate"]["path"]), first=0, count=63, width=64, height=64))
    for frame in range(63):
        expected = standin[frame - 3] if 10 <= frame < 27 else pixels[0] if 60 <= frame < 63 else standin[frame]
        assert actual[frame] == expected, frame
    actual_pcm, channels = _decode_exact_pcm(Path(result["candidate"]["path"]))
    assert channels == 2
    expected_pcm = bytearray(pcm[:63 * 2000 * 4])
    expected_pcm[20000 * 4:54000 * 4] = pcm[14000 * 4:48000 * 4]
    assert actual_pcm == expected_pcm


def _vhs_aac_mux(tmp_path, name, frames, audio_32k, *, pad_audio=True):
    """Mux like the H3 workflow's VHS_VideoCombine: AAC model audio, ``-shortest``.

    Pictures are lossless RGB so every stand-in frame stays exact; the audio
    pass repeats the node's arguments (32 kHz f32le stdin, AAC, apad, -shortest).
    """
    video = tmp_path / f"{name}-pictures.mp4"
    muxed = tmp_path / f"{name}.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "rawvideo", "-pixel_format", "rgb24",
                    "-video_size", "64x64", "-framerate", "24", "-i", "pipe:0", "-c:v", "libx264rgb",
                    "-qp", "0", "-pix_fmt", "rgb24", str(video)], input=b"".join(frames), check=True, capture_output=True)
    apad = ["-af", f"apad=whole_dur={len(frames) / 24 + 1}"] if pad_audio else []
    subprocess.run(["ffmpeg", "-v", "error", "-n", "-i", str(video), "-ar", "32000", "-ac", "2", "-f", "f32le",
                    "-i", "-", "-c:v", "copy", "-c:a", "aac", "-movflags", "use_metadata_tags", *apad,
                    "-shortest", str(muxed)], input=audio_32k, check=True, capture_output=True)
    return muxed


@pytest.mark.ffmpeg
def test_cc8_end_stills_at_124_frames_compose_the_picture_bounded_aac_generated_audio(tmp_path):
    """Live failure: 124 frames (31/6 s), chunk stills at frame 0 and -1.

    124 frames is on the native 17k+5 grid, so nothing is trimmed: the model
    decodes 207 ticks (165600 samples at 32 kHz, 248400 at 48 kHz) but the
    -shortest AAC mux keeps 161 whole 1024-sample frames, 247296 of the
    248000 delivered samples.
    """
    import struct

    from astrid.packs.h3_av.shared.compose import (
        CompositionError, _decode_exact_pcm, _decoded_rgb, _muxed_audio_tail_floor, compose_candidate)
    from astrid.packs.h3_av.shared.generation import generation_timing
    from astrid.packs.h3_av.shared.stages import compile_stages

    delivered = 124
    timing = generation_timing(Fraction(31, 6))
    assert (timing["requested_frames"], timing["raw_frames"], timing["trim_tail_frames"]) == (delivered, delivered, 0)
    assets, pixels, _, standin, _ = _cc8_public_media(tmp_path, delivered)
    ticks = round(Fraction(delivered * 40, 24))
    assert ticks == 207
    audio = b"".join(struct.pack("<ff", (index % 640) / 640 - 0.5, (index % 400) / 800 - 0.25)
                     for index in range(ticks * 800))
    generated = _vhs_aac_mux(tmp_path, "generated", standin, audio)
    generated_pcm, channels = _decode_exact_pcm(generated, generated=True)
    assert channels == 2 and len(generated_pcm) == 247296 * 4 < delivered * 2000 * 4
    assert _muxed_audio_tail_floor(generated, delivered * 2000) == 247296
    assert _muxed_audio_tail_floor(generated, delivered * 2000 + 1) is None
    assert _muxed_audio_tail_floor(tmp_path / "standin.mkv", delivered * 2000) is None

    raw = {"version": 2, "duration": "31/6", "prompt": "Animate between exact endpoint images.",
           "output": {"size": [64, 64]}, "settings": {"steps": 8, "seed": 42, "turbo": {"enabled": True}},
           "media": [{"id": f"still{index}", "asset": f"image-{index}", "role": "timeline", "modality": "image",
                      "at": {"frame": position}, "hold": "chunk"} for index, position in enumerate((0, -1))]}
    _, prepared, compiled = compile_stages(normalize_request(raw), assets, tmp_path / "public")
    assert compiled["status"] == "compiled" and prepared["status"] == "prepared"
    assert [row["still"]["delivered_hold"] for row in prepared["job"]["placed"]] == [[0, 1], [120, 124]]
    assert prepared["mask_schedule"]["audio"]["generated_intervals"] == [[0, delivered / 24]]
    source = tmp_path / "public" / "compile" / "prepared-still-source.mkv"

    result = compose_candidate(preparation=prepared, generated=generated, source=source, out_dir=tmp_path / "composed")
    candidate = Path(result["candidate"]["path"])
    assert result["status"] == "composed"
    actual = list(_decoded_rgb(candidate, first=0, count=delivered, width=64, height=64))
    assert len(actual) == delivered
    for frame, picture in enumerate(actual):
        assert picture == (pixels[0] if frame == 0 else pixels[1] if frame >= 120 else standin[frame]), frame
    soundtrack, delivered_channels = _decode_exact_pcm(candidate)
    assert delivered_channels == 2
    assert soundtrack == generated_pcm + bytes((delivered * 2000 - 247296) * 4)

    # Audio that stops before the mux's own cut was really truncated: refuse it.
    short = _vhs_aac_mux(tmp_path, "short", standin, audio[:160 * 1024 * 8], pad_audio=False)
    assert len(_decode_exact_pcm(short, generated=True)[0]) < 247296 * 4
    with pytest.raises(CompositionError, match="does not cover its requested sample spans"):
        compose_candidate(preparation=prepared, generated=short, source=source, out_dir=tmp_path / "refused")


@pytest.mark.ffmpeg
@pytest.mark.parametrize("delivered, kept", [(124, 247296), (192, 384000), (140, 280000)])
def test_source_free_generation_conforms_the_picture_bounded_aac_tail(tmp_path, delivered, kept):
    """Native-grid lengths (no trimmed tail) lose part of one AAC frame to the mux; others do not."""
    import struct
    import wave

    from astrid.packs.h3_av.shared.compose import _decode_exact_pcm, _normalize_full_replacement
    from astrid.packs.h3_av.shared.generation import generation_timing

    raw = generation_timing(Fraction(delivered, 24))["raw_frames"]
    frames = [bytes((index % 251, 7, 9)) * (64 * 64) for index in range(raw)]
    audio = b"".join(struct.pack("<ff", (index % 320) / 640, -(index % 160) / 640)
                     for index in range(round(Fraction(raw * 40, 24)) * 800))
    generated = _vhs_aac_mux(tmp_path, "generated", frames, audio)
    generated_pcm, channels = _decode_exact_pcm(generated, generated=True)
    destination = tmp_path / "candidate.mkv"
    normalized = _normalize_full_replacement(generated_video=generated, generated_audio=None,
                                destination=destination, duration=delivered / 24)
    if kept < delivered * 2000:
        assert normalized["generated_mux_tail_silence"] == [kept, delivered * 2000]
    else:
        assert "generated_mux_tail_silence" not in normalized
    with wave.open(str(destination.with_suffix(".delivery.wav")), "rb") as reader:
        pcm = reader.readframes(reader.getnframes())
    assert channels == 2 and len(pcm) == delivered * 2000 * 4
    assert pcm == generated_pcm[:kept * 4] + bytes((delivered * 2000 - kept) * 4)


@pytest.mark.ffmpeg
@pytest.mark.parametrize("delivered,kept", [(119, 236544), (121, 241152), (130, 259584)])
def test_cc16_prefix_continuation_records_only_the_picture_bounded_aac_tail(tmp_path, delivered, kept):
    """The existing native prefix path keeps source PCM and every generated sample index."""
    import struct

    from astrid.packs.h3_av.shared.compose import (
        CompositionError, _decode_exact_pcm, _decoded_rgb, _exact_audio_for_request,
        _muxed_audio_tail_floor, compose_candidate,
    )

    prefix = 41
    source_dir = tmp_path / "source"
    source_dir.mkdir()
    _, _, source, source_frames, source_pcm = _cc8_public_media(source_dir, prefix)
    frames = [bytes((index % 251, 7, 9)) * (64 * 64) for index in range(delivered)]
    audio = b"".join(struct.pack("<ff", (index % 320) / 640, -(index % 160) / 640)
                     for index in range(round(Fraction(delivered * 32000, 24))))
    generated = _vhs_aac_mux(tmp_path, "generated", frames, audio)
    generated_pcm, channels = _decode_exact_pcm(generated, generated=True)
    assert channels == 2 and len(generated_pcm) == kept * 4
    assert _muxed_audio_tail_floor(generated, delivered * 2000) == kept

    request = normalize_request({
        "version": 2, "prompt": "Continue from the exact prefix.", "duration": f"{delivered}/24",
        "output": {"size": [64, 64]},
        "media": [{"id": "prefix", "asset": "source", "role": "timeline", "modality": "video",
                   "at": {"frame": 0}, "range": [0, f"{prefix}/24"]}],
    })
    prepared = prepare_request(request, asset_map={"source": str(source)})
    compiled = compile_preparation(prepared, out_dir=tmp_path / "compiled")
    assert compiled["continuation_timing"]["expected_graph_output_frames"] == delivered
    result = compose_candidate(preparation=prepared, source=source, generated=generated,
                               out_dir=tmp_path / "composed")
    candidate = Path(result["candidate"]["path"])
    assert result["status"] == "composed"
    assert result["coverage"]["candidate"]["video"]["frames"] == delivered
    assert list(_decoded_rgb(candidate, first=0, count=delivered, width=64, height=64)) == (
        source_frames + frames[prefix:])
    pcm, delivered_channels = _decode_exact_pcm(candidate)
    assert delivered_channels == 2
    assert pcm == source_pcm + generated_pcm[prefix * 2000 * 4:] + bytes((delivered * 2000 - kept) * 4)
    assert result["composition"]["exact_audio"]["delivered_spans"] == [
        {"samples": [0, prefix * 2000], "source": "source"},
        {"samples": [prefix * 2000, delivered * 2000], "source": "generated",
         "generated_mux_tail_silence": [kept, delivered * 2000]},
    ]

    # One fewer coded audio frame is real truncation, even for the same pictures.
    short = _vhs_aac_mux(tmp_path, "short", frames,
                         audio[:(kept * 2 // 3 - 1024) * 8], pad_audio=False)
    assert len(_decode_exact_pcm(short, generated=True)[0]) < kept * 4
    with pytest.raises(CompositionError, match="prefix continuation generated audio is short; no PCM padding is allowed"):
        _exact_audio_for_request(prepared, source=source, generated=short,
                                 destination=tmp_path / "refused.wav",
                                 duration=delivered / 24, source_offset=0)
    assert not (tmp_path / "refused.wav").exists()


@pytest.mark.ffmpeg
def test_source_free_compose_candidate_records_mux_tail_silence(tmp_path):
    """Source-free composition records the padded mux tail in its manifest.

    ``_normalize_full_replacement`` reports ``generated_mux_tail_silence``
    in its return value, but the delivered record is the composition
    manifest ``compose_candidate`` publishes: the source-free branch must
    copy that span into ``composition_method``. Deleting that copy leaves
    the return-value record intact yet loses it from the manifest, so
    only an assertion on the manifest ``compose_candidate`` returns pins
    it. The 124-frame fixture is the source-free tail fixture above: the
    32 kHz AAC mux keeps 247296 of 248000 delivered samples.
    """
    import struct

    from PIL import Image

    from astrid.packs.h3_av.shared.compose import _decode_exact_pcm, compose_candidate
    from astrid.packs.h3_av.shared.generation import generation_timing

    delivered, kept = 124, 247296
    total = delivered * 2000
    raw_frames = generation_timing(Fraction(delivered, 24))["raw_frames"]
    assert raw_frames == delivered
    frames = [bytes((index % 251, 7, 9)) * (64 * 64) for index in range(raw_frames)]
    audio = b"".join(struct.pack("<ff", (index % 320) / 640, -(index % 160) / 640)
                     for index in range(round(Fraction(raw_frames * 40, 24)) * 800))
    generated = _vhs_aac_mux(tmp_path, "generated", frames, audio)
    generated_pcm, channels = _decode_exact_pcm(generated, generated=True)
    assert channels == 2 and len(generated_pcm) == kept * 4 < total * 4

    reference = tmp_path / "look.png"
    Image.new("RGB", (64, 64), color=(32, 64, 128)).save(reference)
    request = normalize_request({
        "version": 2,
        "duration": "31/6",
        "prompt": "Animate <Picture 1> with synchronized sound.",
        "output": {"size": [64, 64]},
        "media": [{"id": "look", "asset": "look.png", "role": "reference", "modality": "image"}],
        "settings": {},
    })
    preparation = prepare_request(request, asset_map={"look.png": str(reference)})
    assert preparation["status"] == "prepared"

    composition = compose_candidate(
        preparation=preparation, generated=generated, out_dir=tmp_path / "composed")
    assert composition["status"] == "composed"
    assert composition["composition"]["generated_mux_tail_silence"] == [kept, total]


@pytest.mark.ffmpeg
def test_continuation_accepts_only_the_mux_sub_frame_cut_and_records_its_silence(tmp_path):
    """AAC-1 continuation caveat, bounded to this branch's continuation fixture.

    A 42-frame prefix continued to 48 frames: VHS_VideoCombine's ``-shortest``
    AAC mux keeps 62 whole 1024-sample frames at 32 kHz, i.e. 95232 of the
    96000 delivered samples at 48 kHz (768 short, under one 1536-sample codec
    frame at 48 kHz). Composition accepts exactly that cut, fills the tail
    with silence and records it as ``generated_mux_tail_silence``. Shorter
    audio is still refused: a lossless PCM file 900 samples short (also under
    one frame, but not such a mux) and an AAC mux whose audio stops before
    its own cut are both truncated, never padded.
    """
    from astrid.packs.h3_av.shared.compose import (
        CompositionError, _decode_exact_pcm, _muxed_audio_tail_floor, compose_candidate)

    def av_stereo(path, *, frames, color, frequency):
        # The contract ``_av`` stand-in is mono; the workflow mux is stereo, so
        # pin stereo here to keep every sample count below in delivered samples.
        subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                        "-f", "lavfi", "-i", f"color=c={color}:s=1024x576:r=24",
                        "-f", "lavfi", "-i", f"sine=frequency={frequency}:sample_rate=48000",
                        "-frames:v", str(frames), "-t", str(frames / 24),
                        "-c:v", "ffv1", "-c:a", "pcm_s16le", "-ac", "2", str(path)],
                       check=True, capture_output=True)

    total, kept, mux_cut = 48 * 2000, 42 * 2000, 95232
    source = tmp_path / "source.mkv"
    av_stereo(source, frames=42, color="blue", frequency=440)
    request = normalize_request({"version": 2, "prompt": "Continue", "duration": 2,
        "media": [{"asset": "source", "role": "timeline", "modality": "video", "at": {"frame": 0}, "range": [0, 1.75]}]})
    preparation = prepare_request(request, asset_map={"source": str(source)})
    assert preparation["mask_schedule"]["audio"]["protected_intervals"] == [[0.0, 1.75]]
    assert preparation["mask_schedule"]["audio"]["generated_intervals"] == [[1.75, 2.0]]
    manifest = compile_preparation(preparation, out_dir=tmp_path / "compiled")
    timing = manifest["continuation_timing"]
    assert (timing["source_frames"], timing["requested_new_frames"]) == (42, 6)
    assert timing["expected_graph_output_frames"] == 48
    standin = tmp_path / "standin.mkv"
    av_stereo(standin, frames=48, color="red", frequency=880)

    def vhs_aac_mux(name, *, audio_32k=None, pad_audio=True, shortest=True):
        """Mux the stand-in as VHS_VideoCombine does: copied pictures, AAC ``-shortest``."""
        pictures, muxed = tmp_path / f"{name}-pictures.mp4", tmp_path / f"{name}.mp4"
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(standin), "-map", "0:v:0",
                        "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(pictures)],
                       check=True, capture_output=True)
        if audio_32k is None:
            audio_32k = subprocess.run(["ffmpeg", "-v", "error", "-i", str(standin), "-map", "0:a:0",
                                        "-ar", "32000", "-ac", "2", "-f", "f32le", "-"],
                                       check=True, capture_output=True).stdout
        apad = ["-af", f"apad=whole_dur={48 / 24 + 1}"] if pad_audio else []
        shortest_flag = ["-shortest"] if shortest else []
        subprocess.run(["ffmpeg", "-v", "error", "-n", "-i", str(pictures), "-ar", "32000", "-ac", "2",
                        "-f", "f32le", "-i", "-", "-c:v", "copy", "-c:a", "aac",
                        "-movflags", "use_metadata_tags", *apad, *shortest_flag, str(muxed)],
                       input=audio_32k, check=True, capture_output=True)
        return muxed

    # Accepted: audio reaches the mux's own cut; the dropped sub-frame tail is
    # silence at the same indices, recorded on the delivered span.
    generated = vhs_aac_mux("generated")
    generated_pcm, channels = _decode_exact_pcm(generated, generated=True)
    assert channels == 2 and len(generated_pcm) == mux_cut * 4 < total * 4
    assert _muxed_audio_tail_floor(generated, total) == mux_cut
    composition = compose_candidate(preparation=preparation, generated=generated, source=source,
                                    out_dir=tmp_path / "composed")
    assert composition["status"] == "composed"
    assert composition["coverage"]["candidate"]["video"]["frames"] == 48
    assert composition["composition"]["exact_audio"]["delivered_spans"] == [
        {"samples": [0, kept], "source": "source"},
        {"samples": [kept, total], "source": "generated", "generated_mux_tail_silence": [mux_cut, total]},
    ]
    delivered, delivered_channels = _decode_exact_pcm(Path(composition["candidate"]["path"]))
    source_pcm, _ = _decode_exact_pcm(source)
    assert delivered_channels == 2 and len(delivered) == total * 4
    assert delivered[:kept * 4] == source_pcm[:kept * 4]
    assert delivered[kept * 4:mux_cut * 4] == generated_pcm[kept * 4:mux_cut * 4]
    assert delivered[mux_cut * 4:] == bytes((total - mux_cut) * 4)

    # Refused: 900 samples short as lossless PCM. The shortfall is also under
    # one codec frame, but this is not the mux's own cut, so nothing is padded.
    truncated = tmp_path / "truncated.mkv"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(standin), "-map", "0:v:0", "-map", "0:a:0",
                    "-c:v", "copy", "-af", f"atrim=end_sample={total - 900}", "-c:a", "pcm_s16le",
                    str(truncated)], check=True, capture_output=True)
    assert len(_decode_exact_pcm(truncated, generated=True)[0]) == (total - 900) * 4
    assert _muxed_audio_tail_floor(truncated, total) is None
    with pytest.raises(CompositionError, match="prefix continuation generated audio is short; no PCM padding is allowed"):
        compose_candidate(preparation=preparation, generated=truncated, source=source,
                          out_dir=tmp_path / "refused-pcm")

    # Refused: an AAC mux whose audio stops before its own cut (60k samples at
    # 32 kHz is 90k at 48 kHz, before the 95232 cut) was really truncated.
    full_32k = subprocess.run(["ffmpeg", "-v", "error", "-i", str(standin), "-map", "0:a:0",
                               "-ar", "32000", "-ac", "2", "-f", "f32le", "-"],
                              check=True, capture_output=True).stdout
    short_mux = vhs_aac_mux("short", audio_32k=full_32k[:60000 * 8], pad_audio=False, shortest=False)
    assert len(_decode_exact_pcm(short_mux, generated=True)[0]) < mux_cut * 4
    assert _muxed_audio_tail_floor(short_mux, total) == mux_cut
    with pytest.raises(CompositionError, match="does not cover the compiled raw/context timeline"):
        compose_candidate(preparation=preparation, generated=short_mux, source=source,
                          out_dir=tmp_path / "refused-short-mux")


def test_splice_exact_pcm_mux_floor_boundary():
    """The splice gate pads only audio that reaches the mux cut, never below it."""
    from astrid.packs.h3_av.shared.compose import CompositionError, _splice_exact_pcm

    total, floor = 10000, 9000
    source = b"\x01\x00" * total
    generated = b"\x02\x00" * floor
    assert _splice_exact_pcm(source, channels=1, total_samples=total, generated=generated,
                             generated_spans=[(0, total)], generated_mux_floor=floor) == \
        generated + b"\x00\x00" * (total - floor)
    for short_by in (1, 2, 100, 1536):
        with pytest.raises(CompositionError, match="generated audio does not cover its requested sample spans"):
            _splice_exact_pcm(source, channels=1, total_samples=total,
                              generated=generated[:(floor - short_by) * 2],
                              generated_spans=[(0, total)], generated_mux_floor=floor)


def _rate_aac_mux(tmp_path, name, pictures, audio_f32, *, rate, pad_audio=True, shortest=True):
    """Mux raw RGB pictures with stereo AAC at ``rate`` like VHS_VideoCombine."""
    video = tmp_path / f"{name}-pictures.mp4"
    muxed = tmp_path / f"{name}.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "rawvideo", "-pixel_format", "rgb24",
                    "-video_size", "64x64", "-framerate", "24", "-i", "pipe:0", "-c:v", "libx264rgb",
                    "-qp", "0", "-pix_fmt", "rgb24", str(video)], input=b"".join(pictures), check=True, capture_output=True)
    command = ["ffmpeg", "-v", "error", "-n", "-i", str(video), "-ar", str(rate), "-ac", "2", "-f", "f32le",
               "-i", "-", "-c:v", "copy", "-c:a", "aac", "-movflags", "use_metadata_tags"]
    if pad_audio:
        command += ["-af", f"apad=whole_dur={len(pictures) / 24 + 1}"]
    if shortest:
        command += ["-shortest"]
    subprocess.run([*command, str(muxed)], input=audio_f32, check=True, capture_output=True)
    return muxed


def _exact_audio_preparation(total):
    return {"request": {"version": 2, "media": [{"occurrence_id": "clip", "role": "timeline", "edit": [
        {"stream": "audio", "action": "generate", "resolved": {"range": [0, total]}}]}]},
        "mask_schedule": {"audio": {}}, "assets": []}


@pytest.mark.ffmpeg
def test_exact_audio_accepts_mux_cut_and_refuses_below_it(tmp_path):
    """124-frame exact audio: at the mux cut the tail is recorded silence; below it, refusal."""
    import struct

    from astrid.packs.h3_av.shared.compose import (
        CompositionError, _decode_exact_pcm, _exact_audio_for_request, _muxed_audio_tail_floor)

    delivered, total, floor = 124, 124 * 2000, 247296
    pictures = [bytes((index % 251, 7, 9)) * (64 * 64) for index in range(delivered)]
    audio = b"".join(struct.pack("<ff", (index % 640) / 640 - 0.5, (index % 400) / 800 - 0.25)
                     for index in range(207 * 800))
    generated = _rate_aac_mux(tmp_path, "generated", pictures, audio, rate=32000)
    generated_pcm, channels = _decode_exact_pcm(generated, generated=True)
    assert channels == 2 and len(generated_pcm) == floor * 4
    assert _muxed_audio_tail_floor(generated, total) == floor
    _, pcm, _, spans = _exact_audio_for_request(
        _exact_audio_preparation(total), source=generated, generated=generated,
        destination=tmp_path / "accepted.wav", duration=total / 48000, source_offset=0)
    assert pcm == generated_pcm + bytes((total - floor) * 4)
    assert spans == [{"samples": [0, total], "source": "generated",
                      "generated_mux_tail_silence": [floor, total]}]

    for name, kept_frames in (("short1", 160), ("short2", 150)):
        short = _rate_aac_mux(tmp_path, name, pictures, audio[:kept_frames * 1024 * 8],
                              rate=32000, pad_audio=False, shortest=False)
        assert len(_decode_exact_pcm(short, generated=True)[0]) == kept_frames * 1536 * 4
        assert _muxed_audio_tail_floor(short, total) == floor
        with pytest.raises(CompositionError, match="generated audio does not cover its requested sample spans"):
            _exact_audio_for_request(_exact_audio_preparation(total), source=short, generated=short,
                                     destination=tmp_path / f"{name}.wav", duration=total / 48000, source_offset=0)


@pytest.mark.ffmpeg
def test_mux_tail_floor_keeps_shortfall_under_one_48k_frame_at_low_rates(tmp_path):
    """At 8 kHz one AAC frame is 6144 samples at 48 kHz, so a 6128-sample shortfall is refused."""
    import struct

    from astrid.packs.h3_av.shared.compose import (
        CompositionError, _decode_exact_pcm, _exact_audio_for_request, _muxed_audio_tail_floor)

    for name, frames, total, decoded, accepted in (
            ("long", 43, 43 * 2000, 79872, False), ("exact", 40, 40 * 2000, 79872, True)):
        pictures = [bytes((index % 251, 7, 9)) * (64 * 64) for index in range(frames)]
        ticks = round(Fraction(frames * 40, 24))
        audio = b"".join(struct.pack("<ff", (index % 320) / 640, -(index % 160) / 640)
                         for index in range(ticks * 200))
        generated = _rate_aac_mux(tmp_path, name, pictures, audio, rate=8000)
        generated_pcm, channels = _decode_exact_pcm(generated, generated=True)
        assert channels == 2 and len(generated_pcm) == decoded * 4
        if accepted:
            assert _muxed_audio_tail_floor(generated, total) == decoded
            _, pcm, _, spans = _exact_audio_for_request(
                _exact_audio_preparation(total), source=generated, generated=generated,
                destination=tmp_path / f"{name}.wav", duration=total / 48000, source_offset=0)
            assert pcm == generated_pcm + bytes((total - decoded) * 4)
            assert spans == [{"samples": [0, total], "source": "generated",
                              "generated_mux_tail_silence": [decoded, total]}]
        else:
            assert _muxed_audio_tail_floor(generated, total) is None
            with pytest.raises(CompositionError, match="generated audio does not cover its requested sample spans"):
                _exact_audio_for_request(_exact_audio_preparation(total), source=generated, generated=generated,
                                         destination=tmp_path / f"{name}.wav", duration=total / 48000, source_offset=0)


@pytest.mark.ffmpeg
@pytest.mark.parametrize("rate", [8000, 16000, 24000])
def test_mux_tail_floor_refuses_exactly_1536_sample_shortfall_at_low_rates(tmp_path, rate):
    """96 frames at 24 fps muxed at 8/16/24 kHz decode exactly 1536 samples short.

    At each rate the picture-bounded AAC cut is 190464 of 192000 delivered
    samples, so ``needed - cut`` is exactly the cap. The card requires
    *strictly* under 1536, so ``_muxed_audio_tail_floor`` must return
    ``None`` for that need and both gates must refuse the short audio:
    the cc8 exact-audio gate (``_exact_audio_for_request``) and the
    source-free gate (``_normalize_full_replacement``). Accepting a
    shortfall of exactly 1536 (``>= 1537``) would let both gates pad it.
    """
    import struct

    from astrid.packs.h3_av.shared.compose import (
        CompositionError, _decode_exact_pcm, _exact_audio_for_request,
        _muxed_audio_tail_floor, _normalize_full_replacement)

    delivered = 96
    total = delivered * 2000
    cut = total - 1536
    assert cut == 190464
    pictures = [bytes((index % 251, 7, 9)) * (64 * 64) for index in range(delivered)]
    ticks = round(Fraction(delivered * 40, 24))
    assert ticks == 160
    audio = b"".join(struct.pack("<ff", (index % 320) / 640, -(index % 160) / 640)
                     for index in range(ticks * (rate // 40)))
    generated = _rate_aac_mux(tmp_path, f"generated-{rate}", pictures, audio, rate=rate)
    generated_pcm, channels = _decode_exact_pcm(generated, generated=True)
    assert channels == 2 and len(generated_pcm) == cut * 4
    assert _muxed_audio_tail_floor(generated, total) is None

    with pytest.raises(CompositionError, match="generated audio does not cover its requested sample spans"):
        _exact_audio_for_request(_exact_audio_preparation(total), source=generated, generated=generated,
                                 destination=tmp_path / f"exact-{rate}.wav", duration=total / 48000, source_offset=0)
    with pytest.raises(CompositionError, match="generated audio does not cover its requested sample spans"):
        _normalize_full_replacement(generated_video=generated, generated_audio=None,
                                    destination=tmp_path / f"normalized-{rate}.mkv", duration=delivered / 24)


@pytest.mark.ffmpeg
def test_continuation_refuses_generated_audio_below_mux_cut(tmp_path, monkeypatch):
    """Audio one sample short of the mux cut reaches the continuation gate and is refused there."""
    import astrid.packs.h3_av.shared.compose as compose_module
    from astrid.packs.h3_av.shared.compose import (
        CompositionError, _decode_exact_pcm, _muxed_audio_tail_floor, compose_candidate)

    def av_stereo(path, *, frames, color, frequency):
        subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                        "-f", "lavfi", "-i", f"color=c={color}:s=1024x576:r=24",
                        "-f", "lavfi", "-i", f"sine=frequency={frequency}:sample_rate=48000",
                        "-frames:v", str(frames), "-t", str(frames / 24),
                        "-c:v", "ffv1", "-c:a", "pcm_s16le", "-ac", "2", str(path)],
                       check=True, capture_output=True)

    total, kept, mux_cut = 48 * 2000, 42 * 2000, 95232
    source = tmp_path / "source.mkv"
    av_stereo(source, frames=42, color="blue", frequency=440)
    request = normalize_request({"version": 2, "prompt": "Continue", "duration": 2,
        "media": [{"asset": "source", "role": "timeline", "modality": "video", "at": {"frame": 0}, "range": [0, 1.75]}]})
    preparation = prepare_request(request, asset_map={"source": str(source)})
    manifest = compile_preparation(preparation, out_dir=tmp_path / "compiled")
    assert manifest["continuation_timing"]["expected_graph_output_frames"] == 48
    standin = tmp_path / "standin.mkv"
    av_stereo(standin, frames=48, color="red", frequency=880)
    pictures, generated = tmp_path / "generated-pictures.mp4", tmp_path / "generated.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(standin), "-map", "0:v:0",
                    "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(pictures)],
                   check=True, capture_output=True)
    audio_32k = subprocess.run(["ffmpeg", "-v", "error", "-i", str(standin), "-map", "0:a:0",
                                "-ar", "32000", "-ac", "2", "-f", "f32le", "-"],
                               check=True, capture_output=True).stdout
    subprocess.run(["ffmpeg", "-v", "error", "-n", "-i", str(pictures), "-ar", "32000", "-ac", "2",
                    "-f", "f32le", "-i", "-", "-c:v", "copy", "-c:a", "aac",
                    "-movflags", "use_metadata_tags", "-af", f"apad=whole_dur={48 / 24 + 1}", "-shortest", str(generated)],
                   input=audio_32k, check=True, capture_output=True)
    generated_pcm, channels = _decode_exact_pcm(generated, generated=True)
    assert channels == 2 and len(generated_pcm) == mux_cut * 4
    assert _muxed_audio_tail_floor(generated, total) == mux_cut

    composition = compose_candidate(preparation=preparation, generated=generated, source=source,
                                    out_dir=tmp_path / "composed")
    assert composition["composition"]["exact_audio"]["delivered_spans"] == [
        {"samples": [0, kept], "source": "source"},
        {"samples": [kept, total], "source": "generated", "generated_mux_tail_silence": [mux_cut, total]},
    ]

    generated_resolved = generated.resolve()
    real_decode = compose_module._decode_exact_pcm
    deficit = [0]

    def truncated_decode(path, **kwargs):
        pcm, decoded_channels = real_decode(path, **kwargs)
        if deficit[0] and Path(path).resolve() == generated_resolved:
            return pcm[:(mux_cut - deficit[0]) * decoded_channels * 2], decoded_channels
        return pcm, decoded_channels

    monkeypatch.setattr(compose_module, "_decode_exact_pcm", truncated_decode)
    for short_by in (1, 2, 100, 1536):
        deficit[0] = short_by
        with pytest.raises(CompositionError, match="prefix continuation generated audio is short; no PCM padding is allowed"):
            compose_candidate(preparation=preparation, generated=generated, source=source,
                              out_dir=tmp_path / f"refused-{short_by}")

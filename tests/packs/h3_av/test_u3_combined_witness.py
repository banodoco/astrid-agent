import json
import subprocess
import zipfile
from pathlib import Path

import pytest
from PIL import Image

from astrid.packs.h3_av.shared.request import normalize_request

@pytest.mark.ffmpeg
def test_public_plan_combines_region_audio_and_references_in_one_sampler(tmp_path):
    from astrid.packs.h3_av.shared.planner import plan_request
    from tests.packs.h3_av.test_character_swap import _files
    from vibecomfy.cli_loader import load_workflow_any

    files = _files(tmp_path, source=True)
    images = []
    for index in range(3):
        path = tmp_path / f"look-{index}.png"
        Image.new("RGB", (64, 64), (index * 50, 30, 90)).save(path)
        files[path.name] = path
        images.append({"id": f"look-{index}", "asset": path.name,
                       "role": "reference", "modality": "image"})
    voice = tmp_path / "speaker.wav"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                    "sine=frequency=880:sample_rate=48000:duration=2", "-ac", "1", str(voice)],
                   check=True, capture_output=True)
    files["speaker.wav"] = voice
    raw = {"version": 2, "prompt": "Use <Picture 1>, <Picture 2>, <Picture 3> and <Audio 1>.",
           "duration": 1, "settings": {"seed": 42}, "media": [
               {"id": "source", "asset": "baseline.mp4", "role": "timeline", "modality": "video",
                "at": {"frame": 0}, "range": [0, 1], "edit": [
                    {"stream": "video", "during": [0, 0.5], "mask": {"rectangle": [0, 0, 512, 288]}},
                    {"stream": "audio", "during": [0.25, 0.75]}]},
               *images, {"id": "speaker", "asset": "speaker.wav", "role": "reference", "modality": "audio"}]}
    plan = plan_request(normalize_request(raw), asset_map={k: str(v) for k, v in files.items()},
                        out_dir=tmp_path / "plan")
    assert plan["pass_count"] == 1
    assert plan["compilation"]["status"] == "compiled"
    assert plan["mask_schedule"]["video"]["generated_intervals"] == [[0.0, 0.5]]
    assert plan["mask_schedule"]["audio"]["generated_intervals"] == [[0.25, 0.75]]
    manifest = json.loads(Path(plan["compilation"]["manifest_path"]).read_text())
    workflow = load_workflow_any(manifest["workflow"]["workflow.py"]["path"])
    inputs = plan["compilation"]["workflow_inputs"]
    graph = workflow.compile("api", run_inputs=inputs)
    samplers = [row for row in graph.values() if row["class_type"] == "SamplerCustomAdvanced"]
    assert len(samplers) == 1
    sampler = samplers[0]
    noise = graph[sampler["inputs"]["noise"][0]]
    assert noise["class_type"] == "RandomNoise"
    assert noise["inputs"]["noise_seed"] == inputs["seed"] == 42
    ref = next(row for row in graph.values() if row["class_type"] == "MiniMaxH3ReferenceToVideo")
    assert ref["inputs"]["prompt"] == raw["prompt"]
    for index in range(3):
        loader = graph[ref["inputs"][f"ref_images.ref_image_{index}"][0]]
        assert loader["inputs"]["image"] == inputs[f"reference_{index}"]
    audio = graph[ref["inputs"]["ref_audios.ref_audio_0"][0]]
    while isinstance(audio["inputs"]["audio"], list):
        audio = graph[audio["inputs"]["audio"][0]]
    assert audio["inputs"]["audio"] == inputs["audio_reference_0"]
    masked = next(row for row in graph.values() if row["class_type"] == "H3V2VGranularFractionalDenoise")
    source_batch = graph[masked["inputs"]["source_frames"][0]]
    assert source_batch["class_type"] == "ImageBatch"
    source = graph[source_batch["inputs"]["image1"][0]]
    assert source["class_type"] == "VHS_LoadVideoFFmpeg"
    assert source["inputs"]["video"] == inputs["source_video"]
    source_audio = graph[masked["inputs"]["source_audio"][0]]
    assert source_audio["inputs"]["audio1"] == [source_batch["inputs"]["image1"][0], 2]
    mask = graph[masked["inputs"]["source_mask"][0]]
    assert mask["class_type"] == "ImageToMask"
    mask_batch = graph[mask["inputs"]["image"][0]]
    mask_loader = graph[mask_batch["inputs"]["image1"][0]]
    assert mask_loader["inputs"]["video"] == inputs["video_mask_0"]
    assert masked["inputs"]["inside_strength"] == 1.0
    assert masked["inputs"]["outside_strength"] == 0
    audio_mask_apply = graph[sampler["inputs"]["latent_image"][0]]
    assert audio_mask_apply["class_type"] == "MiniMaxH3SetAVNoiseMask"
    assert graph[audio_mask_apply["inputs"]["latent"][0]] is masked
    crop = graph[audio_mask_apply["inputs"]["audio_mask"][0]]
    audio_mask = graph[crop["inputs"]["mask"][0]]
    audio_loader = graph[audio_mask["inputs"]["image"][0]]
    assert audio_loader["inputs"]["video"] == inputs["audio_time_mask"]
    assert graph[graph[sampler["inputs"]["guider"][0]]["inputs"]["conditioning"][0]] is ref

    assets = {row["binding"]: row for row in manifest["managed_assets"]["manifest"]["assets"]}
    with zipfile.ZipFile(manifest["managed_assets"]["path"]) as archive:
        def mask_pixels(binding, x, y):
            row = assets[binding]
            assert Path(row["member"]).name == inputs[binding]
            path = tmp_path / f"{binding}.mkv"
            path.write_bytes(archive.read(row["member"]))
            return subprocess.run(
                ["ffmpeg", "-v", "error", "-i", str(path), "-vf",
                 f"format=gray,crop=1:1:{x}:{y}", "-pix_fmt", "gray", "-f", "rawvideo", "-"],
                check=True, capture_output=True,
            ).stdout

        inside = mask_pixels("video_mask_0", 100, 100)
        outside = mask_pixels("video_mask_0", 800, 400)
        audio_values = mask_pixels("audio_time_mask", 0, 0)
    assert inside == bytes([255]) * 12 + bytes(12)
    assert outside == bytes(24)
    assert audio_values[:24] == bytes(6) + bytes([255]) * 12 + bytes(6)


def test_two_nonoverlapping_regions_share_one_sampler(tmp_path):
    from astrid.packs.h3_av.shared.planner import plan_request
    from tests.packs.h3_av.test_moving_masks import _fixtures
    from vibecomfy.cli_loader import load_workflow_any

    source, _ = _fixtures(tmp_path)
    request = normalize_request({"version": 2, "prompt": "Edit both regions", "duration": 1,
        "media": [{"asset": "source", "role": "timeline", "modality": "video", "at": {"frame": 0},
                   "range": [0, 1], "edit": [
                       {"stream": "video", "during": [0, 1], "mask": {"rectangle": [0, 0, 256, 256]}},
                       {"stream": "video", "during": [0, 1], "mask": {"rectangle": [768, 320, 256, 256]}}]}]})
    plan = plan_request(request, asset_map={"source": str(source)}, out_dir=tmp_path / "plan")
    assert plan["pass_count"] == 1
    assert plan["compilation"]["status"] == "compiled"
    manifest = json.loads(Path(plan["compilation"]["manifest_path"]).read_text())
    inputs = plan["compilation"]["workflow_inputs"]
    graph = load_workflow_any(manifest["workflow"]["workflow.py"]["path"]).compile("api", run_inputs=inputs)
    assert sum(row["class_type"] == "SamplerCustomAdvanced" for row in graph.values()) == 1
    masked = next(row for row in graph.values() if row["class_type"] == "H3V2VGranularFractionalDenoise")
    mask = graph[masked["inputs"]["source_mask"][0]]
    assert mask["class_type"] == "LoadImageMask"
    assert mask["inputs"]["image"] == inputs["mask_0"]
    asset = next(row for row in manifest["managed_assets"]["manifest"]["assets"] if row["binding"] == "mask_0")
    with zipfile.ZipFile(manifest["managed_assets"]["path"]) as archive:
        path = tmp_path / "mask.png"
        path.write_bytes(archive.read(asset["member"]))
    with Image.open(path) as raster:
        raster = raster.convert("L")
        assert raster.getpixel((100, 100)) == 255
        assert raster.getpixel((850, 400)) == 255
        assert raster.getpixel((500, 300)) == 0

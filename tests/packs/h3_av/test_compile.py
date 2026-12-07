from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from astrid.packs.h3_av.shared.compile import CompilationError, compile_preparation
from astrid.packs.h3_av.shared.prepare import prepare_request
from astrid.packs.h3_av.shared.request import normalize_request


PROMPT = (
    'End state: Morpheus remains in the same close/medium shot, seated in the red chair in the dark room, '
    'wearing the black coat, with the same camera position, lighting, identity, and acoustic perspective. '
    'In the generated continuation, he begins by saying the exact line: "This is your last chance." He then '
    'continues with the exact line: "You can poo or pee on my face." Preserve the supplied audiovisual prefix, '
    "including Morpheus's original voice, cadence, room tone, and timing, then carry that voice and acoustic "
    'perspective into both requested lines. Keep his expression calm and deliberate, looking forward with one '
    'hand resting in a restrained natural gesture. No camera change, reset, new character, subtitles, or visible text.'
)


def _request(prompt: str = PROMPT):
    return normalize_request({
        "version": 2, "duration": 8, "prompt": prompt,
        "media": [{"id": "source", "asset": "source", "role": "timeline", "modality": "video",
                   "at": {"frame": 0}, "range": [0, 4]}],
        "settings": {"seed": 42, "steps": 8},
    })


@pytest.mark.parametrize("audio", [True, False], ids=["context", "silent-canvas"])
def test_compile_freezes_bundle_and_is_deterministic(tmp_path: Path, audio: bool) -> None:
    from tests.packs.h3_av.test_real_media_preflight import _ffmpeg

    source = tmp_path / "source.mp4"
    sound = ["-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000"] if audio else []
    _ffmpeg("-f", "lavfi", "-i", "color=c=blue:s=1024x576:r=24", *sound,
            "-frames:v", "96", "-t", "4", "-c:v", "libx264", "-pix_fmt", "yuv420p",
            *(["-c:a", "aac"] if audio else ["-an"]), str(source))
    request = _request()
    preparation = prepare_request(request, asset_map={"source": str(source)})

    first = compile_preparation(preparation, out_dir=tmp_path / "first")
    second = compile_preparation(preparation, out_dir=tmp_path / "second")

    assert first["compilation_digest"] == second["compilation_digest"]
    assert Path(first["managed_assets"]["path"]).read_bytes() == Path(second["managed_assets"]["path"]).read_bytes()
    inputs = first["workflow_inputs"]
    assert inputs["model"] == "minimax_h3_ref2va_pruned_int8_convrot.safetensors"
    assert inputs["seed"] == 42
    assert inputs["steps"] == 8
    assert inputs["prompt"] == PROMPT
    assert inputs["source_video"] in {
        row["member"].split("/")[-1] for row in first["managed_assets"]["manifest"]["assets"]}
    if audio:
        # The prefix keeps its PCM: only the last 39 frames are sampled as context.
        assert "audio_time_mask" not in inputs
        timing = first["continuation_timing"]
        assert timing["requested_new_frames"] == 96
        assert timing["raw_extension_frames"] == 141
        assert timing["generated_capacity_frames"] == 102
        assert timing["trim_tail_frames"] == 6
        context = first["capabilities"]["prefix_context"]
        assert (context["source_offset_frames"], context["source_frames"], context["context_frames"]) == (0, 96, 39)
    else:
        # A silent prefix keeps no PCM: the full canvas is sampled with its pictures frozen.
        assert "continuation_timing" not in first
        assert {"audio_time_mask", "video_mask_0"} <= set(inputs)
        assert first["capabilities"]["generation_timing"]["raw_frames"] == 192
    assert first["capabilities"]["output_contract"] == "muxed_av_full_timeline"
    for name in ("workflow.py", "workflow.vibe.json", "source.json"):
        frozen = Path(first["workflow"][name]["path"])
        assert frozen.parent.name == "workflow-bundle"
        assert frozen.is_file()


def test_compile_binds_arbitrary_prompt_in_the_native_graph(tmp_path: Path) -> None:
    source = tmp_path / "source.mp4"
    source.write_bytes(b"fixture-video")
    preparation = prepare_request(_request("a different prompt"), asset_map={"source": str(source)})

    compiled = compile_preparation(preparation, out_dir=tmp_path / "compiled")

    assert compiled["workflow_inputs"]["prompt"] == "a different prompt"


def test_compilation_manifest_round_trips(tmp_path: Path) -> None:
    source = tmp_path / "source.mp4"
    source.write_bytes(b"fixture-video")
    result = compile_preparation(
        prepare_request(_request(), asset_map={"source": str(source)}),
        out_dir=tmp_path / "compiled",
    )
    persisted = json.loads(Path(result["manifest_path"]).read_text(encoding="utf-8"))
    assert persisted["compilation_digest"] == result["compilation_digest"]
    assert persisted["capabilities"]["operation"] == "transform"



"""Plan 70 R1.4: compare the entire port with the archived active capture.

The oracle is the upstream UI graph, not another call to the port builder.
Only D1--D7 in docs/continuation-parity.md may transform that oracle. No
captured pack module is imported: R1.1 can delete those selectable bundles.
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
from fractions import Fraction
import hashlib
from pathlib import Path
import re

import pytest

from astrid.packs.h3_av.shared.generation import (
    build_prefix_continuation_workflow,
    generation_inputs_from_bindings,
)


ROOT = Path(__file__).resolve().parents[3]
CAPTURE = ROOT / "workflows/seitanism_h3_av_extension/source.json"
DIFFERENCES = ROOT / "astrid/packs/h3_av/docs/continuation-parity.md"
CAPTURE_SHA256 = "87a85563ab868d4202a3f37f02e30d4749b865bcf8b050f55991a6c980ca9fa4"
CAPTURE_NAMES = {
    "1": "model", "2": "clip", "3": "video_vae", "4": "audio_vae",
    "5": "shift", "988": "attention", "935": "turbo_lora",
    "1046": "audio_compat", "99": "source", "1045": "source_rate",
    "100": "source_crop", "1037": "source_audio", "1038": "start_mode",
    "1041": "source_audio_mode", "972": "canvas", "102": "duration",
    "1020": "reference_0", "1021": "reference_1", "110": "target",
    "103": "context", "120": "noise", "121": "guider", "124": "sample",
    "937": "sampler", "976": "schedule", "946": "stream", "1043": "output",
}


def _rename(graph, names):
    """Rename identifiers only; retain every node, input, value and edge slot."""
    def value(item):
        if isinstance(item, list):
            if len(item) == 2 and isinstance(item[0], str) and item[0] in graph:
                return [names.get(item[0], item[0]), item[1]]
            return [value(part) for part in item]
        if isinstance(item, dict):
            return {key: value(part) for key, part in item.items()}
        return item

    result = {names.get(ident, ident): value(node) for ident, node in graph.items()}
    assert len(result) == len(graph), "node aliases must be one-to-one"
    return result


def _active_capture():
    from vibecomfy.cli_loader import load_workflow_any

    assert hashlib.sha256(CAPTURE.read_bytes()).hexdigest() == CAPTURE_SHA256
    graph = load_workflow_any(str(CAPTURE)).compile("api")
    # The importer resolves linked primitive values, including steps=8 rather
    # than the stale steps=20 widget, and removes bypassed extension blocks.
    assert graph["1038"]["inputs"] == {"start": "Existing Video"}
    assert graph["1041"]["inputs"] == {"source_audio": "Keep source audio"}
    assert graph["946"]["inputs"]["active_extensions"] == 1
    assert graph["946"]["inputs"].pop("preview_gate") == ["1042", 0]
    # Only the generated-starter arm reads the 0.5-MP selector. It is not an
    # active Existing Video dependency and must not become a parity exception.
    assert graph["972"]["inputs"].pop("generated_width") == ["1024", 0]
    assert graph["972"]["inputs"].pop("generated_height") == ["1024", 1]

    active = set()

    def visit(ident):
        if ident in active:
            return
        active.add(ident)
        for item in graph[ident]["inputs"].values():
            if isinstance(item, list) and len(item) == 2 and item[0] in graph:
                visit(item[0])

    visit("1043")
    assert active == set(CAPTURE_NAMES)
    assert set(graph) - active == {"990", "991", "992", "980", "1024", "1026", "1042"}
    return _rename({ident: graph[ident] for ident in active}, CAPTURE_NAMES)


def _ported_names(graph):
    names = {"99": "source", "prefix_context": "context"}
    unique = {
        "CLIPLoader": "clip", "MiniMaxH3AudioVAECompatibility": "audio_compat",
        "ModelAttentionBackend": "attention", "MiniMaxH3SigmaShift": "shift",
        "BasicGuider": "guider", "SamplerCustomAdvanced": "sample",
        "VAEDecode": "decode_video", "VAEDecodeAudio": "decode_audio",
        "VHS_VideoCombine": "output",
    }
    for kind, name in unique.items():
        found = [ident for ident, node in graph.items() if node["class_type"] == kind]
        assert len(found) == 1, (kind, found)
        names[found[0]] = name
    # Identify the two VAE roles through their consumers, without dropping
    # their filenames or the consumers' edges from the equality comparison.
    names[graph["target"]["inputs"]["vae"][0]] = "video_vae"
    compat = next(ident for ident, name in names.items() if name == "audio_compat")
    names[graph[compat]["inputs"]["audio_vae"][0]] = "audio_vae"
    return names


def _node(kind, **inputs):
    return {"class_type": kind, "inputs": inputs}


def _expected_port(captured, *, source_frames, new_frames, raw_frames, images, speaker):
    """Apply the seven documented differences to captured data, explicitly."""
    graph = deepcopy(captured)
    source = graph["source"]["inputs"]
    target = graph["target"]["inputs"]
    context = graph["context"]["inputs"]
    stream = graph.pop("stream")
    assert graph.pop("output") == _node("MiniMaxH3FinalizeVHSOutput", filenames=["stream", 0])
    stream_inputs = stream["inputs"]

    # D1: the Existing Video wrapper delegates to this node at insert_frame=0.
    assert graph.pop("start_mode") == _node("MiniMaxH3AVStartModeParam", start="Existing Video")
    assert context.pop("start_mode") == ["start_mode", 0]
    assert graph["context"]["class_type"] == "MiniMaxH3StartMaskedContext"
    graph["context"]["class_type"] = "MiniMaxH3ExistingVideoMaskedContext"
    context["insert_frame"] = 0

    # D2: measured input at the requested canvas replaces runtime crop/rate
    # validation and source-size selection. All unchanged loader fields remain.
    assert graph.pop("source_rate") == _node(
        "MiniMaxH3Validate24FPSVideo", images=["source", 0], video_info=["source", 3])
    assert graph.pop("source_crop") == _node("MiniMaxH3CropTo32", images=["source_rate", 0])
    assert graph.pop("canvas") == _node("MiniMaxH3StartCanvasSelector",
        start_mode=["start_mode", 0], source_width=["source_crop", 1], source_height=["source_crop", 2])
    assert (source["custom_width"], source["custom_height"], source["frame_load_cap"]) == (0, 0, 0)
    source.update(video="source.mkv", custom_width=512, custom_height=288, frame_load_cap=source_frames)
    assert (target["width"], target["height"]) == (["canvas", 0], ["canvas", 1])
    target.update(width=512, height=288)
    assert context["source_frames"] == ["source_crop", 0]
    context["source_frames"] = ["source", 0]

    # D3: no selected-file extraction, silent substitute or regeneration arm.
    assert graph.pop("source_audio_mode") == _node(
        "MiniMaxH3AVSourceAudioModeParam", source_audio="Keep source audio")
    assert graph.pop("source_audio") == _node("MiniMaxH3SourceAudioPolicy",
        audio_vae=["audio_compat", 0], mode=["source_audio_mode", 0], source_fps=24,
        source_frames=["source_crop", 0], video_info=["source", 3])
    assert context["source_audio"] == ["source_audio", 0]
    context["source_audio"] = ["source", 2]

    # D4: declared references once, in order; one captured image was bound to
    # both slots. The capture has two slots, not a limit on the native port.
    for index in range(2):
        assert graph.pop(f"reference_{index}") == _node("LoadImage", image="", upload="image")
        assert target.pop(f"ref_images.ref_image_{index}") == [f"reference_{index}", 0]
    for index in range(images):
        ident = f"reference_{index}"
        graph[ident] = _node("LoadImage", image=f"{ident}.png")
        target[f"ref_images.ref_image_{index}"] = [ident, 0]
    if speaker:
        graph["speaker"] = _node("VHS_LoadVideoFFmpeg", video="speaker.mkv", force_rate=24,
            custom_width=0, custom_height=0, frame_load_cap=48, start_time=0, format="AnimateDiff")
        target["ref_videos.ref_video_0"] = ["speaker", 0]
        target["ref_video_audios.ref_video_audio_0"] = ["speaker", 2]

    # D5: the current native Ref2VA adapter replaces the capture's FL2V Turbo.
    lora = graph["turbo_lora"]["inputs"]
    assert lora["lora_name"] == "minimax_h3_fl2v_turbo_8step_v1.0_comfyui_bf16.safetensors"
    lora["lora_name"] = "pika_h3_flex_turbo_8step_hd_ref2va.safetensors"

    # D6: bounded requested suffix; retain the captured 5+17k target rule.
    duration = graph.pop("duration")
    assert duration == _node("ComfyMathExpression", **{
        "expression": "max(5, round(a * 24)) + (5 - (max(5, round(a * 24)) % 17)) % 17",
        "values.a": 5})
    assert target["length"] == ["duration", 1]
    context_frames = context["context_length"]
    assert context_frames == 39
    # Independent use of the captured expression, not plan_continuation().
    calculated = eval(duration["inputs"]["expression"], {"__builtins__": {}},
                      {"a": Fraction(context_frames + new_frames, 24), "max": max, "round": round})
    assert calculated == raw_frames
    target["length"] = raw_frames

    # D7: full decode, checked trims, full prefix concatenation and normal mux.
    # Check every active streaming input before replacing this output subgraph.
    assert stream == _node("MiniMaxH3StreamLiveExtensionAVToVHS",
        video_vae=["video_vae", 0], audio_vae=["audio_compat", 0], start_mode=["start_mode", 0],
        source_frames=["source_crop", 0], source_audio=["source_audio", 0],
        extension_1=["sample", 0], active_extensions=1, input_count=6,
        context_frames=39, video_overlap_frames=39, source_fps=24, crop="disabled",
        filename_prefix="video/masked_av_extension", pix_fmt="yuv420p", crf=19,
        save_metadata=False, trim_to_audio=True, save_output=True)
    graph["decode_video"] = _node("VAEDecode", samples=stream_inputs["extension_1"], vae=stream_inputs["video_vae"])
    graph["decode_audio"] = _node("VAEDecodeAudio", samples=stream_inputs["extension_1"], vae=stream_inputs["audio_vae"])
    graph["prefix_decoded_size"] = _node("GetImageSize", image=["decode_video", 0])
    graph["prefix_picture_coverage"] = _node("ComfyMathExpression", **{
        "expression": f"{new_frames} / (a == {raw_frames})", "values.a": ["prefix_decoded_size", 2]})
    graph["prefix_generated_pictures"] = _node("ImageFromBatch", image=["decode_video", 0],
        batch_index=context_frames, length=["prefix_picture_coverage", 1])
    graph["prefix_audio_probe_buffer"] = _node("EmptyAudio", duration=1, sample_rate=32000, channels=2)
    graph["prefix_audio_probe_source"] = _node("AudioConcat", audio1=["decode_audio", 0],
        audio2=["prefix_audio_probe_buffer", 0], direction="after")
    required_samples = round(Fraction((context_frames + new_frames) * 32000, 24))
    graph["prefix_audio_coverage"] = _node("TrimAudioDuration", audio=["prefix_audio_probe_source", 0],
        start_index=(required_samples + 31999) / 32000, duration=1)
    graph["prefix_checked_audio"] = _node("AudioConcat", audio1=["decode_audio", 0],
        audio2=["prefix_audio_coverage", 0], direction="after")
    graph["prefix_generated_audio"] = _node("TrimAudioDuration", audio=["prefix_checked_audio", 0],
        start_index=context_frames / 24, duration=new_frames / 24)
    graph["prefix_assemble"] = _node("MiniMaxH3AssembleExtension",
        source_frames=["source", 0], source_audio=["source", 2], source_fps=stream_inputs["source_fps"],
        continuation_images=["prefix_generated_pictures", 0], continuation_audio=["prefix_generated_audio", 0],
        fps=stream_inputs["source_fps"], crop=stream_inputs["crop"])
    graph["output"] = _node("VHS_VideoCombine", images=["prefix_assemble", 0], audio=["prefix_assemble", 1],
        frame_rate=stream_inputs["source_fps"], loop_count=0, filename_prefix="h3_av/generated",
        format="video/h264-mp4", pingpong=False, trim_to_audio=False,
        **{key: stream_inputs[key] for key in ("pix_fmt", "crf", "save_metadata", "save_output")})
    return graph


@pytest.mark.parametrize("source_frames,new_frames,raw_frames,images,speaker", [
    (120, 24, 73, 1, False),
    (39, 24, 73, 2, False),
    (120, 72, 124, 3, True),
])
def test_port_matches_captured_active_path_only_with_documented_differences(
    source_frames, new_frames, raw_frames, images, speaker,
):
    text = DIFFERENCES.read_text()
    assert re.findall(r"^### (D[1-7]):", text, re.MULTILINE) == [f"D{i}" for i in range(1, 8)]
    assert CAPTURE_SHA256 in text
    captured = _active_capture()
    inputs = generation_inputs_from_bindings(
        references=[f"reference_{i}" for i in range(images)],
        video_references=[{"binding": "speaker", "audio": True, "frame_load_cap": 48}] if speaker else [],
        prompt=captured["target"]["inputs"]["prompt"], frames=source_frames + new_frames,
        canvas_size=(512, 288), model=captured["model"]["inputs"]["unet_name"],
        steps=captured["schedule"]["inputs"]["steps"], seed=captured["noise"]["inputs"]["noise_seed"],
    )
    inputs = replace(inputs, placed=(
        {"occurrence": "prefix", "id": "prefix", "modality": "video", "stream": "video",
         "interval": [0, source_frames], "source_offset": 0, "input_binding": "source_video",
         "frame_count": source_frames},
        {"occurrence": "prefix", "id": "prefix", "modality": "video", "stream": "audio",
         "interval": [0, source_frames * 2000], "source_offset": 0},
    ))
    workflow = build_prefix_continuation_workflow(inputs)
    bindings = {"source_video": "source.mkv", **{f"reference_{i}": f"reference_{i}.png" for i in range(images)}}
    if speaker:
        bindings["speaker"] = "speaker.mkv"
    api = workflow.compile("api", run_inputs=bindings)
    actual = _rename(api, _ported_names(api))
    expected = _expected_port(captured, source_frames=source_frames, new_frames=new_frames,
                              raw_frames=raw_frames, images=images, speaker=speaker)
    assert actual == expected
    assert [row["tag"] for row in inputs.conditioning] == [
        *[f"<Picture {i + 1}>" for i in range(images)], *(["<Video 1>"] if speaker else [])]
    if speaker:
        assert inputs.conditioning[-1]["input_binding"]["soundtrack"]["tag"] == "<Audio 1>"
    assert workflow.metadata["prefix_context"]["delivered_frames"] == source_frames + new_frames
    assert workflow.metadata["prefix_context"]["discarded_capacity_frames"] == raw_frames - 39 - new_frames
    assert len(workflow.outputs) == 1
    assert workflow.outputs[0].expected_cardinality == "one"

    # Negative controls: the allowlist cannot hide changed weights, settings,
    # seeds, edge slots, context feather, output policy or an extra node.
    for ident, field, changed in (
        ("model", "unet_name", "different.safetensors"),
        ("turbo_lora", "strength_model", 0.5),
        ("schedule", "steps", 9),
        ("noise", "noise_seed", 123456790),
        ("sample", "latent_image", ["target", 1]),
        ("target", "vae", ["audio_vae", 0]),
        ("context", "audio_feather_ticks", 0),
        ("output", "trim_to_audio", True),
    ):
        mutated = deepcopy(actual)
        mutated[ident]["inputs"][field] = changed
        with pytest.raises(AssertionError):
            assert mutated == expected
    with pytest.raises(AssertionError):
        assert {**actual, "unexpected": _node("PreviewAny", source=["sample", 0])} == expected

from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path

import jsonschema
import pytest
import yaml
from PIL import Image

from astrid.packs.h3_av.shared.stages import _authoritative_source_asset_id
from astrid.packs.h3_av.shared.compile import CompilationError, compile_preparation
from astrid.packs.h3_av.shared import compose as compose_module
from astrid.packs.h3_av.shared.compose import (
    CompositionError,
    _sample_digest,
    _validate_candidate_coverage,
    compose_candidate,
)
from astrid.packs.h3_av.shared.generation import generation_timing
from astrid.packs.h3_av.shared.prepare import prepare_request
from astrid.packs.h3_av.shared.request import normalize_request
from astrid.packs.h3_av.shared.verify import VerificationError, verify_candidate

PACK = Path(__file__).resolve().parents[3] / "astrid/packs/h3_av"


def _case(branch: str) -> dict[str, object]:
    if branch == "source_free":
        media = [{"id": "look", "asset": "look.png", "role": "reference", "modality": "image"}]
    elif branch == "audio_only":
        media = [{"id": "voice", "asset": "voice.wav", "role": "timeline", "modality": "audio", "at": {"frame": 0}, "edit": [{"stream": "audio", "during": [0, 1]}]}]
    elif branch == "extension_context":
        media = [{"id": "source", "asset": "source.mp4", "role": "timeline", "modality": "video", "at": {"frame": 0}, "range": [0, 2]}]
    else:
        media = [
            {"id": "source", "asset": "source.mp4", "role": "timeline", "modality": "video", "at": {"frame": 0}, "range": [0, 5], "edit": [{"stream": "video", "during": [1, 2], "mask": {"full_frame": True}}]},
        ]
    return {"version": 2, "prompt": f"Exercise {branch}.", "duration": 5, "continuation": branch == "extension_context", "media": media, "settings": {}}


def _av(path: Path, *, frames: int, color: str, frequency: int) -> None:
    subprocess.run(
        [
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", f"color=c={color}:s=1024x576:r=24",
            "-f", "lavfi", "-i", f"sine=frequency={frequency}:sample_rate=48000",
            "-frames:v", str(frames), "-t", str(frames / 24),
            "-c:v", "ffv1", "-c:a", "pcm_s16le", str(path),
        ],
        check=True,
        capture_output=True,
        text=True,
    )


@pytest.mark.integration
def test_native_v2_schema_profile_and_supported_branch_bindings(tmp_path: Path) -> None:
    from vibecomfy.cli_loader import load_workflow_any
    schema = json.loads((PACK / "schemas/request.v2.json").read_text(encoding="utf-8"))
    profile = yaml.safe_load((PACK / "profiles/native-v2.yaml").read_text(encoding="utf-8"))
    assert schema["properties"]["version"] == {"const": 2}
    assert profile["fps"] == 24
    assert profile["sample_rate"] == 48000
    paths = {}
    for name in ("look.png", "voice.wav", "source.mp4"):
        path = tmp_path / name
        if name.endswith(".png"):
            Image.new("RGB", (16, 16), color=(32, 64, 128)).save(path)
        else:
            path.write_bytes(name.encode("utf-8"))
        paths[name] = str(path)
    for branch in ("source_free", "audio_only", "extension_context", "source_backed_v2v"):
        raw = _case(branch)
        jsonschema.validate(raw, schema)
        request = normalize_request(raw)
        assert request.value["continuation"] is (branch == "extension_context")
        assert [(item["role"], item["modality"]) for item in request.value["media"]] == [
            (item["role"], item["modality"]) for item in raw["media"]
        ]
        prepared = prepare_request(request, asset_map=paths)
        assert set(prepared["mask_schedule"]["video"]) >= {
            "generated_intervals", "protected_intervals"
        }
        assert set(prepared["mask_schedule"]["audio"]) >= {
            "generated_intervals", "protected_intervals"
        }
        if branch == "audio_only":
            with pytest.raises(CompilationError, match=r"media timeline audio requires a paired video input; supply a video timeline or remove the audio placement\."):
                compile_preparation(prepared, out_dir=tmp_path / branch)
            continue
        compiled = compile_preparation(prepared, out_dir=tmp_path / branch)
        assert compiled["profile"] == "h3_av.native.v2"
        assert compiled["request_digest"] == prepared["request_digest"]
        assert compiled["capabilities"]["output_contract"] == "muxed_av_full_timeline"
        workflow_path = Path(compiled["workflow"]["workflow.py"]["path"])
        workflow = load_workflow_any(str(workflow_path))
        assert set(compiled["workflow_inputs"]).issubset(workflow.inputs)
        api = workflow.compile("api", run_inputs=compiled["workflow_inputs"])
        assert isinstance(api, dict) and api
        assert workflow.validate().ok


@pytest.mark.parametrize("modality", ["video", "audio"])
def test_native_v2_rational_duration_and_inference_use_exact_media_clock(modality: str) -> None:
    media = [{
        "id": "source",
        "asset": f"source.{'mp4' if modality == 'video' else 'wav'}",
        "role": "timeline",
        "modality": modality,
        "at": {"frame": 0},
        "range": [0, "1/3"],
    }]
    explicit = normalize_request({
        "version": 2,
        "prompt": "Use an exact one-third second source range.",
        "duration": "1/3",
        "media": media,
        "settings": {},
    })
    inferred = normalize_request({
        "version": 2,
        "prompt": "Infer an exact one-third second source duration.",
        "media": media,
        "settings": {},
    })

    assert explicit.value["duration"] == pytest.approx(1 / 3)
    assert inferred.value["duration"] == pytest.approx(1 / 3)


@pytest.mark.parametrize(
    ("fps", "frames", "message"),
    [
        (23.0, 23, "must be 24 fps"),
        (24.0, 23, "does not match requested frame coverage"),
    ],
)
def test_source_backed_v2_requires_native_fps_and_exact_frames(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    fps: float,
    frames: int,
    message: str,
) -> None:
    monkeypatch.setattr(
        compose_module,
        "_video_coverage",
        lambda _path: {"fps": fps, "frames": frames, "duration": frames / fps},
    )
    monkeypatch.setattr(
        compose_module,
        "_audio_coverage",
        lambda _path: {"duration": 1.0, "sample_rate": 48_000},
    )
    preparation = {
        "request": {"version": 2, "media": [{"asset": "source", "role": "timeline", "modality": "video"}]},
        "mask_schedule": {"duration": 1.0},
    }

    with pytest.raises(CompositionError, match=message):
        _validate_candidate_coverage(preparation=preparation, candidate=tmp_path / "candidate.mkv")


def test_source_backed_v2_accepts_exact_native_video_coverage(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(
        compose_module,
        "_video_coverage",
        lambda _path: {"fps": 24.0, "frames": 24, "duration": 1.0},
    )
    monkeypatch.setattr(
        compose_module,
        "_audio_coverage",
        lambda _path: {"duration": 1.0, "sample_rate": 48_000},
    )
    preparation = {
        "request": {"version": 2, "media": [{"asset": "source", "role": "timeline", "modality": "video"}]},
        "mask_schedule": {"duration": 1.0},
    }

    coverage = _validate_candidate_coverage(
        preparation=preparation, candidate=tmp_path / "candidate.mkv"
    )

    assert coverage["video"]["frames"] == 24
    assert coverage["requested_duration"] == 1.0


@pytest.mark.ffmpeg
def test_regional_video_mask_restores_and_verifies_pixels_outside_edit_area(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source.mkv"
    generated = tmp_path / "generated.mkv"
    mask = tmp_path / "mask.png"
    subprocess.run(
        [
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", "testsrc2=size=1024x576:rate=24",
            "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000",
            "-frames:v", "24", "-t", "1", "-c:v", "ffv1", "-pix_fmt", "yuv420p",
            "-c:a", "pcm_s16le", str(source),
        ],
        check=True,
        capture_output=True,
    )
    _av(generated, frames=24, color="red", frequency=880)
    mask_image = Image.new("L", (1024, 576), color=0)
    # Odd boundaries cross 4:2:0 chroma blocks; nonuniform source pixels
    # prove the lossless full-resolution output preserves the RGB complement.
    for y in range(11, 35):
        for x in range(17, 47):
            mask_image.putpixel((x, y), 255)
    mask_image.save(mask)
    request = normalize_request({
        "version": 2, "prompt": "Edit only the white half of the mask.", "duration": 1,
        "media": [{"asset": "source.mkv", "role": "timeline", "modality": "video",
                   "at": {"frame": 0}, "range": [0, 1],
                   "edit": [{"stream": "video", "during": [0, 0.5],
                             "mask": {"asset": "mask.png"}}]}],
    })
    preparation = prepare_request(
        request,
        asset_map={"source.mkv": str(source), "mask.png": str(mask)},
    )

    composition = compose_candidate(
        preparation=preparation,
        generated=generated,
        source=source,
        out_dir=tmp_path / "composition",
    )
    verification = verify_candidate(
        preparation=preparation,
        composition=composition,
        source=source,
    )

    assert composition["composition"]["video_segments"][0]["mask_asset"] == "mask.png"
    assert verification["preservation"]["status"] == "protected_sample_evidence"
    evidence = verification["preservation"]["spatial_complement"][0]
    assert evidence["frame_count"] == 12
    assert evidence["protected_pixel_count_per_frame"] == 1024 * 576 - 30 * 24
    assert evidence["max_abs_channel_difference"] == 0
    assert verification["preservation"]["status"] == "protected_sample_evidence"

    tampered = tmp_path / "tampered.mkv"
    subprocess.run(
        [
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
            "-i", composition["candidate"]["path"],
            "-map", "0:v:0", "-map", "0:a:0",
            "-vf", "drawbox=x=0:y=0:w=2:h=2:color=white:t=fill:enable='lt(n,12)'",
            "-c:v", "ffv1", "-pix_fmt", "gbrp", "-c:a", "pcm_s16le", str(tampered),
        ],
        check=True,
        capture_output=True,
    )
    composition["candidate"].update({
        "path": str(tampered),
        "sha256": hashlib.sha256(tampered.read_bytes()).hexdigest(),
        "size": tampered.stat().st_size,
    })
    with pytest.raises(VerificationError) as tamper_error:
        verify_candidate(preparation=preparation, composition=composition, source=source)
    assert str(tamper_error.value) == "occurrence-1: published RGB differs from its prepared occurrence at frame 0"


@pytest.mark.ffmpeg
def test_masked_composition_keeps_temporal_yuv420p_witnesses_exact(tmp_path: Path) -> None:
    source = tmp_path / "source-yuv420p.mkv"
    generated = tmp_path / "generated-yuv420p.mkv"
    mask = tmp_path / "mask.png"
    _av(source, frames=48, color="blue", frequency=440)
    _av(generated, frames=48, color="red", frequency=880)
    mask_image = Image.new("L", (1024, 576), color=0)
    for y in range(576):
        for x in range(512):
            mask_image.putpixel((x, y), 255)
    mask_image.save(mask)
    request = normalize_request({
        "version": 2,
        "prompt": "Edit only the white half of the final second.",
        "duration": 2,
        "media": [{
            "id": "source",
            "asset": "source.mkv",
            "role": "timeline",
            "modality": "video",
            "at": {"frame": 0},
            "range": [0, 2],
            "edit": [
                {"stream": "video", "during": [1, 2], "mask": {"asset": "mask.png"}},
                {"stream": "audio", "during": [1, 2]},
            ],
        }],
        "settings": {},
    })
    preparation = prepare_request(
        request,
        asset_map={"source.mkv": str(source), "mask.png": str(mask)},
    )

    composition = compose_candidate(
        preparation=preparation,
        generated=generated,
        source=source,
        out_dir=tmp_path / "composition",
    )
    verification = verify_candidate(
        preparation=preparation,
        composition=composition,
        source=source,
    )

    assert preparation["mask_schedule"]["video"]["protected_intervals"] == [[0.0, 1.0]]
    temporal = verification["preservation"]["video"]
    assert temporal == [[0.0, 1.0]]
    assert verification["preservation"]["status"] == "protected_sample_evidence"


@pytest.mark.ffmpeg
@pytest.mark.integration
def test_canonical_v2_source_free_reaches_real_compose_and_verify_boundary(
    tmp_path: Path,
) -> None:
    import vibecomfy  # noqa: F401  (a sibling checkout; compile loads it lazily)
    reference = tmp_path / "look.png"
    Image.new("RGB", (16, 16), color=(32, 64, 128)).save(reference)
    request = normalize_request(
        {
            "version": 2,
            "prompt": "Animate <Picture 1> with synchronized sound.",
            "duration": 1,
            "media": [
                {
                    "id": "look",
                    "asset": "look.png",
                    "role": "reference",
                    "modality": "image",
                }
            ],
            "settings": {},
        }
    )
    assert _authoritative_source_asset_id(request) is None
    preparation = prepare_request(request, asset_map={"look.png": str(reference)})
    schedule = preparation["mask_schedule"]
    assert schedule["video"]["generated_intervals"] == [[0.0, 1.0]]
    assert schedule["audio"]["generated_intervals"] == [[0.0, 1.0]]
    assert schedule["video"]["protected_intervals"] == []
    assert schedule["audio"]["protected_intervals"] == []
    compilation = compile_preparation(preparation, out_dir=tmp_path / "compiled")
    assert compilation["capabilities"]["references"] == 1

    generated = tmp_path / "generated.mkv"
    timing = generation_timing(1)
    _av(generated, frames=timing["raw_frames"], color="red", frequency=880)
    composition = compose_candidate(
        preparation=preparation,
        generated=generated,
        out_dir=tmp_path / "composition",
    )
    verification = verify_candidate(
        preparation=preparation,
        composition=composition,
    )

    assert composition["source"] is None
    assert composition["coverage"]["candidate"]["video"]["frames"] == 24
    assert verification["preservation"]["status"] == "no_protected_permissions"


@pytest.mark.ffmpeg
def test_v2_source_backed_extension_preserves_prefix_through_composition(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source.mkv"
    generated = tmp_path / "generated.mkv"
    _av(source, frames=40, color="blue", frequency=440)
    request = normalize_request(
        {
            "version": 2,
            "prompt": "Continue the source for one second.",
            "duration": "8/3",
            "continuation": True,
            "media": [
                {
                    "id": "source",
                    "asset": "source.mkv",
                    "role": "timeline",
                    "modality": "video",
                    "at": {"frame": 0},
                    "range": [0, "5/3"],
                }
            ],
            "settings": {},
        }
    )
    assert _authoritative_source_asset_id(request) == "source.mkv"
    preparation = prepare_request(request, asset_map={"source.mkv": str(source)})
    schedule = preparation["mask_schedule"]
    assert schedule["video"]["protected_intervals"] == [[0.0, 5 / 3]]
    assert schedule["audio"]["protected_intervals"] == [[0.0, 5 / 3]]
    assert schedule["video"]["generated_intervals"] == [[5 / 3, 8 / 3]]
    assert schedule["audio"]["generated_intervals"] == [[5 / 3, 8 / 3]]
    compilation = compile_preparation(preparation, out_dir=tmp_path / "compiled")
    _av(
        generated,
        frames=compilation["continuation_timing"]["expected_graph_output_frames"],
        color="red",
        frequency=880,
    )

    composition = compose_candidate(
        preparation=preparation,
        generated=generated,
        source=source,
        out_dir=tmp_path / "composition",
    )
    verification = verify_candidate(
        preparation=preparation,
        composition=composition,
        source=source,
    )

    assert composition["coverage"]["candidate"]["video"]["frames"] == 64
    assert verification["preservation"]["status"] == "protected_sample_evidence"


@pytest.mark.ffmpeg
def test_v2_full_timeline_audio_composes_with_independent_video_permissions(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source.mkv"
    generated = tmp_path / "generated.mkv"
    _av(source, frames=40, color="blue", frequency=440)
    request = normalize_request(
        {
            "version": 2,
            "prompt": "Regenerate the soundtrack while extending the picture.",
            "duration": "8/3",
            "continuation": True,
            "media": [
                {
                    "id": "source",
                    "asset": "source.mkv",
                    "role": "timeline",
                    "modality": "video",
                    "at": {"frame": 0},
                    "range": [0, "5/3"],
                    "edit": [
                        {"stream": "audio", "during": [0, "8/3"]}
                    ],
                }
            ],
            "settings": {},
        }
    )
    preparation = prepare_request(request, asset_map={"source.mkv": str(source)})
    schedule = preparation["mask_schedule"]
    assert schedule["video"]["protected_intervals"] == [[0.0, 5 / 3]]
    assert schedule["video"]["generated_intervals"] == [[5 / 3, 8 / 3]]
    assert schedule["audio"]["protected_intervals"] == []
    assert schedule["audio"]["generated_intervals"] == [[0.0, 8 / 3]]

    compilation = compile_preparation(preparation, out_dir=tmp_path / "compiled")
    _av(
        generated,
        frames=compilation["continuation_timing"]["expected_graph_output_frames"],
        color="red",
        frequency=880,
    )
    composition = compose_candidate(
        preparation=preparation,
        generated=generated,
        source=source,
        out_dir=tmp_path / "composition",
    )
    verification = verify_candidate(
        preparation=preparation,
        composition=composition,
        source=source,
    )

    assert composition["coverage"]["candidate"]["video"]["frames"] == 64
    assert composition["changed_permissions"] == {
        "video": [[5 / 3, 8 / 3]],
        "audio": [[0.0, 8 / 3]],
    }
    assert verification["preservation"]["status"] == "protected_sample_evidence"
    candidate = Path(composition["candidate"]["path"])
    source_prefix, prefix_frames = _sample_digest(source, "video", 0, 1)
    candidate_prefix, candidate_frames = _sample_digest(candidate, "video", 0, 1)
    assert prefix_frames == candidate_frames == 24
    assert candidate_prefix == source_prefix




@pytest.mark.integration
def test_v2_audio_only_fails_before_graph_composition_on_actual_video_port(
    tmp_path: Path,
) -> None:
    from vibecomfy.cli_loader import load_workflow_any
    audio = tmp_path / "voice.wav"
    audio.write_bytes(b"bounded-audio-fixture")
    request = normalize_request(_case("audio_only"))
    preparation = prepare_request(request, asset_map={"voice.wav": str(audio)})
    assert _authoritative_source_asset_id(request) is None
    assert preparation["mask_schedule"]["video"]["generated_intervals"] == [[0.0, 5.0]]
    assert preparation["mask_schedule"]["video"]["protected_intervals"] == []
    assert preparation["mask_schedule"]["audio"]["protected_intervals"] == [[1.0, 5.0]]

    workflow = load_workflow_any(
        str(PACK / "workflows/native_h3_continuation/workflow.py")
    )
    assert workflow.inputs["source_video"].media_semantics == "video"
    api = workflow.compile("api", run_inputs={"source_video": "source.mp4"})
    loader = next(node for node in api.values() if node["class_type"] == "VHS_LoadVideoFFmpeg")
    assert loader["inputs"]["video"] == "source.mp4"
    with pytest.raises(
        CompilationError,
        match=r"media timeline audio requires a paired video input; supply a video timeline or remove the audio placement\.",
    ):
        compile_preparation(preparation, out_dir=tmp_path / "compiled")


def test_parent_v1_source_free_generation_and_reference_capacity_are_retained() -> None:
    for count in (1, 4, 9):
        request = {
            "version": 1,
            "operation": "generate",
            "source": None,
            "output": {"duration": 5},
            "content": {"prompt": "Parent v1 generation."},
            "changes": {"video": [], "audio": []},
            "references": [{"asset": f"ref-{index}.png", "purpose": "appearance"} for index in range(count)],
            "overrides": {},
        }
        from astrid.packs.h3_av.shared.request import H3RequestError
        with pytest.raises(H3RequestError) as caught:
            normalize_request(request)
        assert str(caught.value) == "Request version 1 is no longer supported; rewrite it as request v2."
        normalized = normalize_request({
            "version": 2, "prompt": "Generation.", "duration": 5,
            "media": [{"asset": f"ref-{index}.png", "role": "reference", "modality": "image"}
                      for index in range(count)],
        })
        assert len(normalized.value["media"]) == count
        assert _authoritative_source_asset_id(normalized) is None


@pytest.mark.integration
def test_native_v2_source_free_reference_capacity_uses_declared_ports(tmp_path: Path) -> None:
    from vibecomfy.cli_loader import load_workflow_any
    paths = {}
    for index in range(9):
        path = tmp_path / f"ref-{index}.png"
        Image.new("RGB", (16, 16), color=(index, 32, 64)).save(path)
        paths[f"ref-{index}.png"] = str(path)
    for count in (1, 4, 9):
        raw = {
            "version": 2,
            "prompt": f"Source-free v2 with {count} references.",
            "duration": 5,
            "media": [
                {"id": f"ref-{index}", "asset": f"ref-{index}.png", "role": "reference", "modality": "image"}
                for index in range(count)
            ],
            "settings": {},
        }
        request = normalize_request(raw)
        compiled = compile_preparation(
            prepare_request(request, asset_map=paths),
            out_dir=tmp_path / f"source-free-{count}",
        )
        workflow = load_workflow_any(compiled["workflow"]["workflow.py"]["path"])
        assert compiled["capabilities"]["references"] == count
        assert set(compiled["workflow_inputs"]).issubset(workflow.inputs)
        assert workflow.validate().ok
        workflow.compile("api", run_inputs=compiled["workflow_inputs"])


def test_v1_edit_continue_and_separate_av_semantics_remain_in_the_parent_contract() -> None:
    edit_document = {
        "version": 1,
        "operation": "edit",
        "source": {"asset": "source.mp4", "range": [0, 4]},
        "output": {"duration": 4},
        "content": {"prompt": "Edit the source."},
        "changes": {"video": [{"during": [1, 2], "area": {"full_frame": True}, "action": "generate"}], "audio": [{"during": [1, 2], "action": "generate"}]},
        "references": [],
        "overrides": {},
    }
    continuation_document = {
        "version": 1,
        "operation": "continue",
        "source": {"asset": "source.mp4", "range": [0, 4]},
        "output": {"duration": 8},
        "content": {"prompt": "Continue the source."},
        "changes": {"video": [{"during": [4, 8], "area": {"full_frame": True}, "action": "generate"}], "audio": [{"during": [4, 8], "action": "generate"}]},
        "references": [],
        "overrides": {},
    }
    from astrid.packs.h3_av.shared.request import H3RequestError
    for document in (edit_document, continuation_document):
        with pytest.raises(H3RequestError) as caught:
            normalize_request(document)
        assert str(caught.value) == "Request version 1 is no longer supported; rewrite it as request v2."
    edit = normalize_request({
        "version": 2, "prompt": "Edit the source.", "duration": 4,
        "media": [{"asset": "source.mp4", "role": "timeline", "modality": "video",
                   "at": {"frame": 0}, "range": [0, 4], "edit": [
                       {"stream": "video", "during": [1, 2], "mask": {"full_frame": True}},
                       {"stream": "audio", "during": [1, 2]},
                   ]}],
    })
    continuation = normalize_request({
        "version": 2, "prompt": "Continue the source.", "duration": 8, "continuation": True,
        "media": [{"asset": "source.mp4", "role": "timeline", "modality": "video",
                   "at": {"frame": 0}, "range": [0, 4]}],
    })
    assert [(grant["stream"], grant["during"]) for grant in edit.value["media"][0]["edit"]] == [("video", [1, 2]), ("audio", [1, 2])]
    assert continuation.value["continuation"] is True
    assert _authoritative_source_asset_id(edit) == "source.mp4"
    assert _authoritative_source_asset_id(continuation) == "source.mp4"


@pytest.mark.ffmpeg
def test_timeline_still_public_plan_and_build(tmp_path, capsys):
    from astrid.packs.h3_av.cli import main
    from astrid.packs.h3_av.shared.spec import canonical_spec, normalize_spec
    from astrid.packs.h3_av.shared.stages import compile_stages

    still = tmp_path / "still.png"
    Image.new("RGB", (1024, 576), (17, 93, 201)).save(still)
    raw = {"version": 2, "duration": 1, "prompt": "Animate", "media": [
        {"asset": "still", "role": "timeline", "modality": "image", "at": {"frame": 0}}]}
    request = normalize_request(raw, asset_modalities={"still": "image"})
    spec = normalize_spec(canonical_spec(request), asset_modalities={"still": "image"})
    assert spec.source.modality == "image"
    request_path, map_path = tmp_path / "request.json", tmp_path / "assets.json"
    request_path.write_text(json.dumps(raw))
    map_path.write_text(json.dumps({"still": str(still)}))
    assert main(["plan", "--spec", str(request_path), "--asset-map", str(map_path), "--out", str(tmp_path / "plan")]) == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["runtime_submission"] == "eligible"
    assert plan["pass_count"] == 1
    _, preparation, compilation = compile_stages(request, {"still": str(still)}, tmp_path / "build")
    assert preparation["status"] == "prepared"
    assert compilation["status"] == "compiled"
    source = tmp_path / "build" / "compile" / "prepared-still-source.mkv"
    assert source.is_file()
    _, _, repeated = compile_stages(request, {"still": str(still)}, tmp_path / "build-again")
    repeated_source = tmp_path / "build-again" / "compile" / "prepared-still-source.mkv"
    assert source.read_bytes() == repeated_source.read_bytes()
    assert compilation["compilation_digest"] == repeated["compilation_digest"]


def test_timeline_still_public_boundaries_reject_split_and_controls(tmp_path, capsys):
    from dataclasses import replace
    from astrid.packs.h3_av.cli import main
    from astrid.packs.h3_av.shared.spec import canonical_spec, normalize_spec, sampling_request_document
    from astrid.packs.h3_av.shared.request import H3RequestError

    raw = {"version": 2, "duration": 1, "prompt": "Animate", "media": [
        {"asset": "still", "role": "timeline", "modality": "image", "at": {"frame": 0}}]}
    request = normalize_request(raw)
    spec = canonical_spec(request)
    with pytest.raises(H3RequestError, match="atomic"):
        sampling_request_document(request, 0)
    with pytest.raises(H3RequestError, match="joint implicit"):
        normalize_spec(replace(spec, ops=spec.ops[:1]))
    for field, value in (("hard", True), ("edit", [{"stream": "video", "during": [0, 1]}])):
        changed = json.loads(json.dumps(raw))
        changed["media"][0][field] = value
        with pytest.raises(H3RequestError, match="explicit edits, anchors or continuation"):
            canonical_spec(normalize_request(changed))
    still, request_path, map_path = (tmp_path / name for name in ("still.png", "request.json", "assets.json"))
    Image.new("RGB", (64, 64), (17, 93, 201)).save(still)
    map_path.write_text(json.dumps({"still": str(still)}))
    raw["output"] = {"size": [64, 64]}
    for frame, held in ((1, [1, 5]), (23, [22, 24])):
        raw["media"][0]["at"] = {"frame": frame}
        request_path.write_text(json.dumps(raw))
        assert main(["plan", "--spec", str(request_path), "--asset-map", str(map_path), "--out", str(tmp_path / "plan")]) == 0
        plan = json.loads(capsys.readouterr().out)
        assert plan["runtime_submission"] == "eligible"
        assert plan["resolved_job_view"]["stills"][0]["delivered_hold"] == held
        assert plan["resolved_job_view"]["stills"][0]["requested_frame"] == frame
    raw["media"][0]["at"] = {"frame": 24}
    request_path.write_text(json.dumps(raw))
    assert main(["plan", "--spec", str(request_path), "--asset-map", str(map_path), "--out", str(tmp_path / "outside")]) != 0
    captured = capsys.readouterr()
    assert "delivered canvas" in captured.out + captured.err
    assert not (tmp_path / "outside" / "plan.json").exists()


def test_candidate_coverage_helper_accepts_synthetic_preparation_without_media(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(compose_module, "_video_coverage", lambda _: {
        "fps": 24.0, "frames": 24, "duration": 1.0,
    })
    monkeypatch.setattr(compose_module, "_audio_coverage", lambda _: {
        "duration": 1.0, "sample_rate": 48_000,
    })
    coverage = _validate_candidate_coverage(
        preparation={"request": {"version": 2, "media": [{"asset": "source", "role": "timeline", "modality": "video"}]},
                     "mask_schedule": {"duration": 1.0}},
        candidate=tmp_path / "synthetic.mkv",
    )
    assert coverage["status"] == "covered"
    assert coverage["requested_duration"] == 1.0


@pytest.mark.ffmpeg
def test_continuation_compose_rejects_missing_generated_dimensions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "source.mkv"
    generated = tmp_path / "generated.mkv"
    _av(source, frames=48, color="blue", frequency=440)
    # Plan 59's source guard (c518417a10) requires a valid 39-frame prefix.
    request = normalize_request({
        "version": 2, "prompt": "Continue the source.", "duration": 2,
        "continuation": True,
        "media": [{"id": "source", "asset": "source.mkv", "role": "timeline",
                   "modality": "video", "at": {"frame": 0}, "range": [0, 1.625]}],
    })
    preparation = prepare_request(request, asset_map={"source.mkv": str(source)})
    timing = compose_module._continuation_timing(preparation)
    _av(generated, frames=timing.expected_graph_output_frames, color="red", frequency=880)
    original_probe = compose_module._probe

    def without_generated_dimensions(path):
        probe = original_probe(path)
        if probe and Path(path) == generated:
            for stream in probe.get("streams", []):
                stream.pop("width", None)
                stream.pop("height", None)
        return probe

    monkeypatch.setattr(compose_module, "_probe", without_generated_dimensions)
    with pytest.raises(CompositionError, match="generated video has no usable decoded dimensions"):
        compose_candidate(preparation=preparation, generated=generated, source=source,
                          out_dir=tmp_path / "composition")


@pytest.mark.ffmpeg
@pytest.mark.parametrize("frames", [5, 7])
def test_occurrence_delivery_uses_each_trim_and_exact_stereo_clock(
    tmp_path: Path, frames: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both directions of 40 Hz rounding leave exact owners untouched."""
    import wave
    from array import array

    source = tmp_path / "source.mkv"
    voice = tmp_path / "stereo.wav"
    samples = array("h", [0]) * (24000 * 2)
    for origin in (2000, 14000):
        for relative, left, right in ((0, -30000, 12001), (1, 0, -27003),
                                      (17, 31001, 0), (1999, -7001, 22003)):
            samples[(origin + relative) * 2] = left
            samples[(origin + relative) * 2 + 1] = right
    with wave.open(str(voice), "wb") as wav:
        wav.setnchannels(2)
        wav.setsampwidth(2)
        wav.setframerate(48000)
        wav.writeframes(samples.tobytes())
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                    "testsrc=size=1024x576:rate=24", "-i", str(voice), "-frames:v", "12",
                    "-c:v", "ffv1", "-pix_fmt", "gbrp", "-c:a", "pcm_s16le", str(source)], check=True)
    generated = tmp_path / "generated.mkv"
    tick_samples = round(frames * 2000 / 1200) * 1200
    generated_pcm = tmp_path / "generated.wav"
    with wave.open(str(generated_pcm), "wb") as wav:
        wav.setnchannels(2)
        wav.setsampwidth(2)
        wav.setframerate(48000)
        wav.writeframes(bytes(tick_samples * 4))
    video_only = tmp_path / "generated-video.mkv"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                    "color=c=black:s=1024x576:r=24", "-frames:v", str(frames),
                    "-c:v", "ffv1", "-pix_fmt", "gbrp", str(video_only)], check=True)
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(video_only), "-i", str(generated_pcm),
                    "-map", "0:v:0", "-map", "1:a:0", "-c:v", "copy",
                    "-c:a", "pcm_s16le", str(generated)], check=True)
    request = normalize_request({"version": 2, "prompt": "Paste each occurrence.",
        "duration": f"{frames}/24", "media": [
            {"id": "first", "asset": "clip", "role": "timeline", "modality": "video",
             "at": {"frame": 0}, "range": [{"frame": 1}, {"frame": 2}]},
            {"id": "second", "asset": "clip", "role": "timeline", "modality": "video",
             "at": {"frame": 3}, "range": [{"frame": 7}, {"frame": 8}]},
        ]})
    prepared = prepare_request(request, asset_map={"clip": str(source)})
    from astrid.packs.h3_av.shared.prepare import PreparationError
    overlapping = normalize_request({"version": 2, "prompt": "Conflicting owners.", "duration": f"{frames}/24", "media": [
        {"id": name, "asset": "clip", "role": "timeline", "modality": "video",
         "at": {"frame": 0}, "range": [{"frame": 1}, {"frame": 2}]} for name in ("first", "second")]})
    with pytest.raises(PreparationError, match="first.*second|second.*first"):
        prepare_request(overlapping, asset_map={"clip": str(source)})
    result = compose_candidate(preparation=prepared, generated=generated, source=source,
                               out_dir=tmp_path / "composed")
    verified = verify_candidate(preparation=prepared, composition=result, source=source)
    assert verified["preservation"]["exact_delivery"]["status"] == "byte_identical"
    delivered, channels = compose_module._decode_exact_pcm(Path(result["candidate"]["path"]))
    original, _ = compose_module._decode_exact_pcm(source)
    assert channels == 2
    assert len(delivered) == frames * 2000 * 4
    assert delivered[:2000 * 4] == original[2000 * 4:4000 * 4]
    assert delivered[6000 * 4:8000 * 4] == original[14000 * 4:16000 * 4]
    def rgb(path):
        return subprocess.run(["ffmpeg", "-v", "error", "-i", str(path), "-vf",
                               "scale=1024:576:flags=lanczos,format=gbrp,format=rgb24",
                               "-an", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"], check=True, capture_output=True).stdout
    original_rgb, delivered_rgb = rgb(source), rgb(result["candidate"]["path"])
    frame_size = 1024 * 576 * 3
    assert delivered_rgb[:frame_size] == original_rgb[frame_size:2 * frame_size]
    assert delivered_rgb[3 * frame_size:4 * frame_size] == original_rgb[7 * frame_size:8 * frame_size]
    evidence = result["preservation_evidence"]["exact_delivery"]
    assert evidence["status"] == "byte_identical"
    assert len({row["occurrence"] for row in evidence["occurrences"]}) == 2
    # A prior pass's output cannot replace the sealed source of kept content.
    single_request = normalize_request({"version": 2, "prompt": "Keep the bound occurrence.",
        "duration": f"{frames}/24", "media": [
            {"id": "kept", "asset": "clip", "role": "timeline", "modality": "video",
             "at": {"frame": 0}, "range": [{"frame": 1}, {"frame": 3}]}]})
    single_prepared = prepare_request(single_request, asset_map={"clip": str(source)})
    restored = compose_candidate(preparation=single_prepared, generated=generated, source=generated,
                                 out_dir=tmp_path / "restored")
    assert restored["source"]["sha256"] == hashlib.sha256(source.read_bytes()).hexdigest()
    restored_pcm, _ = compose_module._decode_exact_pcm(Path(restored["candidate"]["path"]))
    assert restored_pcm[:4000 * 4] == original[2000 * 4:6000 * 4]
    assert rgb(restored["candidate"]["path"])[:2 * frame_size] == original_rgb[frame_size:3 * frame_size]
    trimmed_request = normalize_request({"version": 2, "prompt": "Deliver only the selected trim.",
        "duration": "5/24", "media": [
            {"id": "trim", "asset": "clip", "role": "timeline", "modality": "video",
             "at": {"frame": 0}, "range": [{"frame": 1}, {"frame": 6}]}]})
    trimmed_prepared = prepare_request(trimmed_request, asset_map={"clip": str(source)})
    trimmed = compose_candidate(preparation=trimmed_prepared, generated=generated, source=source,
                                 out_dir=tmp_path / "trimmed")
    assert verify_candidate(preparation=trimmed_prepared, composition=trimmed,
                            source=source)["preservation"]["exact_delivery"]["status"] == "byte_identical"
    # Fully covered placements compare the selected bytes, not container hashes.
    contiguous_request = normalize_request({"version": 2, "prompt": "Keep adjacent occurrences.",
        "duration": f"{frames}/24", "media": [
            {"id": "first", "asset": "clip", "role": "timeline", "modality": "video",
             "at": {"frame": 0}, "range": [{"frame": 1}, {"frame": 3}]},
            {"id": "second", "asset": "clip", "role": "timeline", "modality": "video",
             "at": {"frame": 2}, "range": [{"frame": 7}, {"frame": 7 + frames - 2}]}]})
    contiguous_prepared = prepare_request(contiguous_request, asset_map={"clip": str(source)})
    contiguous = compose_candidate(preparation=contiguous_prepared, generated=generated, source=source,
                                   out_dir=tmp_path / "contiguous")
    assert verify_candidate(preparation=contiguous_prepared, composition=contiguous,
                            source=source)["preservation"]["exact_delivery"]["status"] == "byte_identical"
    if frames == 7:
        short_audio = tmp_path / "one-sample-short.wav"
        with wave.open(str(short_audio), "wb") as wav:
            wav.setnchannels(2)
            wav.setsampwidth(2)
            wav.setframerate(48000)
            wav.writeframes(original[:-4])
        short_source = tmp_path / "one-sample-short.mkv"
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(source), "-i", str(short_audio),
                        "-map", "0:v:0", "-map", "1:a:0", "-c:v", "copy", "-c:a", "pcm_s16le",
                        str(short_source)], check=True)
        short_pcm, short_channels = compose_module._decode_exact_pcm(short_source)
        assert short_channels == 2 and len(short_pcm) == 23999 * 4
        with pytest.raises(ValueError, match=r"second\.range\[1\].*measured end"):
            prepare_request(contiguous_request, asset_map={"clip": str(short_source)})
        # Exercise the decoded-PCM boundary independently of range measurement.
        # The physical short file above is rejected before this boundary; its
        # actual PCM must also fail if measurement had promised the final tick.
        assert short_pcm == original[:-4]
        real_decode = compose_module._decode_exact_pcm
        with monkeypatch.context() as patch:
            def short_at_preflight(path, **kwargs):
                if Path(path) == source:
                    return short_pcm, short_channels
                return real_decode(path, **kwargs)
            patch.setattr(compose_module, "_decode_exact_pcm", short_at_preflight)
            with pytest.raises(PreparationError, match=(
                r"source-owned audio rejected before submission: second .*"
                r"source audio does not cover kept samples"
            )):
                prepare_request(contiguous_request, asset_map={"clip": str(source)})
    # An off-by-one shift in either channel is not a similarity claim.
    corrupted = tmp_path / "shifted.wav"
    shifted = bytearray(delivered)
    shifted[2:4] = delivered[6:8]
    with wave.open(str(corrupted), "wb") as wav:
        wav.setnchannels(2)
        wav.setsampwidth(2)
        wav.setframerate(48000)
        wav.writeframes(shifted)
    tampered = tmp_path / "tampered.mkv"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", result["candidate"]["path"],
                    "-i", str(corrupted), "-map", "0:v:0", "-map", "1:a:0", "-c:v", "copy",
                    "-c:a", "pcm_s16le", str(tampered)], check=True)
    with pytest.raises(CompositionError, match="published PCM differs"):
        compose_module._verify_occurrence_delivery(prepared, tampered)
    tampered_composition = {**result, "coverage": {**result["coverage"], "candidate":
                            compose_module._validate_candidate_coverage(preparation=prepared, candidate=tampered)},
                            "candidate": {"path": str(tampered),
                            "sha256": hashlib.sha256(tampered.read_bytes()).hexdigest(),
                            "size": tampered.stat().st_size}}
    with pytest.raises(VerificationError, match="published PCM differs"):
        verify_candidate(preparation=prepared, composition=tampered_composition, source=source)


@pytest.mark.ffmpeg
def test_generated_only_clock_delivers_exact_pcm_count(tmp_path: Path) -> None:
    import copy
    import wave

    request = normalize_request({"version": 2, "prompt": "Generate a short clip.",
                                 "duration": "5/24", "media": []})
    prepared = prepare_request(request)
    timing = generation_timing(5 / 24)
    generated = tmp_path / "generated.mkv"
    _av(generated, frames=timing["raw_frames"], color="blue", frequency=440)
    composed = compose_candidate(preparation=prepared, generated=generated, out_dir=tmp_path / "out")
    pcm, channels = compose_module._decode_exact_pcm(Path(composed["candidate"]["path"]))
    assert len(pcm) == 10000 * channels * 2
    assert composed["coverage"]["candidate"]["video"]["frames"] == 5
    claims = composed["preservation_evidence"]["exact_delivery"]
    assert claims["status"] == "decoded_delivery_claims_match"
    assert claims["owner_bytes_compared"] is False and claims["occurrences"] == []
    assert claims["video"]["decoded_rgb_bytes"] == 5 * 1024 * 576 * 3
    assert verify_candidate(preparation=prepared, composition=composed)["status"] == "verified"

    for count in (9999, 10001):
        audio = tmp_path / f"{count}.wav"
        changed_pcm = pcm[:count * channels * 2] if count < 10000 else pcm + bytes(channels * 2)
        with wave.open(str(audio), "wb") as wav:
            wav.setnchannels(channels)
            wav.setsampwidth(2)
            wav.setframerate(48000)
            wav.writeframes(changed_pcm)
        published = tmp_path / f"{count}.mkv"
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", composed["candidate"]["path"],
                        "-i", str(audio), "-map", "0:v:0", "-map", "1:a:0", "-c:v", "copy",
                        "-c:a", "pcm_s16le", str(published)], check=True)
        changed = copy.deepcopy(composed)
        changed["candidate"] = {"path": str(published), "sha256": hashlib.sha256(published.read_bytes()).hexdigest(),
                                "size": published.stat().st_size}
        changed["coverage"]["candidate"] = compose_module._validate_candidate_coverage(
            preparation=prepared, candidate=published)
        with pytest.raises(VerificationError, match="published PCM count differs"):
            verify_candidate(preparation=prepared, composition=changed)

    missing = copy.deepcopy(composed)
    del missing["preservation_evidence"]["exact_delivery"]
    with pytest.raises(VerificationError, match="exact delivery does not match"):
        verify_candidate(preparation=prepared, composition=missing)
    for stream, field, wrong in (("audio", "samples", 9999), ("audio", "rate", 44100),
                                  ("audio", "layout", "invalid"), ("audio", "channels", channels + 1),
                                  ("video", "frames", 4), ("video", "fps", 30),
                                  ("video", "conversion", "format=yuv420p")):
        changed = copy.deepcopy(composed)
        changed["preservation_evidence"]["exact_delivery"][stream][field] = wrong
        with pytest.raises(VerificationError, match="exact delivery does not match"):
            verify_candidate(preparation=prepared, composition=changed)


@pytest.mark.ffmpeg
def test_untouched_native_rate_audio_refuses_nonintegral_sample_endpoints(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from astrid.packs.h3_av.shared.prepare import PreparationError

    import wave
    from array import array

    source = tmp_path / "native-44100.mkv"
    video = tmp_path / "native-video.mkv"
    audio = tmp_path / "native-audio.wav"
    with wave.open(str(audio), "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(44100)
        wav.writeframes(array("h", ((index * 37) % 30001 - 15000 for index in range(14700))).tobytes())
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                    "color=c=blue:s=1024x576:r=24", "-frames:v", "8", "-c:v", "ffv1", str(video)], check=True)
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(video), "-i", str(audio),
                    "-map", "0:v:0", "-map", "1:a:0", "-c:v", "copy", "-c:a", "pcm_s16le", str(source)], check=True)

    def request(frames, start):
        return normalize_request({"version": 2, "duration": f"{frames}/24", "prompt": "Keep native audio.",
            "media": [{"id": "source", "asset": "source", "role": "timeline", "modality": "video",
                       "at": {"frame": 0}, "range": [{"frame": start}, {"frame": start + frames}]}]})

    source_pcm, _ = compose_module._decode_exact_pcm(source, sample_rate=44100)
    for start in (0, 2):
        whole_prepared = prepare_request(request(6, start), asset_map={"source": str(source)})
        kept = compose_candidate(preparation=whole_prepared, generated=source, source=source,
                                 out_dir=tmp_path / f"integral-{start}")
        native = kept["preservation_evidence"]["exact_delivery"]["audio"]
        assert native["rate"] == 44100 and native["samples"] == 11025
        delivered, _ = compose_module._decode_exact_pcm(Path(kept["candidate"]["path"]), sample_rate=44100)
        first = start * 44100 // 24
        assert delivered == source_pcm[first * 2:(first + 11025) * 2]
        assert verify_candidate(preparation=whole_prepared, composition=kept, source=source)["status"] == "verified"
    import copy

    for forged_digest in (None, "0" * 64):
        forged = copy.deepcopy(whole_prepared)
        binding = next(row for row in forged["occurrence_bindings"] if row["occurrence"] == "occurrence-1")
        binding["prepared_sha256"] = forged_digest
        with pytest.raises(CompositionError, match="prepared occurrence digest mismatch"):
            compose_module._exact_delivery_audio_clock(forged, defer_unmeasured=True)
    provisional = copy.deepcopy(whole_prepared)
    opaque = tmp_path / "provisional-video.bin"
    opaque.touch()
    provisional["assets"][0]["path"] = str(opaque)
    provisional["assets"][0]["sha256"] = None
    provisional["occurrence_bindings"][0]["prepared_sha256"] = None
    assert compose_module._exact_delivery_audio_clock(provisional, defer_unmeasured=True) == (48000, 12000)
    with pytest.raises(CompositionError, match="prepared occurrence digest mismatch"):
        compose_module._exact_delivery_audio_clock(provisional)
    fractional_destination = request(5, 0)
    with pytest.raises(PreparationError, match=r"non-integral sample endpoints \(destination end\)"):
        prepare_request(fractional_destination, asset_map={"source": str(source)})
    with pytest.raises(PreparationError, match=r"non-integral sample endpoints \(source start\)"):
        prepare_request(request(6, 1), asset_map={"source": str(source)})

    # Simulate a saved preparation made before admission enforced this clock.
    # The unchanged defensive composition boundary must still reject it.
    with monkeypatch.context() as patch:
        patch.setattr(compose_module, "_exact_delivery_audio_clock", lambda *args, **kwargs: (48000, 10000))
        old_prepared = prepare_request(fractional_destination, asset_map={"source": str(source)})
    with pytest.raises(CompositionError, match="native-rate audio has non-integral sample endpoints"):
        compose_candidate(preparation=old_prepared, generated=source, source=source, out_dir=tmp_path / "old-preparation")


@pytest.mark.ffmpeg
def test_reference_character_labels_follow_effective_audio_and_video_ports(tmp_path):
    from vibecomfy.cli_loader import load_workflow_any
    from astrid.packs.h3_av.shared.generation import LIMITS
    from astrid.packs.h3_av.shared.stages import _sealed_plan

    paths = {name: tmp_path / name for name in ("left.wav", "right.wav", "video.mkv")}
    for name, frequency in (("left.wav", 440), ("right.wav", 660)):
        subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                        "-f", "lavfi", "-i", f"sine=frequency={frequency}:sample_rate=48000:duration=2",
                        "-c:a", "pcm_s16le", "-ac", "2", str(paths[name])],
                       check=True, capture_output=True)
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                    "-f", "lavfi", "-i", "color=c=blue:s=64x64:r=24:d=4",
                    "-f", "lavfi", "-i", "sine=frequency=880:sample_rate=48000:duration=4",
                    "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "pcm_s16le", "-ac", "2", str(paths["video.mkv"])],
                   check=True, capture_output=True)
    # Authored order and the order tags appear in the text both differ from
    # node order. Character names are deliberately absent from the prompt.
    prompt = "<Audio 3> replies to <Audio 2> after <Video 1> and <Audio 1>."
    request = normalize_request({
        "version": 2, "prompt": prompt, "duration": 5, "media": [
            {"asset": "left.wav", "role": "reference", "modality": "audio", "for": "left"},
            {"asset": "right.wav", "role": "reference", "modality": "audio", "for": "right"},
            {"asset": "video.mkv", "role": "reference", "modality": "video", "for": "narrator"},
        ], "settings": {},
    })
    prepared = prepare_request(request, asset_map={name: str(path) for name, path in paths.items()})
    compiled = compile_preparation(prepared, out_dir=tmp_path / "compiled")
    view = _sealed_plan(compiled, preparation=prepared)["resolved_job_view"]
    assert [(row["occurrence"], row["for"]) for row in view["job"]["conditioning"]] == [
        ("occurrence-1", "left"), ("occurrence-2", "right"), ("occurrence-3", "narrator"),
    ]
    assert [(row["tag"], row["occurrence"], row["modality"], row["soundtrack"], row["for"])
            for row in view["tag_bindings"]] == [
        ("<Video 1>", "occurrence-3", "video", False, "narrator"),
        ("<Audio 1>", "occurrence-3", "audio", True, "narrator"),
        ("<Audio 2>", "occurrence-1", "audio", False, "left"),
        ("<Audio 3>", "occurrence-2", "audio", False, "right"),
    ]
    assert view["character_binding"]["status"] == "soft"
    assert LIMITS["reference"]["params"]["for"]["status"] == "soft"
    assert view["prompt"] == compiled["workflow_inputs"]["prompt"] == prompt
    workflow = load_workflow_any(compiled["workflow"]["workflow.py"]["path"])
    api = workflow.compile("api", run_inputs=compiled["workflow_inputs"])
    target = next(row for row in api.values() if row["class_type"] == "MiniMaxH3ReferenceToVideo")
    assert target["inputs"]["prompt"] == prompt
    ports = [row["port"] for row in view["tag_bindings"]]
    assert target["inputs"][ports[1]] == [target["inputs"][ports[0]][0], 2]
    for index, port in enumerate(ports[2:]):
        upstream = api[target["inputs"][port][0]]
        assert upstream["class_type"] == "TrimAudioDuration"
        loader = api[upstream["inputs"]["audio"][0]]
        assert loader["inputs"]["audio"] == compiled["workflow_inputs"][f"audio_reference_{index}"]


@pytest.mark.parametrize("dry_run", [False, True])
def test_control_unavailable_public_refusal_precedes_build_and_claim(tmp_path, monkeypatch, capsys, dry_run):
    from astrid.core.generation import cli, entries, preflight, settings
    from astrid.core.generation.preflight import GenerationReadinessError
    from astrid.packs.h3_av.shared import generation, prepare
    from astrid.sdk import generation as sdk_generation

    monkeypatch.setattr(settings, "read", lambda *a, **k: settings.Snapshot({"defaults": {}}, 1, "runtime"))
    monkeypatch.setattr(preflight, "select_generation_target", lambda *a, **k: None)
    monkeypatch.setattr(preflight, "require_generation_target_readiness", lambda *a, **k: None)

    def forbidden(*args, **kwargs):
        pytest.fail("unavailable control reached prepare, assets, build or machine claim")

    monkeypatch.setattr(entries, "build_entry", forbidden)
    monkeypatch.setattr(prepare, "prepare_request", forbidden)
    monkeypatch.setattr(generation, "select_native_model_pins", forbidden)
    monkeypatch.setattr(sdk_generation, "_require_claimed_machine", forbidden)
    document = {"version": 2, "prompt": "Follow the pose video.", "duration": 5,
                "media": [{"asset": "pose.mp4", "role": "control", "modality": "video",
                           "range": [0, 5], "strength": 0.8, "phase": [0, 0.6],
                           "mask": {"asset": "mask.png"},
                           "params": {"type": "pose", "source": "source.mp4"}}],
                "settings": {}}
    jsonschema.validate(document, json.loads((PACK / "schemas/request.v2.json").read_text()))
    request_path = tmp_path / "control-request.json"
    request_path.write_text(json.dumps(document))
    with pytest.raises(GenerationReadinessError) as caught:
        sdk_generation.GenerationFacade().video(
            entry="h3", placement="local", request=str(request_path), dry_run=dry_run)
    for text in ("media[0].role control is unavailable", "supported control types: none",
                 generation.LIMITS["control"]["reason"], generation.LIMITS["control"]["source_ref"]):
        assert text in str(caught.value)
    inputs = tmp_path / "inputs.json"
    inputs.write_text(json.dumps({"request": str(request_path)}))
    args = ["video", "--entry", "h3", "--placement", "local", "--inputs-json", str(inputs), "--json"]
    if dry_run:
        args.append("--dry-run")
    assert cli.main(args) == 2
    output = capsys.readouterr().out
    assert "media[0].role control is unavailable" in output
    assert generation.LIMITS["control"]["reason"] in output
    assert not list(tmp_path.rglob("managed-assets.zip"))


def test_native_v2_guide_schema_does_not_change_timeline_ownership(tmp_path):
    schema = json.loads((PACK / "schemas/request.v2.json").read_text())
    raw = {"version": 2, "prompt": "A scene.", "duration": 1, "settings": {}, "media": [
        {"asset": "still", "role": "timeline", "modality": "image", "at": {"frame": 0}, "hard": False},
        {"asset": "guide", "role": "guide", "modality": "image", "at": 0},
    ]}
    jsonschema.validate(raw, schema)
    still, guide = tmp_path / "still.png", tmp_path / "guide.png"
    Image.new("RGB", (32, 32), "red").save(still)
    Image.new("RGB", (32, 32), "blue").save(guide)
    prepared = prepare_request(normalize_request(raw), asset_map={"still": str(still), "guide": str(guide)})
    job = prepared["job"]
    assert len(job["placed"]) == 1
    assert job["placed"][0]["occurrence"] == "occurrence-1"
    assert job["placed"][0]["interval"] == [0, 1]
    assert job["conditioning"] == []
    assert job["guides"][0]["occurrence"] == "occurrence-2"
    assert job["guides"][0]["status"] == "soft"
    assert prepared["mask_schedule"]["video"]["protected_intervals"] == [[0, 1 / 24]]
    from vibecomfy.cli_loader import load_workflow_any
    compiled = compile_preparation(prepared, out_dir=tmp_path / "compiled")
    graph = load_workflow_any(compiled["workflow"]["workflow.py"]["path"])
    api = graph.compile("api", run_inputs=compiled["workflow_inputs"])
    assert sum(row["class_type"] == "MiniMaxH3AddGuide" for row in api.values()) == 1
    assert any(row["class_type"] == "H3V2VGranularFractionalDenoise" for row in api.values())


def test_native_v2_timed_guides_refuse_collisions_and_edit_reference_alias(tmp_path):
    from astrid.packs.h3_av.shared.prepare import PreparationError
    from astrid.packs.h3_av.shared.request import H3RequestError
    image = tmp_path / "still.png"
    Image.new("RGB", (32, 32)).save(image)
    raw = {"version": 2, "prompt": "A scene.", "duration": 1, "media": [
        {"id": "first", "asset": "still", "role": "guide", "modality": "image", "at": 0},
        {"id": "second", "asset": "still", "role": "guide", "modality": "image", "at": {"frame": 0}},
    ]}
    with pytest.raises(PreparationError, match="first and second"):
        prepare_request(normalize_request(raw), asset_map={"still": str(image)})
    raw["media"][1] = {"asset": "video", "role": "timeline", "modality": "video", "at": 0,
                       "range": [0, 1], "edit": [{"stream": "video", "during": [0, 1], "guides": ["first"]}]}
    with pytest.raises(H3RequestError, match="timed guide, not a reference"):
        normalize_request(raw)


def test_native_v2_captured_continuation_with_timed_guide_refuses(tmp_path):
    source = tmp_path / "source.mkv"
    still = tmp_path / "still.png"
    _av(source, frames=48, color="blue", frequency=440)
    Image.new("RGB", (32, 32), "red").save(still)
    request = normalize_request({"version": 2, "prompt": "Continue.", "duration": 5,
                                 "continuation": True, "media": [
        {"asset": "source", "role": "timeline", "modality": "video", "at": 0, "range": [0, 2]},
        {"asset": "guide", "role": "guide", "modality": "image", "at": -1},
    ]})
    prepared = prepare_request(request, asset_map={"source": str(source), "guide": str(still)})
    with pytest.raises(CompilationError, match="timed guides with captured continuation are unavailable"):
        compile_preparation(prepared, out_dir=tmp_path / "compiled")
@pytest.mark.parametrize("hold", ["chunk", "frame"])
def test_cc8_stills_in_one_latent_chunk_refuse_both_occurrences(hold):
    from astrid.packs.h3_av.shared.prepare import PreparationError, _still_holds
    value = {"duration": 3, "media": [
        {"occurrence_id": name, "id": name, "asset": "same-image.png", "role": "timeline",
         "modality": "image", "at": {"frame": frame}, "resolved_at": {"value": frame}, "hold": hold}
        for name, frame in (("first-exact", 61), ("second-exact", 62))]}
    with pytest.raises(PreparationError, match=r"first-exact.*second-exact.*\[60,64\)"):
        _still_holds(value)


@pytest.mark.parametrize("frame", [-1, 63, 64])
def test_cc8_still_holds_refuse_resolved_frames_outside_delivery(frame):
    from fractions import Fraction

    from astrid.packs.h3_av.shared.prepare import PreparationError, _still_holds
    value = {"duration": Fraction(63, 24), "media": [
        {"occurrence_id": "last", "id": "last", "asset": "still.png", "role": "timeline",
         "modality": "image", "at": {"frame": frame}, "resolved_at": {"value": frame}}]}
    with pytest.raises(PreparationError, match=r"last.*delivered canvas \[0,63\)"):
        _still_holds(value)


def test_cc8_still_dry_run_reports_requested_sampled_and_delivered_time(tmp_path):
    from PIL import Image

    from astrid.packs.h3_av.shared.compile import compile_preparation
    from astrid.packs.h3_av.shared.prepare import prepare_request
    from astrid.packs.h3_av.shared.stages import _resolved_job_view
    still = tmp_path / "still.png"
    Image.new("RGB", (64, 64), (211, 37, 93)).save(still)
    raw = {"version": 2, "duration": 1, "prompt": "Animate", "output": {"size": [64, 64]},
           "media": [{"id": "opening", "asset": "still", "role": "timeline", "modality": "image", "at": {"frame": 0}}]}
    preparation = prepare_request(normalize_request(raw), asset_map={"still": str(still)})
    compilation = compile_preparation(preparation, out_dir=tmp_path / "compile")
    view = _resolved_job_view(preparation, compilation)
    row, = view["stills"]
    assert row["requested_at"] == {"frame": 0} and row["requested_frame"] == 0
    assert row["snapped_chunk"] == row["delivered_hold"] == row["frozen_chunk"] == [0, 1]
    assert row["occurrence"] == "occurrence-1" and row["source_offset"] == 0
    assert row["hold"] == "chunk"
    assert row["requested_frame_count"] == row["delivered_frame_count"] == 24
    assert row["sampled_frame_count"] == view["raw_sampled_frame_count"] == 39
    assert view["delivered_frame_count"] == 24
    assert view["delivered_ownership"]["audio_samples"] == {"protected": [], "generated": [[0, 48000]]}


@pytest.mark.parametrize("role,modality,hold", [
    ("timeline", "image", "all"), ("timeline", "image", None), ("timeline", "image", True),
    ("timeline", "image", 1), ("timeline", "image", []),
    ("timeline", "video", "chunk"), ("timeline", "audio", "frame"),
    ("reference", "image", "chunk"), ("guide", "image", "frame"),
])
def test_cc8_hold_schema_and_normalizer_refuse_wrong_values_or_media(role, modality, hold):
    from astrid.packs.h3_av.shared.request import H3RequestError

    raw = {"version": 2, "duration": 3, "prompt": "Animate", "settings": {}, "media": [
        {"asset": "asset", "role": role, "modality": modality, "at": {"frame": 61}, "hold": hold}]}
    schema = json.loads((PACK / "schemas/request.v2.json").read_text())
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(raw, schema)
    with pytest.raises(H3RequestError, match="hold"):
        normalize_request(raw)


def test_cc8_hold_schema_accepts_both_modes_and_default_stays_implicit():
    import copy

    raw = {"version": 2, "duration": 3, "prompt": "Animate", "settings": {}, "media": [
        {"asset": "still.png", "role": "timeline", "modality": "image", "at": {"frame": 61}}]}
    before = copy.deepcopy(raw)
    default = normalize_request(raw)
    assert raw == before
    assert "hold" not in default.value["media"][0]
    schema = json.loads((PACK / "schemas/request.v2.json").read_text())
    digests = {default.digest}
    for mode in ("chunk", "frame"):
        changed = copy.deepcopy(raw)
        changed["media"][0]["hold"] = mode
        jsonschema.validate(changed, schema)
        normalized = normalize_request(changed)
        assert normalized.value["media"][0]["hold"] == mode
        digests.add(normalized.digest)
    assert len(digests) == 3  # authored choices retain their distinct identities


@pytest.mark.parametrize("frame", [63, 64, -64])
def test_cc8_public_still_outside_delivery_refuses_before_artifacts(tmp_path, frame):
    from astrid.packs.h3_av.shared.prepare import PreparationError

    still = tmp_path / "still.png"
    Image.new("RGB", (64, 64), "red").save(still)
    raw = {"version": 2, "duration": "63/24", "prompt": "Animate", "output": {"size": [64, 64]},
           "media": [{"id": "outside", "asset": "still", "role": "timeline", "modality": "image", "at": {"frame": frame}}]}
    destination = tmp_path / "refused"
    with pytest.raises(PreparationError, match="past the measured end|delivered canvas"):
        prepare_request(normalize_request(raw), asset_map={"still": str(still)}, out_dir=destination)
    assert not destination.exists()


@pytest.mark.parametrize("mode,positions", [("chunk", [61, 62]), ("frame", [61, 62]), ("frame", [61, 61])])
def test_cc8_public_same_asset_collision_names_both_occurrences(tmp_path, mode, positions):
    from astrid.packs.h3_av.shared.prepare import PreparationError

    still = tmp_path / "still.png"
    Image.new("RGB", (64, 64), "red").save(still)
    raw = {"version": 2, "duration": 3, "prompt": "Animate", "output": {"size": [64, 64]},
           "media": [{"id": name, "asset": "same", "role": "timeline", "modality": "image",
                      "at": {"frame": frame}, "hold": mode}
                     for name, frame in zip(("first-exact", "second-exact"), positions)]}
    with pytest.raises(PreparationError, match=r"first-exact.*second-exact.*\[60,64\)"):
        prepare_request(normalize_request(raw), asset_map={"same": str(still)}, out_dir=tmp_path / "refused")
    assert not (tmp_path / "refused").exists()


@pytest.mark.parametrize("field,value", [("hard", True), ("latent_pin", True),
                                       ("edit", [{"stream": "video", "during": [0, 1]}]),
                                       ("continuation", True)])
def test_cc8_off_zero_still_retains_authored_control_refusals(tmp_path, field, value):
    from astrid.packs.h3_av.shared.prepare import PreparationError
    from astrid.packs.h3_av.shared.request import H3RequestError

    raw = {"version": 2, "duration": 3, "prompt": "Animate", "media": [
        {"asset": "still.png", "role": "timeline", "modality": "image", "at": {"frame": 61}}]}
    (raw if field == "continuation" else raw["media"][0])[field] = value
    with pytest.raises((H3RequestError, PreparationError), match="latent_pin|explicit edits, anchors or continuation"):
        prepare_request(normalize_request(raw), out_dir=tmp_path / "refused")
    assert not (tmp_path / "refused").exists()


@pytest.mark.parametrize("corruption", ["bytes", "position", "snapshot", "missing-hold", "requested-at", "hard"])
def test_cc8_public_compiler_preserves_binding_and_snapshot_checks(tmp_path, corruption):
    from astrid.packs.h3_av.shared.compile import compile_job
    from astrid.packs.h3_av.shared.prepare import PreparationError

    still = tmp_path / "still.png"
    Image.new("RGB", (64, 64), "red").save(still)
    raw = {"version": 2, "duration": "63/24", "prompt": "Animate", "output": {"size": [64, 64]},
           "media": [{"id": "still", "asset": "still", "role": "timeline", "modality": "image",
                      "at": {"frame": 61}, "hold": "frame"}]}
    prepared = prepare_request(normalize_request(raw), asset_map={"still": str(still)})
    if corruption == "bytes":
        still.write_bytes(b"changed")
    elif corruption == "position":
        prepared["occurrence_bindings"][0]["destination_frame"] = 60
    elif corruption == "snapshot":
        prepared["job"]["contribution_snapshot"]["digest"] = "sha256:" + "0" * 64
    elif corruption == "requested-at":
        prepared["job"]["placed"][0]["still"]["requested_at"] = {"frame": 60}
    elif corruption == "hard":
        prepared["job"]["placed"][0]["hard"] = True
    else:
        del prepared["job"]["placed"][0]["still"]
    with pytest.raises((CompilationError, PreparationError), match="changed|digest|position|missing required field|metadata differs|invalid exact-still owner"):
        compile_job(prepared["job"], {key: prepared[key] for key in ("assets", "occurrence_bindings", "request_digest")}, tmp_path / "refused")
    assert not (tmp_path / "refused").exists()


def test_cc8_cli_still_plan_is_native_but_execution_remains_unqualified(tmp_path, capsys):
    from astrid.packs.h3_av.cli import main

    still = tmp_path / "still.png"
    Image.new("RGB", (32, 32), (17, 93, 201)).save(still)
    raw = {"version": 2, "duration": "63/24", "prompt": "Animate", "output": {"size": [64, 64]}, "media": [
        {"asset": "still", "role": "timeline", "modality": "image", "at": {"frame": -1}, "hold": "frame"}]}
    request_path, map_path = tmp_path / "request.json", tmp_path / "assets.json"
    request_path.write_text(json.dumps(raw))
    map_path.write_text(json.dumps({"still": str(still)}))
    assert main(["plan", "--spec", str(request_path), "--asset-map", str(map_path), "--out", str(tmp_path / "plan")]) == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["runtime_submission"] == "eligible" and plan["pass_count"] == 1
    row, = plan["resolved_job_view"]["stills"]
    assert row["requested_at"] == {"frame": -1} and row["requested_frame"] == 62
    assert row["snapped_chunk"] == [60, 64] and row["delivered_hold"] == [62, 63]
    assert plan["timing"]["requested"]["frames"] == 63 and plan["timing"]["raw"]["frames"] == 73
    assert any("small jump" in warning["message"] for warning in plan["warnings"])
    assert main(["run", "--spec", str(request_path), "--asset-map", str(map_path), "--out", str(tmp_path / "run")]) != 0
    captured = capsys.readouterr()
    assert "capabilities unavailable" in captured.out + captured.err
    assert not (tmp_path / "run").exists()


@pytest.mark.parametrize("collision", [False, True])
def test_cc8_derived_frame_guide_keeps_authored_order_and_collision_rules(tmp_path, collision):
    from vibecomfy.cli_loader import load_workflow_any

    still = tmp_path / "still.png"
    Image.new("RGB", (64, 64), "red").save(still)
    raw = {"version": 2, "duration": 3, "prompt": "Animate", "output": {"size": [64, 64]}, "media": [
        {"id": "soft-first", "asset": "still", "role": "guide", "modality": "image", "at": {"frame": 61 if collision else 17}},
        {"id": "exact", "asset": "still", "role": "timeline", "modality": "image", "at": {"frame": 61}, "hold": "frame"}]}
    prepared = prepare_request(normalize_request(raw), asset_map={"still": str(still)})
    if collision:
        with pytest.raises(CompilationError, match="soft-first and exact.*guide frame 61"):
            compile_preparation(prepared, out_dir=tmp_path / "refused")
        return
    compiled = compile_preparation(prepared, out_dir=tmp_path / "compile")
    api = load_workflow_any(compiled["workflow"]["workflow.py"]["path"]).compile("api", run_inputs=compiled["workflow_inputs"])
    guides = [(key, row) for key, row in api.items() if row["class_type"] == "MiniMaxH3AddGuide"]
    assert [row["inputs"]["frame_idx"] for _, row in guides] == [17, 61]
    assert guides[1][1]["inputs"]["positive"][0] == guides[0][0]
    assert [row["occurrence"] for row in prepared["job"]["guides"]] == ["occurrence-1"]
    assert [row["occurrence"] for row in prepared["job"]["placed"]] == ["occurrence-2"]


def test_cc8_public_clip_overlap_names_both_exact_owners(tmp_path):
    from astrid.packs.h3_av.shared.prepare import PreparationError
    from tests.packs.h3_av.test_native_masked_edit import _cc8_public_media

    assets, _, generated, _, _ = _cc8_public_media(tmp_path, 73)
    assets["clip"] = str(generated)
    raw = {"version": 2, "duration": "63/24", "prompt": "Animate", "output": {"size": [64, 64]}, "media": [
        {"id": "clip-owner", "asset": "clip", "role": "timeline", "modality": "video", "at": {"frame": 10},
         "range": [{"frame": 7}, {"frame": 24}]},
        {"id": "still-owner", "asset": "image-0", "role": "timeline", "modality": "image", "at": {"frame": 11}}]}
    with pytest.raises(PreparationError, match="exact video owners clip-owner and still-owner overlap"):
        prepare_request(normalize_request(raw), asset_map=assets)

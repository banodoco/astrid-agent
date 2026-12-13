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
    return {"version": 2, "prompt": f"Exercise {branch}.", "duration": 5, "media": media, "settings": {}}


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


def _continuation_refusal_document(control: str, value: object) -> tuple[dict, str]:
    # CC-2.3 / RS1b: the explicit default strength must remain authored in the
    # sealed job; it must not become an omitted control during preparation.
    raw = {
        "version": 2, "prompt": "Continue", "duration": 2,
        "media": [{"id": "source", "asset": "source", "role": "timeline",
                   "modality": "video", "at": {"frame": 0}, "range": [0, 1.75]}],
    }
    if control == "turbo":
        raw["settings"] = {"turbo": {"enabled": value}}
        message = "source: prefix continuation requires source audio covering the complete prefix"
    else:
        raw["media"][0]["edit"] = [{"stream": "video" if control == "seed" else "audio",
                                   "during": [1.75, 2], control: value}]
        message = (
            "continuation=true does not support media[].edit[].strength or media[].edit[].seed; "
            "remove those controls or use separate jobs."
        )
    return raw, message


def _silent_continuation_source(path: Path, *, frames: int = 42) -> None:
    # A silent prefix must reach the ported audio check even with Turbo off.
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "color=c=blue:s=1024x576:r=24:d=2",
         "-frames:v", str(frames), "-an", "-c:v", "ffv1", str(path)],
        check=True, capture_output=True,
    )


@pytest.mark.ffmpeg
@pytest.mark.parametrize("control,value", [
    ("strength", 0.5), ("strength", 1), ("seed", 0), ("seed", 17), ("turbo", False),
])
def test_continuation_refusals_name_public_fields(tmp_path: Path, control: str, value: object) -> None:
    from astrid.packs.h3_av.shared.compile import compile_job
    from astrid.packs.h3_av.shared.request import H3RequestError

    source = tmp_path / "source.mkv"
    if control == "turbo":
        _silent_continuation_source(source)
    else:
        _av(source, frames=42, color="blue", frequency=440)
    raw, message = _continuation_refusal_document(control, value)
    with pytest.raises(H3RequestError) as retired:
        normalize_request({**raw, "continuation": True})
    assert str(retired.value) == "request contains unsupported field(s): continuation"
    preparation = prepare_request(normalize_request(raw), asset_map={"source": str(source)})
    if control == "turbo":
        _cc7d_assert_route(preparation, captured=False)
        assert preparation["request"]["settings"]["turbo"]["enabled"] is False
        assert not any(row["stream"] == "audio" for row in preparation["job"]["placed"])
    else:
        grant = preparation["job"]["grants"][0]
        assert grant[f"{control}_authored"] is True
        assert grant[control] == value
    bindings = {key: preparation[key] for key in ("assets", "occurrence_bindings", "request_digest")}
    with pytest.raises(CompilationError) as sealed:
        compile_job(preparation["job"], bindings, tmp_path / "sealed")
    assert str(sealed.value) == message
    with pytest.raises(CompilationError) as public:
        compile_preparation(preparation, out_dir=tmp_path / "public")
    assert str(public.value) == message
    assert all(name not in message.lower() for name in ("native-v2", "lanpaint", "spec-min"))
    if control == "turbo":
        assert not list((tmp_path / "sealed").rglob("*"))
        assert not list((tmp_path / "public").rglob("*"))
    if control == "strength" and value == 1:
        del raw["media"][0]["edit"][0]["strength"]
        ordinary = prepare_request(normalize_request(raw), asset_map={"source": str(source)})
        assert ordinary["job"]["grants"][0]["strength_authored"] is False
        assert ordinary["job"] != preparation["job"]
        ordinary_bindings = {key: ordinary[key] for key in bindings}
        result = compile_job(ordinary["job"], ordinary_bindings, tmp_path / "ordinary")
        assert result["status"] == "compiled"
        assert result["capabilities"]["source_binding"] == "source_video"


def test_compile_and_plan_refusal_literals_do_not_name_retired_routes() -> None:
    import ast

    # Search refusal text, including f-string fragments and table messages,
    # without treating workflow provenance, comments or function names as UI.
    forbidden = ("native-v2", "lanpaint", "spec-min", "extension_context", "source_backed_v2v")
    violations = []
    for filename in ("compile.py", "planner.py", "generation.py", "prepare.py", "compose.py"):
        source = PACK / "shared" / filename
        for node in ast.walk(ast.parse(source.read_text(encoding="utf-8"))):
            expressions = []
            if isinstance(node, ast.Raise) and isinstance(node.exc, ast.Call):
                expressions = node.exc.args[:1]
            elif isinstance(node, ast.Dict):
                expressions = [value for key, value in zip(node.keys, node.values)
                               if isinstance(key, ast.Constant) and key.value == "message"]
            for expression in expressions:
                text = " ".join(part.value for part in ast.walk(expression)
                                if isinstance(part, ast.Constant) and isinstance(part.value, str)).lower()
                if any(name in text for name in forbidden):
                    violations.append(f"{filename}:{node.lineno}: {text}")
    assert violations == []


@pytest.mark.integration
def test_native_v2_schema_profile_and_supported_branch_bindings(tmp_path: Path) -> None:
    from vibecomfy.cli_loader import load_workflow_any
    schema = json.loads((PACK / "schemas/request.v2.json").read_text(encoding="utf-8"))
    profile = yaml.safe_load((PACK / "profiles/native-v2.yaml").read_text(encoding="utf-8"))
    assert schema["properties"]["version"] == {"const": 2}
    assert "continuation" not in schema["properties"]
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
        assert "continuation" not in request.value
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

    with pytest.raises(CompilationError, match=r"source.edit\[0\].*two jobs"):
        compile_preparation(preparation, out_dir=tmp_path / "compiled")
    assert not list((tmp_path / "compiled").rglob("*"))


@pytest.mark.ffmpeg
def test_legacy_full_timeline_audio_standin_composes_with_independent_video_permissions(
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

    # Legacy compositor witness only; native public compilation refuses this grant.
    from astrid.packs.h3_av.shared.timing import plan_continuation
    legacy_timing = plan_continuation(source_end="5/3", output_duration="8/3")
    _av(
        generated,
        frames=legacy_timing.expected_graph_output_frames,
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
        "version": 2, "prompt": "Continue the source.", "duration": 8,
        "media": [{"asset": "source.mp4", "role": "timeline", "modality": "video",
                   "at": {"frame": 0}, "range": [0, 4]}],
    })
    assert [(grant["stream"], grant["during"]) for grant in edit.value["media"][0]["edit"]] == [("video", [1, 2]), ("audio", [1, 2])]
    assert "continuation" not in continuation.value
    assert [op.op for op in continuation.canonical.ops] == ["extend"]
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


@pytest.mark.parametrize("stream", ["video", "audio"])
@pytest.mark.parametrize("reason", ["missing_baseline", "overlap"])
def test_v2_mask_schedule_refusals_name_public_streams(stream: str, reason: str) -> None:
    from astrid.packs.h3_av.shared.masks import MaskScheduleError
    from astrid.packs.h3_av.shared.prepare import _v2_mask_schedule
    from astrid.packs.h3_av.shared.request import H3Request

    # Exercise the schedule's own refusal boundary with a normalized-shape
    # input; no media probe, source file, or compiler is involved.
    if reason == "missing_baseline":
        edits = [{"stream": stream, "action": "preserve", "during": [1, 2]}]
        source_end = 1
        expected = (
            f"{stream} preserve edit has no source {stream} coverage; "
            "keep it within the source interval or remove the preserve edit."
        )
    else:
        edits = [
            {"stream": stream, "action": "generate", "during": [0.5, 1.5]},
            {"stream": stream, "action": "preserve", "during": [0, 1]},
        ]
        source_end = 2
        expected = f"{stream} generate and preserve edits overlap; separate their intervals."
    if stream == "video":
        for edit in edits:
            edit["mask"] = {"full_frame": True}
    request = H3Request(value={
        "version": 2, "duration": 2, "profile": "h3_av.native.v2",
        "media": [{
            "role": "timeline", "modality": stream, "asset": "source",
            "occurrence_id": "occurrence-1", "resolved_at": {"value": 0},
            "range": [0, source_end], "edit": edits,
        }],
    }, digest="0" * 64)
    with pytest.raises(MaskScheduleError) as caught:
        _v2_mask_schedule(request)
    assert str(caught.value) == expected
    assert all(route not in str(caught.value).lower()
               for route in ("native-v2", "lanpaint", "spec-min"))


@pytest.mark.parametrize(("video_ranges", "expected"), [
    (
        [[0, 1.75], [0, 1.75]],
        "continuation=true requires exactly one video timeline; remove extra video timelines.",
    ),
    (
        [None],
        "continuation=true requires media[].range=[start, end] for its video timeline.",
    ),
])
def test_continuation_timing_refusals_name_public_media(
    video_ranges: list, expected: str,
) -> None:
    from astrid.packs.h3_av.shared.compose import _continuation_timing

    media = [{"role": "timeline", "modality": "video", **(
        {"range": rng} if rng is not None else {})} for rng in video_ranges]
    preparation = {
        "request": {"version": 2, "duration": 2, "media": media},
        # A placed prefix selects the timing check independently of the malformed media.
        "job": {
            "placed": [{"stream": "video", "modality": "video", "source_offset": 0, "interval": [0, 42]}],
            "canvas": {"frames": 48},
            "grants": [],
        },
        "mask_schedule": {"duration": 2},
    }
    with pytest.raises(CompositionError) as caught:
        _continuation_timing(preparation)
    assert str(caught.value) == expected
    assert all(route not in str(caught.value).lower()
               for route in ("native-v2", "lanpaint", "spec-min"))


@pytest.mark.parametrize(("fps", "duration", "frames", "expected"), [
    (
        23.0, 1.0, 23,
        "video timeline candidate must be 24 fps; provide a 24 fps candidate.",
    ),
    (
        24.0, 1.01, 24,
        "video timeline duration is not representable on the 24 fps frame grid; "
        "use a whole-frame duration.",
    ),
    (
        24.0, 1.0, 23,
        "video timeline candidate does not match requested frame coverage: "
        "observed 23, expected 24",
    ),
])
def test_video_timeline_coverage_refusals_name_public_frames(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
    fps: float, duration: float, frames: int, expected: str,
) -> None:
    monkeypatch.setattr(compose_module, "_video_coverage",
                        lambda _path: {"fps": fps, "frames": frames, "duration": frames / fps})
    monkeypatch.setattr(compose_module, "_audio_coverage",
                        lambda _path: {"duration": duration, "sample_rate": 48_000})
    preparation = {
        "request": {"version": 2, "media": [
            {"asset": "source", "role": "timeline", "modality": "video"}]},
        "mask_schedule": {"duration": duration},
    }
    with pytest.raises(CompositionError) as caught:
        _validate_candidate_coverage(preparation=preparation, candidate=tmp_path / "candidate.mkv")
    assert str(caught.value) == expected
    assert all(route not in str(caught.value).lower()
               for route in ("native-v2", "lanpaint", "spec-min"))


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
    """The native replacement maps valid guides and still refuses unmappable ones."""
    from vibecomfy.cli_loader import load_workflow_any
    source = tmp_path / "source.mkv"
    still = tmp_path / "still.png"
    _av(source, frames=48, color="blue", frequency=440)
    Image.new("RGB", (32, 32), "red").save(still)
    request = normalize_request({"version": 2, "prompt": "Continue.", "duration": 5,
                                 "media": [
        {"asset": "source", "role": "timeline", "modality": "video", "at": 0, "range": [0, 2]},
        {"id": "last-guide", "asset": "guide", "role": "guide", "modality": "image", "at": -1},
    ]})
    prepared = prepare_request(request, asset_map={"source": str(source), "guide": str(still)})
    compiled = compile_preparation(prepared, out_dir=tmp_path / "compiled")
    graph = load_workflow_any(compiled["workflow"]["workflow.py"]["path"]).compile("api", run_inputs=compiled["workflow_inputs"])
    assert graph["timed_guide_0"]["inputs"]["frame_idx"] == 110
    assert graph["timed_guide_0"]["inputs"]["latent"] == ["target", 1]
    assert graph["prefix_context"]["class_type"] == "MiniMaxH3ExistingVideoMaskedContext"
    invalid = {"version": 2, "prompt": "Continue.", "duration": 5, "media": [
        {"asset": "source", "role": "timeline", "modality": "video", "at": 0, "range": [0, 2]},
        {"id": "early-guide", "asset": "guide", "role": "guide", "modality": "image", "at": 0}]}
    invalid_prepared = prepare_request(normalize_request(invalid), asset_map={"source": str(source), "guide": str(still)})
    with pytest.raises(CompilationError, match="early-guide.*sampled segment"):
        compile_preparation(invalid_prepared, out_dir=tmp_path / "invalid")
    assert not list((tmp_path / "invalid").rglob("workflow.py"))


@pytest.mark.parametrize("frames", [5, 7])
def test_trimmed_occurrence_coverage_keeps_general_ownership_composition(tmp_path, monkeypatch, frames):
    """A source trim at timeline zero is not the native source-origin prefix."""
    from copy import deepcopy

    prepared = {
        "request": {"version": 2, "duration": frames / 24, "media": [
            {"role": "timeline", "modality": "video", "range": [1 / 24, 3 / 24]}]},
        "job": {"canvas": {"frames": frames}, "placed": [
            {"stream": "video", "modality": "video", "interval": [0, 2], "source_offset": 1}]},
        "mask_schedule": {}, "media": {"width": 32, "height": 32},
    }
    coverage = {"fps": 24, "frames": frames, "width": 32, "height": 32}
    monkeypatch.setattr(compose_module, "_video_coverage", lambda path: coverage)
    arguments = {"generated_video": tmp_path / "generated.mkv", "generated_audio": None}
    assert compose_module._validate_generated_coverage(preparation=prepared, **arguments) == {"video": coverage}

    # A true source-origin prefix still has to meet the 39-frame minimum.
    prefix = deepcopy(prepared)
    prefix["job"]["placed"][0]["source_offset"] = 0
    prefix["request"]["media"][0]["range"] = [0, 2 / 24]
    with pytest.raises(CompositionError, match="at least 39 source frames"):
        compose_module._validate_generated_coverage(preparation=prefix, **arguments)


def test_native_prefix_144_frame_standin_composes_exact_pixels_and_pcm(tmp_path):
    """Prepare/compile a public native job, then compose a contrasting stand-in."""
    from array import array
    import wave
    from astrid.packs.h3_av.shared.compose import _decode_exact_pcm, _decoded_rgb

    def av(path, count, colour, amplitude):
        pcm = array("h", [0]) * (count * 2000 * 2)
        for sample in range(count * 2000):
            pcm[2 * sample] = amplitude if sample % 13 else -amplitude
            pcm[2 * sample + 1] = -amplitude if sample % 17 else amplitude // 2
        audio = path.with_suffix(".wav")
        with wave.open(str(audio), "wb") as handle:
            handle.setnchannels(2)
            handle.setsampwidth(2)
            handle.setframerate(48000)
            handle.writeframes(pcm.tobytes())
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                        f"color=c={colour}:s=64x32:r=24", "-i", str(audio),
                        "-frames:v", str(count), "-c:v", "ffv1", "-pix_fmt", "gbrp",
                        "-c:a", "pcm_s16le", str(path)], check=True, capture_output=True)
        return pcm.tobytes()

    source, generated, candidate = [tmp_path / f"{name}.mkv" for name in ("source", "generated", "candidate")]
    original_pcm = av(source, 120, "blue", 17003)
    generated_pcm = av(generated, 144, "red", 8001)
    prepared = prepare_request(normalize_request({"version": 2, "prompt": "Continue.", "duration": 6,
        "output": {"size": [64, 32]}, "media": [{"id": "prefix", "asset": "source", "role": "timeline",
            "modality": "video", "at": 0, "range": [0, 5]}]}), asset_map={"source": str(source)})
    compiled = compile_preparation(prepared, out_dir=tmp_path / "compiled")
    assert compiled["continuation_timing"]["expected_graph_output_frames"] == 144
    composition = compose_candidate(preparation=prepared, source=source, generated=generated, out_dir=tmp_path / "composed")
    candidate = Path(composition["candidate"]["path"])
    original_rgb = b"".join(_decoded_rgb(source, first=0, count=120, width=64, height=32))
    prefix_rgb = b"".join(_decoded_rgb(candidate, first=0, count=120, width=64, height=32))
    assert len(prefix_rgb) == len(original_rgb) == 120 * 64 * 32 * 3
    assert prefix_rgb == original_rgb
    suffix_rgb = b"".join(_decoded_rgb(candidate, first=120, count=24, width=64, height=32))
    standin_suffix = b"".join(_decoded_rgb(generated, first=120, count=24, width=64, height=32))
    assert len(suffix_rgb) == len(standin_suffix) == 24 * 64 * 32 * 3
    assert suffix_rgb == standin_suffix
    assert suffix_rgb != original_rgb[:len(suffix_rgb)]
    delivered, channels = _decode_exact_pcm(candidate)
    boundary = 120 * 2000 * 4
    assert channels == 2 and len(delivered) == 144 * 2000 * 4
    assert delivered[:boundary] == original_pcm
    assert delivered[boundary:] == generated_pcm[boundary:]
    short_audio = tmp_path / "short-audio.wav"
    with wave.open(str(short_audio), "wb") as handle:
        handle.setnchannels(2)
        handle.setsampwidth(2)
        handle.setframerate(48000)
        handle.writeframes(generated_pcm[:-4])
    short = tmp_path / "short.mkv"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(generated), "-i", str(short_audio),
                    "-map", "0:v", "-map", "1:a", "-c:v", "copy", "-c:a", "pcm_s16le", str(short)],
                   check=True, capture_output=True)
    with pytest.raises(CompositionError, match="short; no PCM padding"):
        compose_candidate(preparation=prepared, source=source, generated=short, out_dir=tmp_path / "short-composition")


def _bridge_prepared_fixture(tmp_path, *, left=39, right=39, gap=63, offsets=(0, 0), repeated=False, right_audio=True):
    from tests.packs.h3_av.test_handle_build_compose import _bridge_media_fixture

    source_a, source_b = tmp_path / "a.mkv", tmp_path / "b.mkv"
    first_count = max(offsets[0] + left, offsets[1] + right) if repeated else offsets[0] + left
    _bridge_media_fixture(source_a, first_count, 7)
    if repeated:
        source_b = source_a
    else:
        _bridge_media_fixture(source_b, offsets[1] + right, 23, audio=right_audio)
    raw = {"version": 2, "prompt": "Bridge the exact owners.", "duration": f"{left + gap + right}/24",
           "output": {"size": [64, 32]}, "media": [
               {"id": "clip-A", "asset": "a", "role": "timeline", "modality": "video", "at": {"frame": 0},
                "range": [{"frame": offsets[0]}, {"frame": offsets[0] + left}]},
               {"id": "clip-B", "asset": "a" if repeated else "b", "role": "timeline", "modality": "video",
                "at": {"frame": left + gap}, "range": [{"frame": offsets[1]}, {"frame": offsets[1] + right}]},
           ]}
    assets = {"a": str(source_a), "b": str(source_b)}
    prepared = prepare_request(normalize_request(raw), asset_map=assets)
    return prepared, source_a, source_b, raw, assets


@pytest.mark.parametrize("left,right,gap,offsets,repeated", [(39, 39, 63, (0, 0), False),
    (39, 39, 12, (0, 0), False), (120, 90, 63, (17, 29), False), (120, 90, 63, (17, 157), True)])
def test_bridge_exact_complete_owner_pixels_pcm_and_generated_middle(tmp_path, left, right, gap, offsets, repeated):
    from tests.packs.h3_av.test_handle_build_compose import _bridge_media_fixture
    from astrid.packs.h3_av.shared.compose import _decode_exact_pcm, _decoded_rgb

    prepared, source_a, source_b, _, _ = _bridge_prepared_fixture(
        tmp_path, left=left, right=right, gap=gap, offsets=offsets, repeated=repeated)
    compiled = compile_preparation(prepared, out_dir=tmp_path / "compiled")
    assert compiled["capabilities"]["bridge_context"]["delivered_frames"] == left + gap + right
    assert compiled["capabilities"]["bridge_context"]["raw_frames"] == 78 + gap
    total = left + gap + right
    generated = tmp_path / "standin.mkv"
    _, generated_pcm = _bridge_media_fixture(generated, total, 101)
    schedule = prepared["mask_schedule"]
    assert schedule["video"]["protected_intervals"] == [[0, left / 24], [(left + gap) / 24, total / 24]]
    assert schedule["video"]["generated_intervals"] == [[left / 24, (left + gap) / 24]]
    assert schedule["audio"]["protected_intervals"] == schedule["video"]["protected_intervals"]
    assert schedule["audio"]["generated_intervals"] == schedule["video"]["generated_intervals"]
    composition = compose_candidate(preparation=prepared, source=source_a, generated=generated, out_dir=tmp_path / "composed")
    candidate = Path(composition["candidate"]["path"])
    rgb = lambda path, first, count: b"".join(_decoded_rgb(path, first=first, count=count, width=64, height=32))
    expected_a, expected_b = rgb(source_a, offsets[0], left), rgb(source_b, offsets[1], right)
    expected_gap = rgb(generated, left, gap)
    delivered = rgb(candidate, 0, total)
    assert len(delivered) == total * 64 * 32 * 3
    assert delivered == expected_a + expected_gap + expected_b
    assert expected_gap != expected_a[:len(expected_gap)]
    pcm_a, channels_a = _decode_exact_pcm(source_a)
    pcm_b, channels_b = _decode_exact_pcm(source_b)
    pcm, channels = _decode_exact_pcm(candidate)
    stride = 2000 * 4
    assert channels_a == channels_b == channels == 2
    expected_pcm = (pcm_a[offsets[0] * stride:(offsets[0] + left) * stride]
                    + generated_pcm[left * stride:(left + gap) * stride]
                    + pcm_b[offsets[1] * stride:(offsets[1] + right) * stride])
    assert len(pcm) == total * stride and pcm == expected_pcm
    evidence = composition["preservation_evidence"]["exact_delivery"]
    assert evidence["status"] == "byte_identical"
    assert len({row["occurrence"] for row in evidence["occurrences"]}) == 2
    verification = verify_candidate(preparation=prepared, composition=composition, source=source_a)
    assert verification["preservation"]["exact_delivery"]["status"] == "byte_identical"


def test_bridge_delivery_refuses_raw_only_video_and_one_missing_pcm_sample(tmp_path):
    from tests.packs.h3_av.test_handle_build_compose import _bridge_media_fixture

    prepared, source_a, _, _, _ = _bridge_prepared_fixture(tmp_path, left=120, right=90)
    raw = tmp_path / "raw-only.mkv"
    _bridge_media_fixture(raw, 141, 101)
    with pytest.raises(CompositionError, match="273 frames.*raw 141-frame"):
        compose_candidate(preparation=prepared, source=source_a, generated=raw, out_dir=tmp_path / "raw-refused")
    short = tmp_path / "one-sample-short.mkv"
    _bridge_media_fixture(short, 273, 101, missing_samples=1)
    with pytest.raises(CompositionError, match="bridge generated audio is short; no PCM padding"):
        compose_candidate(preparation=prepared, source=source_a, generated=short, out_dir=tmp_path / "short-refused")


@pytest.mark.parametrize("options,message", [({"left": 38}, "clip-A.*39 \\+ 51k"),
    ({"right": 38}, "clip-B.*39 \\+ 51k"),
    ({"gap": 13}, "13-frame gap.*5 \\+ 17k"), ({"right_audio": False}, "clip-B.*matching picture and PCM")])
def test_bridge_public_preparation_refusals_before_compilation(tmp_path, options, message):
    from astrid.packs.h3_av.shared.prepare import PreparationError
    from astrid.packs.h3_av.shared.request import H3RequestError

    with pytest.raises((PreparationError, H3RequestError), match=message):
        _bridge_prepared_fixture(tmp_path, **options)
    assert not list(tmp_path.rglob("workflow.py"))


def test_bridge_zero_middle_keeps_adjacent_ownership_but_refuses_native_bridge(tmp_path):
    from astrid.packs.h3_av.shared.generation import _bridge_context_plan, _is_bridge_job

    prepared, _, _, _, _ = _bridge_prepared_fixture(tmp_path, gap=0)
    job = prepared["job"]
    # Adjacent exact occurrences already compose without a generated segment.
    assert prepared["status"] == "prepared"
    assert not _is_bridge_job(job)
    with pytest.raises(ValueError, match="non-empty generated middle"):
        _bridge_context_plan(job["canvas"], job["placed"], job["grants"])


@pytest.mark.parametrize("owner,change", [("A", "missing"), ("B", "changed")])
def test_bridge_derived_baseline_requires_each_authenticated_occurrence(tmp_path, owner, change):
    from tests.packs.h3_av.test_handle_build_compose import _bridge_media_fixture

    prepared, source_a, source_b, _, _ = _bridge_prepared_fixture(tmp_path)
    compile_preparation(prepared, out_dir=tmp_path / "compiled")
    generated = tmp_path / "generated.mkv"
    _bridge_media_fixture(generated, 141, 101)
    source = source_a if owner == "A" else source_b
    if change == "missing":
        source.unlink()
    else:
        source.write_bytes(source.read_bytes() + b"changed")
    with pytest.raises(CompositionError, match=f"clip-{owner}: prepared occurrence digest mismatch"):
        compose_candidate(preparation=prepared, generated=generated, out_dir=tmp_path / "refused")


def _native_insert_exact_av(path, *, frames, marker):
    import numpy as np
    import wave

    pixels = np.fromfunction(lambda f, y, x, c: (f * 31 + y * 11 + x * 7 + c * 53 + marker) % 251,
                             (frames, 32, 64, 3), dtype=int).astype(np.uint8)
    samples = np.arange(frames * 2000, dtype=np.int64)
    pcm = np.stack(((samples * 17 + marker) % 60001 - 30000,
                    (samples * 31 + marker * 7) % 50001 - 25000), axis=1).astype("<i2").tobytes()
    audio = path.with_suffix(".wav")
    with wave.open(str(audio), "wb") as handle:
        handle.setnchannels(2)
        handle.setsampwidth(2)
        handle.setframerate(48000)
        handle.writeframes(pcm)
    video = path.with_name(path.stem + "-video.mkv")
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "rawvideo", "-pix_fmt", "rgb24",
                    "-s", "64x32", "-framerate", "24", "-i", "pipe:0", "-an", "-c:v", "ffv1",
                    "-pix_fmt", "gbrp", str(video)], input=pixels.tobytes(), check=True, capture_output=True)
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(video), "-i", str(audio),
                    "-map", "0:v", "-map", "1:a", "-c:v", "copy", "-c:a", "pcm_s16le", str(path)],
                   check=True, capture_output=True)
    return pcm


@pytest.mark.parametrize("count,offset,target,source_offset", [(39, 51, 141, 7), (90, 51, 192, 11), (39, 102, 158, 19)])
def test_native_insert_public_composition_delivers_every_pixel_and_stereo_sample(tmp_path, count, offset, target, source_offset):
    """The actual public graph precedes exact composition of contrasting AV."""
    import wave
    from vibecomfy.cli_loader import load_workflow_any
    from astrid.packs.h3_av.shared.prepare import schedule_from_job

    source, generated = tmp_path / "source.mkv", tmp_path / "generated.mkv"
    source_pcm = _native_insert_exact_av(source, frames=120, marker=19)
    raw_frames = generation_timing(target / 24)["raw_frames"]
    generated_pcm = _native_insert_exact_av(generated, frames=raw_frames, marker=137)
    request = normalize_request({"version": 2, "prompt": "Generate on both sides of the selected insert.",
        "duration": f"{target}/24", "output": {"size": [64, 32]}, "media": [
            {"id": "insert", "asset": "source", "role": "timeline", "modality": "video",
             "at": {"frame": offset}, "range": [{"frame": source_offset}, {"frame": source_offset + count}]}]})
    prepared = prepare_request(request, asset_map={"source": str(source)})
    compiled = compile_preparation(prepared, out_dir=tmp_path / "compiled")
    api = load_workflow_any(compiled["workflow"]["workflow.py"]["path"]).compile("api", run_inputs=compiled["workflow_inputs"])
    assert api["insert_context"]["inputs"]["insert_frame"] == offset
    assert api["insert_assemble"]["inputs"]["preserved_frames"] == ["insert_context", 3]
    assert compiled["capabilities"]["generation_timing"]["raw_frames"] == raw_frames
    schedule = schedule_from_job(prepared)
    for stream in ("video", "audio"):
        assert schedule[stream]["protected_intervals"] == [[offset / 24, (offset + count) / 24]]
        assert schedule[stream]["generated_intervals"] == [[0, offset / 24], [(offset + count) / 24, target / 24]]

    result = compose_candidate(preparation=prepared, source=source, generated=generated, out_dir=tmp_path / "composed")
    candidate = Path(result["candidate"]["path"])
    verified = verify_candidate(preparation=prepared, composition=result, source=source)
    assert verified["preservation"]["exact_delivery"]["status"] == "byte_identical"
    rgb = lambda path, first, count: b"".join(compose_module._decoded_rgb(path, first=first, count=count, width=64, height=32))
    expected_insert = rgb(source, source_offset, count)
    assert len(expected_insert) == count * 64 * 32 * 3
    assert rgb(candidate, offset, count) == expected_insert
    assert rgb(candidate, 0, offset) == rgb(generated, 0, offset)
    assert rgb(candidate, offset + count, target - offset - count) == rgb(generated, offset + count, target - offset - count)
    assert expected_insert != rgb(generated, offset, count)
    delivered, channels = compose_module._decode_exact_pcm(candidate)
    first, last = offset * 2000 * 4, (offset + count) * 2000 * 4
    source_first = source_offset * 2000 * 4
    assert channels == 2 and len(delivered) == target * 2000 * 4
    assert delivered[first:last] == source_pcm[source_first:source_first + count * 2000 * 4]
    assert delivered[:first] == generated_pcm[:first]
    assert delivered[last:] == generated_pcm[last:target * 2000 * 4]
    evidence = result["preservation_evidence"]["exact_delivery"]
    owners = {row["stream"]: row for row in evidence["occurrences"]}
    assert owners["video"]["destination"] == [offset, offset + count]
    assert owners["audio"]["destination"] == [offset * 2000, (offset + count) * 2000]
    assert owners["video"]["prepared_offset"] == source_offset
    assert owners["audio"]["prepared_offset"] == source_offset * 2000

    short_audio = tmp_path / "one-sample-short.wav"
    with wave.open(str(short_audio), "wb") as handle:
        handle.setnchannels(2)
        handle.setsampwidth(2)
        handle.setframerate(48000)
        handle.writeframes(generated_pcm[:target * 2000 * 4 - 4])
    short = tmp_path / "short.mkv"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(generated), "-i", str(short_audio),
                    "-map", "0:v", "-map", "1:a", "-c:v", "copy", "-c:a", "pcm_s16le", str(short)],
                   check=True, capture_output=True)
    with pytest.raises(CompositionError, match="insert generated audio is short; no PCM padding"):
        compose_candidate(preparation=prepared, source=source, generated=short, out_dir=tmp_path / "short-composition")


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


@pytest.mark.parametrize("flag", [None, True])
@pytest.mark.parametrize("source_range", ["seconds", "frames", "end", "omitted"])
def test_cc8_join_continuation_canvas_keeps_native_prefix(tmp_path, flag, source_range):
    """Reject the retired flag without narrowing the placement-derived canvas."""
    from copy import deepcopy

    from vibecomfy.cli_loader import load_workflow_any

    source = tmp_path / "prefix.mkv"
    subprocess.run([
        "ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "color=c=blue:s=64x32:r=24",
        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000", "-frames:v", "39",
        "-t", "1.625", "-c:v", "ffv1", "-c:a", "pcm_s16le", str(source),
    ], check=True, capture_output=True)
    placed = {"id": "prefix", "asset": "prefix", "role": "timeline",
              "modality": "video", "at": {"frame": 0}}
    ranges = {"seconds": [0, "39/24"], "frames": [{"frame": 0}, {"frame": 39}],
              "end": [0, "end"]}
    if source_range in ranges:
        placed["range"] = ranges[source_range]
    raw = {"version": 2, "prompt": "Continue the measured prefix.", "duration": "63/24",
           "output": {"size": [64, 32]}, "media": [placed]}
    if flag is not None:
        from astrid.packs.h3_av.shared.request import H3RequestError

        raw["continuation"] = flag
        flagged = deepcopy(raw)
        with pytest.raises(H3RequestError) as error:
            normalize_request(raw)
        assert str(error.value) == "request contains unsupported field(s): continuation"
        assert raw == flagged
        del raw["continuation"]
    before = deepcopy(raw)
    prepared = prepare_request(normalize_request(raw), asset_map={"prefix": str(source)})
    frozen = deepcopy({key: prepared[key] for key in ("job", "job_digest", "occurrence_bindings")})
    compiled = compile_preparation(prepared, out_dir=tmp_path / "compiled")
    api = load_workflow_any(compiled["workflow"]["workflow.py"]["path"]).compile(
        "api", run_inputs=compiled["workflow_inputs"])
    assert raw == before
    assert {key: prepared[key] for key in frozen} == frozen
    assert prepared["job"]["canvas"]["frames"] == 63
    assert "continuation" not in prepared["job"]
    assert compiled["continuation_timing"]["expected_graph_output_frames"] == 63
    assert api["target"]["inputs"]["width"] == api["99"]["inputs"]["custom_width"] == 64
    assert api["target"]["inputs"]["height"] == api["99"]["inputs"]["custom_height"] == 32
    assert api["prefix_context"]["inputs"]["insert_frame"] == 0
    assert api["prefix_context"]["inputs"]["latent"] == ["target", 1]
    assert compiled["contribution_snapshot_digest"] == prepared["job"]["contribution_snapshot"]["digest"]


@pytest.mark.parametrize("case", ["empty", "references", "whole-video", "offset-video"])
def test_cc8_join_continuation_flag_requires_legacy_canvas_without_prefix(case):
    """The retired flag is refused at either canvas; placement alone controls sizing."""
    from copy import deepcopy

    from astrid.packs.h3_av.shared.request import H3RequestError

    media = []
    if case == "references":
        media = [{"asset": "look.png", "role": "reference", "modality": "image"}]
    elif case in {"whole-video", "offset-video"}:
        media = [{"asset": "clip", "role": "timeline", "modality": "video",
                  "at": {"frame": 0 if case == "whole-video" else 51},
                  "range": [0, 5 if case == "whole-video" else 1]}]
    raw = {"version": 2, "prompt": "Keep the legacy flag contract.", "duration": 5,
           "media": media, "continuation": True, "output": {"size": [1056, 576]}}
    for flag in (True, False):
        raw["continuation"] = flag
        for size in ([1056, 576], [1024, 576]):
            raw["output"]["size"] = size
            before = deepcopy(raw)
            with pytest.raises(H3RequestError) as error:
                normalize_request(raw)
            assert str(error.value) == "request contains unsupported field(s): continuation"
            assert raw == before
    del raw["continuation"]
    raw["output"]["size"] = [1024, 576]
    assert normalize_request(raw).value["canvas"] == {"width": 1024, "height": 576}
    raw["output"]["size"] = [1056, 576]
    assert normalize_request(raw).value["canvas"] == {"width": 1056, "height": 576}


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
    if field == "continuation":
        with pytest.raises(H3RequestError) as error:
            prepare_request(normalize_request(raw), out_dir=tmp_path / "refused")
        assert type(error.value) is H3RequestError
        assert str(error.value) == "request contains unsupported field(s): continuation"
    else:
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


@pytest.mark.parametrize("hold", ["chunk", "frame"])
def test_cc8_join_still_canvas_keeps_timed_prompts_guides_and_snapshot(tmp_path, hold):
    """The joined dispatcher preserves exact owners and sealed soft guidance."""
    from copy import deepcopy

    from astrid.packs.h3_av.shared.stages import _resolved_job_view
    from tests.packs.h3_av.test_native_masked_edit import _cc8_public_media
    from vibecomfy.cli_loader import load_workflow_any

    assets, pixels, generated, standin, pcm = _cc8_public_media(tmp_path, 73)
    raw = {"version": 2, "duration": "63/24", "output": {"size": [64, 64]},
           "prompt": [{"during": [0, {"frame": 51}], "text": "Begin with <Picture 1>."},
                      {"during": [{"frame": 51}, "end"], "text": "Finish at the exact still."}],
           "media": [
               {"id": "opening", "asset": "image-0", "role": "timeline", "modality": "image", "at": 0},
               {"id": "soft-guide", "asset": "image-0", "role": "guide", "modality": "image", "at": {"frame": 17}},
               {"id": "closing", "asset": "image-1", "role": "timeline", "modality": "image",
                "at": {"frame": 61}, "hold": hold},
               {"id": "look", "asset": "image-1", "role": "reference", "modality": "image", "for": "actor"}]}
    request = normalize_request(raw)
    prepared = prepare_request(request, asset_map=assets, out_dir=tmp_path / "prepared")
    keys = ("intent", "intent_digest", "request", "request_digest", "job", "job_digest", "occurrence_bindings")
    frozen = deepcopy({key: prepared[key] for key in keys})
    compiled = compile_preparation(prepared, out_dir=tmp_path / "compiled")
    assert {key: prepared[key] for key in keys} == frozen
    assert prepared["intent_digest"] == request.digest
    assert compiled["request_digest"] == prepared["request_digest"]
    assert compiled["contribution_snapshot_digest"] == prepared["job"]["contribution_snapshot"]["digest"]
    workflow = load_workflow_any(compiled["workflow"]["workflow.py"]["path"])
    api = workflow.compile("api", run_inputs=compiled["workflow_inputs"])
    expected_prompt = "[Shot 1] Begin with <Picture 1>.\n[Shot 2] At 00:02.125, Finish at the exact still."
    assert compiled["workflow_inputs"]["prompt"] == api["target"]["inputs"]["prompt"] == expected_prompt
    assert api["target"]["inputs"]["length"] == 73
    assert compiled["socket_assembly"]["frame_map"] == list(range(73))
    guides = [(key, row) for key, row in api.items() if row["class_type"] == "MiniMaxH3AddGuide"]
    assert [row["inputs"]["frame_idx"] for _, row in guides] == ([17, 61] if hold == "frame" else [17])
    assert all(row["inputs"]["latent"] == ["target", 1] for _, row in guides)
    if hold == "frame":
        assert guides[1][1]["inputs"]["positive"] == [guides[0][0], 0]
    assert any(row["class_type"] == "H3V2VGranularFractionalDenoise" for row in api.values())
    assert not any(row["class_type"] in {"MiniMaxH3ExistingVideoMaskedContext", "MiniMaxH3MaskedAVBridge"}
                   for row in api.values())
    snapshot = prepared["job"]["contribution_snapshot"]["document"]
    assert {"generated_builder", "masked_edit", "masked_edit_audio_mask"} <= set(snapshot["requirement_conditions"])
    assert not {"continuation", "bridge", "insert"} & set(snapshot["requirement_conditions"])
    assert "guide" in snapshot["used_kinds"]
    assert sorted(workflow.requirements.models, key=lambda row: row["name"]) == sorted(
        snapshot["model_requirements"], key=lambda row: row["name"])
    view = _resolved_job_view(prepared, compiled)
    assert [row["interval"] for row in view["prompt_timing"]["segments"]] == [[0, 51], [51, 63]]
    assert view["guides"] == prepared["job"]["guides"]
    assert [row["occurrence"] for row in view["guides"]] == ["occurrence-2"]
    held = [[0, 1], [61, 62] if hold == "frame" else [60, 63]]
    assert [row["delivered_hold"] for row in view["stills"]] == held
    assert [row["occurrence"] for row in view["stills"]] == ["occurrence-1", "occurrence-3"]
    mask = compiled["capabilities"]["video_time_mask"]["frame_values"]
    assert mask == [0.0 if frame == 0 or (hold == "chunk" and 60 <= frame < 64) else 1.0
                    for frame in range(73)]
    source = tmp_path / "compiled" / "prepared-still-source.mkv"
    composed = compose_candidate(preparation=prepared, source=source, generated=generated,
                                 out_dir=tmp_path / "composed")
    candidate = Path(composed["candidate"]["path"])
    actual = list(compose_module._decoded_rgb(candidate, first=0, count=63, width=64, height=64))
    assert len(actual) == 63
    for frame in range(63):
        owner = next((index for index, span in enumerate(held) if span[0] <= frame < span[1]), None)
        assert actual[frame] == (standin[frame] if owner is None else pixels[owner]), frame
    soundtrack, channels = compose_module._decode_exact_pcm(candidate)
    assert channels == 2 and soundtrack == pcm[:63 * 2000 * 4]


@pytest.mark.parametrize("frames", [1, 2, 3, 4])
@pytest.mark.parametrize("hold", ["chunk", "frame"])
def test_cc8_join_short_still_identity_keeps_model_minimum(tmp_path, frames, hold):
    """Identity records retain true delivery time below model admission."""
    from copy import deepcopy

    from astrid.packs.h3_av.shared.prepare import (
        PreparationError, _resolve_v2_job_times, _resolved_job,
        require_resolved_job_fields, validate_resolved_job,
    )
    from astrid.packs.h3_av.shared.request_v2 import json_times

    path = tmp_path / "still.png"
    Image.new("RGB", (64, 64), (35, 67, 109)).save(path)
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    assets = [{"asset": "still", "sha256": digest, "status": "resolved",
               "kind": "file", "path": str(path), "size": path.stat().st_size}]
    measurements = {digest: {"tracks": [{"stream": "video", "duration": "1/24", "index": 0}]}}
    intent = normalize_request({
        "version": 2, "prompt": "Keep the exact still identity.",
        "duration": f"{frames}/24", "output": {"size": [64, 64]},
        "media": [{"id": "still", "asset": "still", "role": "timeline",
                   "modality": "image", "at": {"frame": 0}, "hold": hold}],
    })
    resolved = _resolve_v2_job_times(intent, assets, measurements)
    sealed = _resolved_job(intent, resolved, assets, measurements, None)
    restored = json.loads(json.dumps(json_times({**sealed, "assets": assets})))
    before = deepcopy(restored)
    validate_resolved_job(restored)
    assert restored == before
    assert restored["job"] == sealed["job"]
    assert restored["job_digest"] == sealed["job_digest"]
    assert restored["job"]["canvas"]["frames"] == frames
    still = restored["job"]["placed"][0]["still"]
    assert still["requested_frame_count"] == still["delivered_frame_count"] == frames
    assert still["sampled_frame_count"] == 5
    assert still["requested_frame"] == 0 and still["delivered_hold"] == [0, 1]
    assert still["hold"] == hold
    invalid = deepcopy(restored["job"])
    invalid["placed"][0]["still"]["sampled_frame_count"] = frames
    with pytest.raises(PreparationError, match="exact-still metadata differs from its owned span"):
        require_resolved_job_fields(invalid)


@pytest.mark.parametrize("frames", [1, 2, 3, 4])
@pytest.mark.parametrize("hold", ["chunk", "frame"])
def test_cc8_join_short_still_compile_refuses_model_minimum(tmp_path, frames, hold):
    """Sealable short identities do not relax the real compiler's minimum."""
    from copy import deepcopy

    from astrid.packs.h3_av.shared.compile import compile_job
    from astrid.packs.h3_av.shared.prepare import _resolve_v2_job_times, _resolved_job

    path = tmp_path / "still.png"
    Image.new("RGB", (64, 64), (35, 67, 109)).save(path)
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    assets = [{"asset": "still", "sha256": digest, "status": "resolved",
               "kind": "file", "path": str(path), "size": path.stat().st_size}]
    measurements = {digest: {"tracks": [{"stream": "video", "duration": "1/24", "index": 0}]}}
    intent = normalize_request({
        "version": 2, "prompt": "Refuse short model execution.",
        "duration": f"{frames}/24", "output": {"size": [64, 64]},
        "media": [{"id": "still", "asset": "still", "role": "timeline",
                   "modality": "image", "at": {"frame": 0}, "hold": hold}],
    })
    resolved = _resolve_v2_job_times(intent, assets, measurements)
    sealed = _resolved_job(intent, resolved, assets, measurements, None)
    bindings = {"assets": assets, "occurrence_bindings": sealed["occurrence_bindings"],
                "request_digest": resolved.digest}
    before = deepcopy((sealed, bindings))
    destination = tmp_path / "compiled"
    with pytest.raises(CompilationError) as error:
        compile_job(sealed["job"], bindings, destination)
    assert str(error.value) == "job length frames 5..3600: requested duration exceeds the node grid"
    assert (sealed, bindings) == before
    assert not destination.exists()


@pytest.mark.ffmpeg
@pytest.mark.parametrize("case", ["silent", "whole-audio", "source-offset"])
@pytest.mark.parametrize("references", [0, 2])
def test_cc7d_retired_envelopes_refuse_on_ported_path(tmp_path, case, references):
    """The six former captured requests now meet the ported path's exact refusals."""
    from copy import deepcopy

    source = tmp_path / "source.mkv"
    if case == "silent":
        subprocess.run([
            "ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
            "color=c=blue:s=1024x576:r=24:d=2", "-frames:v", "48",
            "-an", "-c:v", "ffv1", str(source),
        ], check=True, capture_output=True)
    else:
        _av(source, frames=96 if case == "source-offset" else 48,
            color="blue", frequency=440)

    item = {"id": "prefix", "asset": "source", "role": "timeline",
            "modality": "video", "at": {"frame": 0},
            "range": [1, 3] if case == "source-offset" else [0, 2]}
    if case == "whole-audio":
        item["edit"] = [{"stream": "audio", "during": [0, 3],
                         "action": "generate", "channels": "all"}]
    media = [item]
    files = {"source": str(source)}
    for index in range(references):
        asset = f"look-{index}.png"
        picture = tmp_path / asset
        Image.new("RGB", (32, 32), (40 + 80 * index, 10, 160)).save(picture)
        files[asset] = str(picture)
        media.append({"id": f"look-{index}", "asset": asset,
                      "role": "reference", "modality": "image"})
    document = {"version": 2, "prompt": "Continue the source.", "duration": 3,
                "media": media, "settings": {"seed": 17}}
    before = deepcopy(document)
    prepared = prepare_request(normalize_request(document), asset_map=files)
    job = prepared["job"]
    frozen = deepcopy(job)
    snapshot = job["contribution_snapshot"]
    _cc7d_assert_route(prepared, captured=False)
    picture = next(owner for owner in job["placed"] if owner["stream"] == "video")
    assert picture["interval"] == [0, 48]
    assert picture["source_offset"] == (24 if case == "source-offset" else 0)
    audio = [owner for owner in job["placed"] if owner["stream"] == "audio"]
    if case == "silent":
        assert audio == []
    else:
        assert len(audio) == 1
        assert audio[0]["interval"] == [0, 48 * 2000]
        assert audio[0]["source_offset"] == (48000 if case == "source-offset" else 0)
    if case == "whole-audio":
        grant = next(row for row in job["grants"] if row["stream"] == "audio")
        assert grant["interval"] == [0, 3 * 48000]
        assert grant["action"] == "generate" and grant.get("channels", "all") == "all"
        assert not grant["references"]
        assert prepared["mask_schedule"]["audio"]["protected_intervals"] == []
        assert prepared["mask_schedule"]["audio"]["generated_intervals"] == [[0.0, 3.0]]

    destination = tmp_path / "compiled"
    expected = {
        "silent": "prefix: prefix continuation requires source audio covering the complete prefix",
        "source-offset": "prefix: source trim must start at the prefix origin; use an explicit timeline placement",
        "whole-audio": "prefix.edit[0]: cannot modify continuation prefix prefix; edit it first, "
                       "then continue that result in a second job (two jobs)",
    }
    with pytest.raises(CompilationError) as error:
        compile_preparation(prepared, out_dir=destination)
    assert str(error.value) == expected[case]
    assert not list(destination.rglob("*"))
    assert document == before and job == frozen
    assert job["contribution_snapshot"] == snapshot


@pytest.mark.ffmpeg
@pytest.mark.parametrize("references", [0, 1, 2])
def test_cc7d_cpu_prefix_delivery_parity(tmp_path, references):
    """Reject the retired field, then compare repaired and clean placement requests.

    Compare the admitted ownership, effective controls, raw timing and final
    decoded delivery of two native builds, not model inference or acceptance
    of the retired public field.
    """
    from copy import deepcopy
    from astrid.packs.h3_av.shared.compose import _decode_exact_pcm
    from vibecomfy.cli_loader import load_workflow_any

    source = tmp_path / "source.mkv"
    _av(source, frames=48, color="blue", frequency=440)
    files = {"source": str(source)}
    media = [{"id": "prefix", "asset": "source", "role": "timeline",
              "modality": "video", "at": 0, "range": [0, 2]}]
    for index in range(references):
        name = f"look-{index}.png"
        path = tmp_path / name
        Image.new("RGB", (32, 32), (50 + index * 80, 20, 130)).save(path)
        files[name] = str(path)
        media.append({"id": f"look-{index}", "asset": name,
                      "role": "reference", "modality": "image"})

    receipts = []
    for flag in (True, False):
        name = "flag-removed" if flag else "placement"
        raw = {"version": 2, "prompt": "Continue the same prefix.", "duration": 3,
               "media": deepcopy(media), "settings": {"seed": 17}}
        if flag:
            from astrid.packs.h3_av.shared.request import H3RequestError

            raw["continuation"] = True
            flagged = deepcopy(raw)
            with pytest.raises(H3RequestError) as error:
                normalize_request(raw)
            assert str(error.value) == "request contains unsupported field(s): continuation"
            assert raw == flagged
            del raw["continuation"]
        authored = deepcopy(raw)
        request = normalize_request(raw)
        preparation = prepare_request(request, asset_map=files)
        job = preparation["job"]
        frozen = deepcopy(job)
        compiled = compile_preparation(preparation, out_dir=tmp_path / (name + "-compile"))
        timing = compiled["continuation_timing"]
        inputs = compiled["workflow_inputs"]
        graph = load_workflow_any(compiled["workflow"]["workflow.py"]["path"]).compile(
            "api", run_inputs=inputs)
        snapshot = job["contribution_snapshot"]
        captured = "captured_continuation" in snapshot["document"]["requirement_conditions"]
        assert not captured
        if captured:
            assert flag
            assert graph["935"]["class_type"] == "LoraLoaderModelOnly"
            assert inputs["source_frames"] == 48 and inputs["duration"] == 73 / 24
            assert timing["expected_graph_output_frames"] == 82
            slots = {key for key in inputs if key.startswith("reference_")}
            assert slots == ({"reference_0", "reference_1"} if references else set())
            if references == 1:
                rows = {row["binding"]: row["sha256"]
                        for row in compiled["managed_assets"]["manifest"]["assets"]}
                assert rows["reference_0"] == rows["reference_1"]
        else:
            assert graph["prefix_context"]["class_type"] == "MiniMaxH3ExistingVideoMaskedContext"
            assert graph["prefix_context"]["inputs"]["insert_frame"] == 0
            assert graph["target"]["inputs"]["length"] == 73
            assert timing["expected_graph_output_frames"] == 72
            assert {key for key in inputs if key.startswith("reference_")} == {
                f"reference_{index}" for index in range(references)}
        assert raw == authored and job == frozen
        assert compiled["contribution_snapshot_digest"] == snapshot["digest"]
        assert compiled["provider_requirements"]["models"] == snapshot["document"]["model_requirements"]
        assert compiled["provider_requirements"]["nodes"] == snapshot["document"]["node_requirements"]
        assert compiled["capabilities"]["output_contract"] == "muxed_av_full_timeline"
        assert compiled["capabilities"]["references"] == references
        assert timing["source_frames"] == 48 and timing["requested_output_frames"] == 72
        assert timing["requested_new_frames"] == 24 and timing["raw_extension_frames"] == 73

        generated = tmp_path / (name + "-generated.mkv")
        _av(generated, frames=timing["expected_graph_output_frames"],
            color="red", frequency=880)
        composition = compose_candidate(preparation=preparation, source=source,
                                        generated=generated, out_dir=tmp_path / (name + "-compose"))
        verification = verify_candidate(preparation=preparation, composition=composition,
                                        source=source)
        candidate = Path(composition["candidate"]["path"])
        assert composition["coverage"]["candidate"]["video"]["frames"] == 72
        assert verification["preservation"]["status"] == "protected_sample_evidence"
        assert _sample_digest(candidate, "video", 0, 2) == _sample_digest(source, "video", 0, 2)
        assert _sample_digest(candidate, "video", 2, 1) == _sample_digest(generated, "video", 2, 1)
        pcm, channels = _decode_exact_pcm(candidate)
        source_pcm, source_channels = _decode_exact_pcm(source)
        standin_pcm, standin_channels = _decode_exact_pcm(generated)
        assert channels == source_channels == standin_channels
        boundary = 48 * 2000 * channels * 2
        total = 72 * 2000 * channels * 2
        assert len(pcm) == total
        assert pcm[:boundary] == source_pcm[:boundary]
        assert pcm[boundary:] == standin_pcm[boundary:total]
        receipts.append({
            "placed": job["placed"], "grants": job["grants"],
            "conditioning": job["conditioning"], "settings": compiled["effective_settings"],
            "timing": {key: timing[key] for key in (
                "source_frames", "requested_output_frames", "requested_new_frames",
                "context_frames", "raw_extension_frames", "generated_capacity_frames", "trim_tail_frames")},
            "permissions": composition["changed_permissions"],
            "video": _sample_digest(candidate, "video", 0, 3), "pcm": pcm,
        })
        print(f"CC-7d CPU witness {name}: {'captured' if captured else 'native'}, "
              f"{references} references, {timing['expected_graph_output_frames']} graph frames, 72 delivered")
    assert receipts[0] == receipts[1]


def _cc7d_measured_av(path, *, frames=48, size=(1024, 576), zero_pcm=False, pts_offset=False):
    """Real selected AV, including a zero-valued but present audio stream."""
    width, height = size
    audio = ("anullsrc=r=48000:cl=mono" if zero_pcm
             else "sine=frequency=440:sample_rate=48000")
    command = [
        "ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
        f"color=c=blue:s={width}x{height}:r=24",
        "-f", "lavfi", "-i", audio, "-frames:v", str(frames),
        "-t", str(frames / 24), "-c:v", "ffv1", "-c:a", "pcm_s16le",
    ]
    if pts_offset:
        command.extend(["-output_ts_offset", "1"])
    subprocess.run([*command, str(path)], check=True, capture_output=True)


def _cc7d_assert_route(prepared, *, captured):
    job = prepared["job"]
    conditions = job["contribution_snapshot"]["document"]["requirement_conditions"]
    assert job["passes"] == [{"id": "captured-continuation" if captured else "pass-1"}]
    assert ("captured_continuation" in conditions) is captured
    assert ("continuation" in conditions) is not captured


@pytest.mark.ffmpeg
@pytest.mark.parametrize("case", [
    "ordinary", "zero-pcm", "container-pts", "non-default-canvas",
    "three-references", "timed-guide",
])
def test_cc7d_classifier_native_measured_prefix(tmp_path, monkeypatch, case):
    """Flagged measured AV without S/O/A, and outside-E cases, use native.

    Observe the existing exact PCM preflight too, so selecting native only at
    the later sealed-pass seam is not enough to pass this test.
    """
    import inspect
    from copy import deepcopy
    from fractions import Fraction
    from astrid.packs.h3_av.shared import compose
    from vibecomfy.cli_loader import load_workflow_any

    source = tmp_path / "source.mkv"
    size = (64, 32) if case == "non-default-canvas" else (1024, 576)
    _cc7d_measured_av(source, size=size, zero_pcm=case == "zero-pcm",
                      pts_offset=case == "container-pts")
    real_decode = compose._decode_exact_pcm
    if case == "zero-pcm":
        pcm, channels = real_decode(source)
        assert len(pcm) == 48 * 2000 * channels * 2
        assert pcm == bytes(len(pcm))

    preflight_paths = []

    def observe_decode(path, *args, **kwargs):
        if inspect.currentframe().f_back.f_code.co_name == "prepare_request":
            preflight_paths.append(Path(path).resolve())
        return real_decode(path, *args, **kwargs)

    monkeypatch.setattr(compose, "_decode_exact_pcm", observe_decode)
    raw = {"version": 2, "prompt": "Continue the measured source.", "duration": 3,
           "settings": {"seed": 17},
           "media": [{"id": "prefix", "asset": "source", "role": "timeline",
                      "modality": "video", "at": 0, "range": [0, 2]}]}
    files = {"source": str(source)}
    if case == "non-default-canvas":
        raw["output"] = {"size": list(size)}
    if case == "three-references":
        for index in range(3):
            asset = f"look-{index}.png"
            path = tmp_path / asset
            Image.new("RGB", (32, 32), (40 + 60 * index, 10, 160)).save(path)
            files[asset] = str(path)
            raw["media"].append({"id": f"look-{index}", "asset": asset,
                                 "role": "reference", "modality": "image"})
    if case == "timed-guide":
        raw["duration"] = 5
        still = tmp_path / "guide.png"
        Image.new("RGB", (32, 32), "red").save(still)
        files["guide"] = str(still)
        raw["media"].append({"id": "last-guide", "asset": "guide",
                             "role": "guide", "modality": "image", "at": -1})

    before = deepcopy(raw)
    request = normalize_request(raw)
    prepared = prepare_request(request, asset_map=files)
    job = prepared["job"]
    frozen = deepcopy(job)
    binding = next(row for row in prepared["occurrence_bindings"] if row["asset"] == "source")
    assert binding["tracks"]["video"]["range"] == [0, 48]
    assert binding["tracks"]["audio"]["range"] == [0, 96000]
    assert all(row["source_offset"] == 0 for row in job["placed"])
    assert job["grants"] == []
    if case == "container-pts":
        assert Fraction(binding["tracks"]["video"]["source_pts"]) > 0
    _cc7d_assert_route(prepared, captured=False)
    assert preflight_paths == [source.resolve()]
    compiled = compile_preparation(prepared, out_dir=tmp_path / "compiled")
    inputs = compiled["workflow_inputs"]
    graph = load_workflow_any(compiled["workflow"]["workflow.py"]["path"]).compile(
        "api", run_inputs=inputs)
    assert raw == before and job == frozen
    assert prepared["intent_digest"] == request.digest
    assert "continuation" not in prepared["request"]
    assert "continuation" not in prepared["intent"]
    assert compiled["contribution_snapshot_digest"] == job["contribution_snapshot"]["digest"]
    assert compiled["provider_requirements"]["models"] == job["contribution_snapshot"]["document"]["model_requirements"]
    assert compiled["provider_requirements"]["nodes"] == job["contribution_snapshot"]["document"]["node_requirements"]
    assert graph["prefix_context"]["class_type"] == "MiniMaxH3ExistingVideoMaskedContext"
    assert graph["prefix_context"]["inputs"]["insert_frame"] == 0
    assert (graph["target"]["inputs"]["width"], graph["target"]["inputs"]["height"]) == size
    assert compiled["continuation_timing"]["expected_graph_output_frames"] == raw["duration"] * 24
    count = 3 if case == "three-references" else 0
    assert {key for key in graph["target"]["inputs"] if key.startswith("ref_images.")} == {
        f"ref_images.ref_image_{index}" for index in range(count)}
    if case == "timed-guide":
        assert graph["timed_guide_0"]["inputs"]["frame_idx"] == 110
        assert graph["timed_guide_0"]["inputs"]["latent"] == ["target", 1]


@pytest.mark.ffmpeg
@pytest.mark.parametrize("case", [
    "whole", "partial", "split", "preserve", "zero-strength", "channel-specific", "guided",
])
def test_cc7d_classifier_requires_one_active_whole_audio_grant(tmp_path, case):
    """Retain the individual authored grants; any active prefix edit refuses."""
    source = tmp_path / "source.mkv"
    _av(source, frames=48, color="blue", frequency=440)
    edit = {"stream": "audio", "action": "generate", "during": [0, 3]}
    if case == "partial":
        edit["during"] = [0, 1]
    elif case == "preserve":
        edit.update(action="preserve", during=[0, 2])
    elif case == "zero-strength":
        edit["strength"] = 0
    elif case == "channel-specific":
        edit["channels"] = "left"
    edits = [edit]
    if case == "split":
        edits = [{**edit, "during": [0, 1]}, {**edit, "during": [1, 3]}]
    media = [{"id": "prefix", "asset": "source", "role": "timeline",
              "modality": "video", "at": 0, "range": [0, 2], "edit": edits}]
    files = {"source": str(source)}
    if case == "guided":
        voice = tmp_path / "voice.wav"
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                        "sine=frequency=880:sample_rate=48000:duration=3",
                        "-ac", "1", str(voice)], check=True, capture_output=True)
        files["voice"] = str(voice)
        edit["guides"] = ["voice"]
        media.append({"id": "voice", "asset": "voice", "role": "reference", "modality": "audio"})
    request = normalize_request({
        "version": 2, "prompt": "Continue with the stated audio permissions.",
        "duration": 3, "media": media,
    })
    prepared = prepare_request(request, asset_map=files)
    job = prepared["job"]
    assert len(job["grants"]) == len(edits)
    for grant, authored in zip(job["grants"], edits, strict=True):
        assert grant["interval"] == [point * 48000 for point in authored["during"]]
        assert grant["action"] == authored["action"]
        assert grant["strength"] == authored.get("strength", 1)
        assert grant.get("channels", "all") == authored.get("channels", "all")
        assert [row["id"] for row in grant["references"]] == authored.get("guides", [])
    _cc7d_assert_route(prepared, captured=False)
    if case in {"whole", "partial", "split", "channel-specific", "guided"}:
        destination = tmp_path / "refused"
        with pytest.raises(CompilationError, match=r"prefix.edit\[0\].*continuation prefix.*second job"):
            compile_preparation(prepared, out_dir=destination)
        assert not list(destination.rglob("*"))


@pytest.mark.ffmpeg
@pytest.mark.parametrize("case", ["ordinary", "offset", "whole-audio"])
def test_cc7d_classifier_requires_measured_selected_picture(tmp_path, monkeypatch, case):
    """A finite authored range and synthetic ownership cannot replace measurement.

    The real media remains readable by the existing independent preflight.
    Remove only the original selection measurement, to exercise unknown
    evidence rather than mislabelling a corrupt file as a silent source.
    """
    from astrid.packs.h3_av.shared import prepare

    source = tmp_path / "source.mkv"
    _av(source, frames=96 if case == "offset" else 48, color="blue", frequency=440)
    real_measure = prepare._measure_originals

    def missing_selection(assets):
        result = real_measure(assets)
        for row in assets:
            if row["asset"] == "source":
                record = result[row["sha256"]]
                assert any(track["stream"] == "video" for track in record["tracks"])
                record.update(tracks=[], _probe=None)
        return result

    monkeypatch.setattr(prepare, "_measure_originals", missing_selection)
    item = {"id": "prefix", "asset": "source", "role": "timeline",
            "modality": "video", "at": 0,
            "range": [1, 3] if case == "offset" else [0, 2]}
    if case == "whole-audio":
        item["edit"] = [{"stream": "audio", "during": [0, 3], "action": "generate"}]
    request = normalize_request({"version": 2, "prompt": "Continue the source.",
                                 "duration": 3, "media": [item]})
    prepared = prepare_request(request, asset_map={"source": str(source)})
    binding = next(row for row in prepared["occurrence_bindings"] if row["asset"] == "source")
    assert binding["tracks"] == {}
    assert prepared["measurements"][binding["sha256"]]["tracks"] == []
    _cc7d_assert_route(prepared, captured=False)


@pytest.mark.ffmpeg
@pytest.mark.parametrize("case", ["unmeasured-audio", "missing-stream-census"])
def test_cc7d_classifier_does_not_infer_silence(tmp_path, monkeypatch, case):
    """A missing selected-audio row is not a positively measured silent source."""
    from astrid.packs.h3_av.shared import prepare

    source = tmp_path / "source.mkv"
    if case == "missing-stream-census":
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                        "color=c=blue:s=1024x576:r=24:d=2", "-frames:v", "48",
                        "-an", "-c:v", "ffv1", str(source)], check=True, capture_output=True)
    else:
        _av(source, frames=48, color="blue", frequency=440)
    real_measure = prepare._measure_originals

    def incomplete_measurement(assets):
        result = real_measure(assets)
        for row in assets:
            if row["asset"] != "source":
                continue
            record = result[row["sha256"]]
            assert any(track["stream"] == "video" for track in record["tracks"])
            if case == "unmeasured-audio":
                assert any(track["stream"] == "audio" for track in record["tracks"])
                assert any(stream["codec_type"] == "audio" for stream in record["_probe"]["streams"])
                record["tracks"] = [track for track in record["tracks"] if track["stream"] != "audio"]
            else:
                assert not any(stream["codec_type"] == "audio" for stream in record["_probe"]["streams"])
                record["_probe"] = None
        return result

    monkeypatch.setattr(prepare, "_measure_originals", incomplete_measurement)
    request = normalize_request({"version": 2, "prompt": "Continue.", "duration": 3,
        "media": [{"id": "prefix", "asset": "source",
        "role": "timeline", "modality": "video", "at": 0, "range": [0, 2]}]})
    prepared = prepare_request(request, asset_map={"source": str(source)})
    binding = next(row for row in prepared["occurrence_bindings"] if row["asset"] == "source")
    assert binding["tracks"]["video"]["range"] == [0, 48]
    assert "audio" not in binding["tracks"]
    _cc7d_assert_route(prepared, captured=False)


@pytest.mark.ffmpeg
def test_cc7d_classifier_independent_measured_audio_origin(tmp_path, monkeypatch):
    """O also includes a measured independent selected audio offset.

    The public v2 fixture authors one range. At its existing resolution seam
    supply the independent derived audio selection from the same real track.
    This checks route selection and the frozen original clock, not captured
    model execution or an invented author-facing range syntax.
    """
    from copy import deepcopy
    from fractions import Fraction
    from astrid.packs.h3_av.shared import prepare
    from astrid.packs.h3_av.shared.request import H3Request

    source = tmp_path / "source.mkv"
    _av(source, frames=96, color="blue", frequency=440)
    real_resolve = prepare._resolve_v2_job_times

    def independent_audio(*args, **kwargs):
        resolved = real_resolve(*args, **kwargs)
        value = deepcopy(resolved.value)
        selected = value["media"][0]["resolved_streams"]
        assert selected["video"]["range"] == [0, 48]
        assert selected["audio"]["range"] == [0, 96000]
        selected["audio"]["range"] = [48000, 144000]
        selected["audio"]["source_pts"] += Fraction(1)
        selected["audio"]["source_end_pts"] += Fraction(1)
        return H3Request(value=value, digest=resolved.digest)

    monkeypatch.setattr(prepare, "_resolve_v2_job_times", independent_audio)
    request = normalize_request({"version": 2, "prompt": "Continue.", "duration": 3,
        "media": [{"id": "prefix", "asset": "source",
        "role": "timeline", "modality": "video", "at": 0, "range": [0, 2]}]})
    prepared = prepare_request(request, asset_map={"source": str(source)})
    binding = next(row for row in prepared["occurrence_bindings"] if row["asset"] == "source")
    assert binding["tracks"]["video"]["range"] == [0, 48]
    assert binding["tracks"]["audio"]["range"] == [48000, 144000]
    owners = {row["stream"]: row for row in prepared["job"]["placed"]}
    assert owners["video"]["source_offset"] == 0
    assert owners["audio"]["source_offset"] == 48000
    measured = prepared["measurements"][binding["sha256"]]["tracks"]
    track = next(row for row in measured if row["stream"] == "audio")
    assert track["index"] == binding["tracks"]["audio"]["track"]
    assert track["count"] >= 144000
    _cc7d_assert_route(prepared, captured=False)
    destination = tmp_path / "refused"
    with pytest.raises(CompilationError) as error:
        compile_preparation(prepared, out_dir=destination)
    assert str(error.value) == "prefix: prefix continuation requires source audio covering the complete prefix"
    assert not list(destination.rglob("*"))


@pytest.mark.ffmpeg
@pytest.mark.parametrize("case", ["ordinary", "source-offset", "silent"])
def test_cc7d_classifier_conform_uses_original_source_facts(tmp_path, monkeypatch, case):
    """Conform resets local offsets but cannot erase original ownership or the ported refusal."""
    import inspect
    from fractions import Fraction
    from astrid.packs.h3_av.shared import compose
    from vibecomfy.cli_loader import load_workflow_any

    source = tmp_path / "source.mkv"
    if case == "silent":
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                        "color=c=blue:s=1024x576:r=24:d=2", "-frames:v", "48",
                        "-an", "-c:v", "ffv1", str(source)], check=True, capture_output=True)
    else:
        _av(source, frames=96 if case == "source-offset" else 48, color="blue", frequency=440)
    observed = []
    real_decode = compose._decode_exact_pcm

    def observe_decode(path, *args, **kwargs):
        if inspect.currentframe().f_back.f_code.co_name == "prepare_request":
            observed.append(Path(path).resolve())
        return real_decode(path, *args, **kwargs)

    monkeypatch.setattr(compose, "_decode_exact_pcm", observe_decode)
    start = 1 if case == "source-offset" else 0
    request = normalize_request({"version": 2, "prompt": "Continue the selected range.",
        "duration": 3, "media": [{"id": "prefix", "asset": "source",
        "role": "timeline", "modality": "video", "at": 0, "range": [start, start + 2]}]})
    prepared = prepare_request(request, asset_map={"source": str(source)}, out_dir=tmp_path / "prepared")
    conform = prepared["source_conform"]
    binding = next(row for row in prepared["occurrence_bindings"] if row["asset"] == "source")
    assert [Fraction(str(value)) for value in conform["source"]["range_seconds"]] == [start, start + 2]
    assert binding["tracks"]["video"]["range"] == [start * 24, (start + 2) * 24]
    assert binding["prepared_offsets"]["video"] == 0
    assert prepared["request"]["media"][0]["resolved_range"] == [0, 48]
    if case == "silent":
        assert conform["audio"] is None and conform["decoded_av"]["has_audio"] is False
        assert "audio" not in binding["tracks"]
    else:
        assert binding["tracks"]["audio"]["range"] == [start * 48000, (start + 2) * 48000]
        assert binding["prepared_offsets"]["audio"] == 0
    _cc7d_assert_route(prepared, captured=False)
    assert len(observed) == (0 if case == "silent" else 1)
    destination = tmp_path / "compiled"
    if case != "ordinary":
        expected = {
            "silent": "prefix: prefix continuation requires source audio covering the complete prefix",
            "source-offset": "prefix: source trim must start at the prefix origin; use an explicit timeline placement",
        }
        with pytest.raises(CompilationError) as error:
            compile_preparation(prepared, out_dir=destination)
        assert str(error.value) == expected[case]
        assert not list(destination.rglob("*"))
    else:
        compiled = compile_preparation(prepared, out_dir=destination)
        graph = load_workflow_any(compiled["workflow"]["workflow.py"]["path"]).compile(
            "api", run_inputs=compiled["workflow_inputs"])
        assert graph["prefix_context"]["class_type"] == "MiniMaxH3ExistingVideoMaskedContext"
        assert compiled["contribution_snapshot_digest"] == prepared["job"]["contribution_snapshot"]["digest"]


@pytest.mark.parametrize("phase", [[0, 1], [0, .2], [.3, 1]])
def test_cs3_native_v2_phase_is_guide_only_and_retained(phase):
    schema = json.loads((PACK / "schemas/request.v2.json").read_text())
    row = {"id": "picture", "asset": "picture", "role": "guide", "modality": "image", "at": 40, "phase": phase}
    raw = {"version": 2, "prompt": "Scene.", "duration": 3, "settings": {"steps": 5}, "media": [row]}
    jsonschema.validate(raw, schema)
    assert normalize_request(raw).value["media"][0]["phase"] == phase
    for role in ("timeline", "reference"):
        with pytest.raises(jsonschema.ValidationError):
            jsonschema.validate({**raw, "media": [{**row, "role": role}]}, schema)
    for field, value in (("strength", 1), ("mask", {}), ("params", {"type": "x"})):
        with pytest.raises(jsonschema.ValidationError):
            jsonschema.validate({**raw, "media": [{**row, field: value}]}, schema)


@pytest.mark.parametrize("phase", [[0, 0], [.8, .2], [-.1, 1], [0, 1.1], [True, 1], [0], "early"])
def test_cs3_native_v2_invalid_phase_names_field(phase):
    from astrid.packs.h3_av.shared.request import H3RequestError
    with pytest.raises(H3RequestError, match=r"media\[0\]\.phase"):
        normalize_request({"version": 2, "prompt": "Scene.", "duration": 3, "media": [
            {"asset": "picture", "role": "guide", "modality": "image", "at": 40, "phase": phase}]})


@pytest.mark.ffmpeg
def test_bridge_accepts_the_picture_bounded_aac_tail_of_the_generated_mux(tmp_path):
    """Live failure: a 158-frame bridge (39 + 80 + 39) was refused after generation as
    "bridge generated audio is short". The workflow muxes AAC with -shortest, so the
    file stops at the last whole codec frame before the final picture. That tail lies
    under the protected right owner, whose own PCM is delivered there."""
    from tests.packs.h3_av.test_handle_build_compose import _bridge_media_fixture
    from astrid.packs.h3_av.shared.compose import _decode_exact_pcm, _muxed_audio_tail_floor

    prepared, source_a, source_b, _, _ = _bridge_prepared_fixture(tmp_path)  # 39 + 63 + 39 = 141, the 5 + 17k grid
    total, left, gap = 141, 39, 63
    lossless = tmp_path / "standin.mkv"
    _bridge_media_fixture(lossless, total, 101)
    generated = tmp_path / "generated.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "rawvideo", "-pixel_format", "rgb24", "-video_size", "64x32",
                    "-framerate", "24", "-i", str(lossless.with_suffix(".rgb")), "-i", str(lossless.with_suffix(".wav")),
                    "-map", "0:v:0", "-map", "1:a:0", "-c:v", "libx264rgb", "-qp", "0", "-pix_fmt", "rgb24",
                    "-c:a", "aac", "-ar", "32000", "-af", f"apad=whole_dur={total / 24 + 1}", "-shortest", str(generated)],
                   check=True, capture_output=True, timeout=30)
    generated_pcm, channels = _decode_exact_pcm(generated, generated=True)
    floor = _muxed_audio_tail_floor(generated, total * 2000)
    assert channels == 2 and floor is not None and len(generated_pcm) == floor * 4 < total * 2000 * 4

    composition = compose_candidate(preparation=prepared, source=source_a, generated=generated, out_dir=tmp_path / "composed")
    pcm, _ = _decode_exact_pcm(Path(composition["candidate"]["path"]))
    pcm_a, _ = _decode_exact_pcm(source_a)
    pcm_b, _ = _decode_exact_pcm(source_b)
    stride = 2000 * 4
    assert len(pcm) == total * stride
    assert pcm == pcm_a[:left * stride] + generated_pcm[left * stride:(left + gap) * stride] + pcm_b[:(total - left - gap) * stride]


@pytest.mark.ffmpeg
def test_bridge_refuses_generated_audio_below_mux_cut(tmp_path, monkeypatch):
    """Audio one sample short of the bridge mux cut is refused at the bridge gate."""
    import astrid.packs.h3_av.shared.compose as compose_module
    from tests.packs.h3_av.test_handle_build_compose import _bridge_media_fixture
    from astrid.packs.h3_av.shared.compose import (
        CompositionError, _decode_exact_pcm, _muxed_audio_tail_floor, _validate_bridge_generated_coverage)

    prepared, _, _, _, _ = _bridge_prepared_fixture(tmp_path)  # 39 + 63 + 39 = 141 frames
    total = 141
    lossless = tmp_path / "standin.mkv"
    _bridge_media_fixture(lossless, total, 101)
    generated = tmp_path / "generated.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "rawvideo", "-pixel_format", "rgb24", "-video_size", "64x32",
                    "-framerate", "24", "-i", str(lossless.with_suffix(".rgb")), "-i", str(lossless.with_suffix(".wav")),
                    "-map", "0:v:0", "-map", "1:a:0", "-c:v", "libx264rgb", "-qp", "0", "-pix_fmt", "rgb24",
                    "-c:a", "aac", "-ar", "32000", "-af", f"apad=whole_dur={total / 24 + 1}", "-shortest", str(generated)],
                   check=True, capture_output=True, timeout=30)
    generated_pcm, channels = _decode_exact_pcm(generated, generated=True)
    floor = _muxed_audio_tail_floor(generated, total * 2000)
    assert channels == 2 and floor == 281088 and len(generated_pcm) == floor * 4
    _validate_bridge_generated_coverage(prepared, generated, None)

    generated_resolved = generated.resolve()
    real_decode = compose_module._decode_exact_pcm
    deficit = [0]

    def truncated_decode(path, **kwargs):
        pcm, decoded_channels = real_decode(path, **kwargs)
        if deficit[0] and Path(path).resolve() == generated_resolved:
            return pcm[:(floor - deficit[0]) * decoded_channels * 2], decoded_channels
        return pcm, decoded_channels

    monkeypatch.setattr(compose_module, "_decode_exact_pcm", truncated_decode)
    for short_by in (1, 2, 100, 1536):
        deficit[0] = short_by
        with pytest.raises(CompositionError, match="bridge generated audio is short; no PCM padding is allowed"):
            _validate_bridge_generated_coverage(prepared, generated, None)

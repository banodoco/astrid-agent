from __future__ import annotations

import copy
import hashlib
import json
import subprocess
from pathlib import Path

import pytest
import yaml
from jsonschema import Draft202012Validator, ValidationError

from astrid.packs.h3_av.shared.compile import CompilationError, compile_preparation
from astrid.packs.h3_av.shared.generation import (
    CHARACTER_SWAP_FILENAME,
    CHARACTER_SWAP_REVISION,
    CHARACTER_SWAP_SHA256,
    PIKA_REF2VA_FILENAME,
)
from astrid.packs.h3_av.shared.request import H3RequestError, load_request_document, load_request, normalize_request
from astrid.packs.h3_av.shared.request_v2 import REF2VA_MODEL, effective_settings

PACK = Path(__file__).resolve().parents[3] / "astrid/packs/h3_av"
SCHEMA = Draft202012Validator(json.loads((PACK / "schemas/request.v2.json").read_text()))


def _request(*, adapter: bool = True, turbo: bool = True, source: bool = False) -> dict:
    media = [
        {"id": "performance", "asset": "performance.mp4", "role": "reference", "modality": "video", "range": [1, 3], "audio": False},
        {"id": "replacement", "asset": "replacement.png", "role": "reference", "modality": "image"},
    ]
    if source:
        media.insert(0, {
            "id": "baseline", "asset": "baseline.mp4", "role": "timeline", "modality": "video",
            "at": {"frame": 0}, "range": [0, 1],
            "edit": [{"stream": "video", "during": [0, 1], "mask": {"full_frame": True}}],
        })
    settings: dict = {"turbo": {"enabled": turbo}}
    if adapter:
        settings["adapter"] = {"id": "character_swap_v1"}
    return {
        "version": 2,
        "prompt": "Replace the person in <Video 1> with the person in <Picture 1>.",
        "duration": 1,
        "media": media,
        "settings": settings,
    }


def _preparation(raw: dict, files: dict[str, Path]) -> dict:
    from astrid.packs.h3_av.shared.prepare import prepare_request

    return prepare_request(normalize_request(raw), asset_map={asset: str(path) for asset, path in files.items()})


def _compile_admitted_request(request, files: dict[str, Path], destination: Path) -> dict:
    from astrid.packs.h3_av.shared.prepare import prepare_request

    preparation = prepare_request(request, asset_map={name: str(path) for name, path in files.items()})
    return compile_preparation(preparation, out_dir=destination)


def _files(tmp_path: Path, *, source: bool = False) -> dict[str, Path]:
    files = {
        "performance.mp4": tmp_path / "performance.mp4",
        "replacement.png": tmp_path / "replacement.png",
    }
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi",
                    "-i", "color=c=green:s=64x64:r=24:d=4", "-an", "-c:v", "libx264",
                    "-pix_fmt", "yuv420p", str(files["performance.mp4"])], check=True, capture_output=True)
    from PIL import Image
    Image.new("RGB", (64, 64), color="red").save(files["replacement.png"])
    if source:
        files["baseline.mp4"] = tmp_path / "baseline.mp4"
        subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi",
                        "-i", "color=c=blue:s=1024x576:r=24:d=1", "-f", "lavfi",
                        "-i", "sine=frequency=440:sample_rate=48000:duration=1", "-map", "0:v:0",
                        "-map", "1:a:0", "-c:v", "libx264", "-pix_fmt", "yuv420p",
                        "-c:a", "aac", "-shortest", str(files["baseline.mp4"])], check=True, capture_output=True)
    return files


def _real_adapter_files(raw: dict, tmp_path: Path) -> dict[str, Path]:
    files = _files(tmp_path, source=True)
    if any(item.get("audio") is True for item in raw["media"] if item["role"] == "reference"):
        subprocess.run([
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", "color=c=green:s=64x64:r=24:d=4",
            "-f", "lavfi", "-i", "sine=frequency=330:sample_rate=48000:duration=4",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-ac", "2",
            str(files["performance.mp4"]),
        ], check=True, capture_output=True)
    assets = {item["asset"] for item in raw["media"]}
    if "unused.png" in assets:
        from PIL import Image
        files["unused.png"] = tmp_path / "unused.png"
        Image.new("RGB", (64, 64), "blue").save(files["unused.png"])
    if "voice.wav" in assets:
        files["voice.wav"] = tmp_path / "voice.wav"
        subprocess.run([
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=2",
            "-c:a", "pcm_s16le", "-ac", "2", str(files["voice.wav"]),
        ], check=True, capture_output=True)
    return files


def test_adapter_defaults_aliases_and_legacy_replay_are_canonical_without_mutation() -> None:
    raw = _request()
    normalized = normalize_request(raw)
    assert normalized.value["settings"] == {
        "model": REF2VA_MODEL,
        "steps": 8,
        "sampler": "res_multistep",
        "scheduler": "simple",
        "seed": 123456789,
        "turbo": {"enabled": True, "lora": "pika_flex_8step", "strength": 1.0},
        "cfg": 1.0, "video_shift": 12.0, "audio_shift": 3.0,
        "adapter": {"id": "character_swap_v1", "strength": 1.0},
    }
    assert [(row["id"], row["occurrence_id"], row["modality"]) for row in normalized.value["media"]] == [
        ("performance", "occurrence-1", "video"), ("replacement", "occurrence-2", "image"),
    ]
    assert "model_tags" not in normalized.value
    assert all("model_tag" not in row for row in normalized.value["media"])
    SCHEMA.validate(raw)

    alias = copy.deepcopy(raw)
    alias["settings"]["guidance_scale"] = 0.4
    canonical = copy.deepcopy(alias)
    canonical["settings"].pop("guidance_scale")
    canonical["settings"]["turbo"]["strength"] = 0.4
    assert normalize_request(alias) == normalize_request(canonical)
    assert effective_settings(normalized)["adapter"]["strength"] == 1.0

    # Legacy guidance spellings remain valid without an explicit Turbo object;
    # the normalizer supplies the default Turbo projection.
    for alias_name in ("guidance", "guidance_scale"):
        legacy_alias = _request()
        legacy_alias["settings"] = {"adapter": {"id": "character_swap_v1"}, alias_name: 0.4}
        SCHEMA.validate(legacy_alias)
        assert normalize_request(legacy_alias).value["settings"]["turbo"]["strength"] == 0.4

    # Already sealed pre-adapter requests retain their original identity while
    # the effective projection supplies current defaults for compilation.
    legacy = {
        "version": 2, "profile": "h3_av.native.v2", "output_count": 1,
        "prompt": "Legacy source-free request.", "duration": 1,
        "media": [{"occurrence_id": "image", "asset": "look.png", "role": "reference", "modality": "image", "model_tag": "<Picture 1>"}],
        "settings": {"model": REF2VA_MODEL, "steps": 8, "sampler": "res_multistep", "seed": 123456789, "guidance_scale": 0.35},
        "model_tags": {"image": "<Picture 1>"},
    }
    payload = json.dumps(legacy, sort_keys=True, separators=(",", ":")).encode()
    digest = hashlib.sha256(payload).hexdigest()
    from astrid.packs.h3_av.shared.request_v2 import read_prepared_request

    sealed = read_prepared_request(legacy, digest, require_normalized_v2=True)
    assert sealed.digest == digest
    assert sealed.value == legacy
    assert effective_settings(sealed)["turbo"] == {"enabled": True, "lora": "pika_flex_8step", "strength": 0.35}
    assert "turbo" not in sealed.value["settings"]
    # A sealed replay that still carries the retired switch is refused before
    # its bytes are verified, even when the digest matches those exact bytes.
    retired = {**legacy, "continuation": False}
    retired_digest = hashlib.sha256(json.dumps(retired, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    with pytest.raises(H3RequestError) as caught:
        read_prepared_request(retired, retired_digest, require_normalized_v2=True)
    assert str(caught.value) == "request contains unsupported field(s): continuation"

    # Construct the identity document from this fixture's authored intent and
    # normalized sampling defaults, independently of the identity helper.
    identity = {
        "version": 2, "prompt": raw["prompt"], "duration": 1,
        "media": [
            {"occurrence_id": "occurrence-1", "id": "performance", "asset": "performance.mp4",
             "role": "reference", "modality": "video", "range": [1, 3], "audio": False},
            {"occurrence_id": "occurrence-2", "id": "replacement", "asset": "replacement.png",
             "role": "reference", "modality": "image"},
        ],
        "settings": {
            "model": REF2VA_MODEL, "steps": 8, "sampler": "res_multistep", "scheduler": "simple",
            "seed": 123456789, "turbo": {"enabled": True, "lora": "pika_flex_8step", "strength": 1.0},
            "cfg": 1.0, "video_shift": 12.0, "audio_shift": 3.0,
            "adapter": {"id": "character_swap_v1", "strength": 1.0},
        },
    }
    # Plan 59 selects the compatible default LoRA (2c58a6b21).
    identity_payload = json.dumps(identity, sort_keys=True, separators=(",", ":")).encode()
    assert hashlib.sha256(identity_payload).hexdigest() == normalized.digest
    tampered_replay = copy.deepcopy(normalized.value)
    tampered_replay["continuation"] = True
    tampered_identity = copy.deepcopy(identity)
    tampered_identity["continuation"] = True
    tampered_payload = json.dumps(tampered_identity, sort_keys=True, separators=(",", ":")).encode()
    # A faithful replay under a wrong digest is refused by that digest.
    with pytest.raises(H3RequestError, match="digest does not match"):
        read_prepared_request(copy.deepcopy(normalized.value), "0" * 64, require_normalized_v2=True)
    # Reinstating the retired switch is refused before its recomputed digest is read.
    with pytest.raises(H3RequestError) as caught:
        read_prepared_request(
            tampered_replay,
            hashlib.sha256(tampered_payload).hexdigest(),
            require_normalized_v2=True,
        )
    assert str(caught.value) == "request contains unsupported field(s): continuation"


def test_request_document_loader_preserves_raw_v2_payload_for_child_handoff(tmp_path: Path) -> None:
    raw = _request()
    path = tmp_path / "request.json"
    path.write_text(json.dumps(raw), encoding="utf-8")

    original = load_request_document(path)
    normalized = load_request(path)

    assert original == raw
    assert normalized == normalize_request(raw)
    assert "model_tags" not in original
    assert [(row["id"], row["occurrence_id"], row["modality"]) for row in normalized.value["media"]] == [
        ("performance", "occurrence-1", "video"), ("replacement", "occurrence-2", "image"),
    ]
    assert "model_tags" not in normalized.value
    assert all("model_tag" not in row for row in normalized.value["media"])
    # A child reading the handed-off document re-normalizes the original input
    # instead of rejecting derived fields from the parent's normalized value.
    assert normalize_request(original) == normalized


@pytest.mark.parametrize("strength", [-0.1, 2.001, float("nan"), float("inf"), -float("inf"), True, "1"])
def test_adapter_strength_must_be_finite_numeric_and_bounded(strength: object) -> None:
    raw = _request()
    raw["settings"]["adapter"]["strength"] = strength
    with pytest.raises(H3RequestError, match="adapter.strength"):
        normalize_request(raw)


def test_unknown_adapter_id_is_structural_but_refused_by_admission() -> None:
    raw = _request(adapter=False)
    raw["settings"] = {"adapter": {"id": "other"}}
    SCHEMA.validate(raw)
    with pytest.raises(H3RequestError, match="settings.adapter.id must be 'character_swap_v1'"):
        normalize_request(raw)


@pytest.mark.parametrize("settings", [
    {"adapter": {}},
    {"adapter": {"id": "character_swap_v1", "url": "https://example.invalid/lora"}},
    {"adapters": [{"id": "character_swap_v1"}]},
    {"model": "another-base.safetensors", "adapter": {"id": "character_swap_v1"}},
    {"model": "another-base.safetensors", "turbo": {"enabled": False}},
    {"guidance": 0.4, "guidance_scale": 0.4},
    {"guidance": 0.4, "turbo": {"strength": 0.4}},
    {"turbo": {"enabled": 1}},
], ids=["settings1", "settings2", "settings3", "settings4", "settings5", "settings6", "settings7", "settings8"])
def test_invalid_adapter_and_turbo_contract_fails_in_schema_or_normalizer(settings: dict) -> None:
    raw = _request(adapter=False)
    raw["settings"] = settings
    with pytest.raises(H3RequestError):
        normalize_request(raw)
    with pytest.raises(ValidationError):
        SCHEMA.validate(raw)


@pytest.mark.parametrize("case", [
    "no_video", "no_picture", "extra_picture", "extra_video", "audio_reference",
    "untyped", "continuation", "implicit_continuation", "audio_only", "separate_audio",
])
def test_adapter_media_and_branch_limits_fail_before_compile(case: str) -> None:
    raw = _request()
    if case == "no_video":
        raw["media"].pop(0)
    elif case == "no_picture":
        raw["media"].pop(1)
    elif case == "extra_picture":
        raw["media"].append({"asset": "extra.png", "role": "reference", "modality": "image"})
    elif case == "extra_video":
        raw["media"].append({"asset": "extra.mp4", "role": "reference", "modality": "video"})
    elif case == "audio_reference":
        raw["media"].append({"asset": "voice.wav", "role": "reference", "modality": "audio"})
    elif case == "untyped":
        raw["media"][0].pop("modality")
        raw["media"][0].pop("audio")
        raw["media"][0].pop("range")
        raw["media"][0]["asset"] = {"id": "performance.mp4"}
    elif case == "continuation":
        # A typed prefix continuation with an end-relative range replaces the retired switch.
        raw["media"].insert(0, {"id": "prefix", "asset": "prefix.mp4", "role": "timeline", "modality": "video",
                                "at": {"frame": 0}, "range": [0, "end"]})
    elif case == "implicit_continuation":
        raw = _request(source=True)
        raw["media"][0]["edit"] = []
    elif case == "audio_only":
        raw["media"] = [row for row in raw["media"] if row["role"] == "reference"]
        raw["media"].insert(0, {"asset": "voice.wav", "role": "timeline", "modality": "audio", "at": {"frame": 0}, "range": [0, 1]})
    elif case == "separate_audio":
        raw["media"].insert(0, {"asset": "voice.wav", "role": "timeline", "modality": "audio", "at": {"frame": 1}, "range": [0, 1]})
    if case in {"extra_picture", "extra_video", "audio_reference"}:
        # The shared limits table allows further references but marks them untested.
        normalize_request(raw)
    else:
        with pytest.raises(H3RequestError, match="character_swap_v1"):
            normalize_request(raw)


@pytest.mark.parametrize("turbo_enabled", [True, False])
@pytest.mark.parametrize("source", [False, True])
@pytest.mark.integration
def test_native_v2_compile_binds_exact_references_and_connected_lora_chain(
    tmp_path: Path, turbo_enabled: bool, source: bool,
) -> None:
    from vibecomfy.cli_loader import load_workflow_any
    raw = _request(turbo=turbo_enabled, source=source)
    raw["settings"].update({"steps": 13, "seed": 731, "sampler": "heun", "scheduler": "karras"})
    raw["settings"]["turbo"]["strength"] = 0.4
    raw["settings"]["adapter"]["strength"] = 0.7
    files = _files(tmp_path, source=source)
    prepared = _preparation(raw, files)
    compiled = compile_preparation(prepared, out_dir=tmp_path / "compiled")
    assert compiled["capabilities"]["character_swap"]["id"] == "character_swap_v1"
    normalized = normalize_request(raw)
    assert [item["asset"] for item in normalized.value["media"] if item["role"] == "timeline"] == (["baseline.mp4"] if source else [])
    assert compiled["request_digest"] == normalized.digest
    assert compiled["workflow_inputs"]["scheduler"] == "karras"
    assert {key: compiled["workflow_inputs"][key] for key in ("steps", "seed", "sampler")} == {
        "steps": 13, "seed": 731, "sampler": "heun",
    }
    assert compiled["workflow_inputs"].get("guidance") == (0.4 if turbo_enabled else None)
    assert ("guidance" in compiled["workflow_inputs"]) is turbo_enabled
    assert compiled["effective_configuration"]["adapter"] == {
        "id": "character_swap_v1",
        "repository": "akatz-ai/MiniMax-H3-Character-Swap-LoRA",
        "revision": CHARACTER_SWAP_REVISION,
        "filename": CHARACTER_SWAP_FILENAME,
        "sha256": CHARACTER_SWAP_SHA256,
        "strength": 0.7,
        "asset": compiled["effective_configuration"]["adapter"]["asset"],
    }
    assert {
        key: compiled["effective_configuration"]["adapter"]["asset"].get(key)
        for key in ("name", "url", "subdir", "sha256", "hf_revision")
    } == {
        "name": CHARACTER_SWAP_FILENAME,
        "url": "https://huggingface.co/akatz-ai/MiniMax-H3-Character-Swap-LoRA/resolve/"
              "62407e0cc8089c363abd9ce4b0b27662abb237af/h3_character_swap_pro4500_1000.safetensors",
        "subdir": "loras",
        "sha256": CHARACTER_SWAP_SHA256,
        "hf_revision": CHARACTER_SWAP_REVISION,
    }
    connected = {row["name"]: row for row in compiled["effective_configuration"]["connected_model_assets"]}
    assert CHARACTER_SWAP_FILENAME in connected
    assert (PIKA_REF2VA_FILENAME in connected) is turbo_enabled
    assert compiled["effective_configuration"]["turbo"]["enabled"] is turbo_enabled
    assert (compiled["effective_configuration"]["turbo"]["asset"] is not None) is turbo_enabled


    assert compiled["capabilities"]["reference_tags"] == {"video": "<Video 1>", "image": "<Picture 1>"}
    assert compiled["capabilities"]["source_audio"].startswith("preserved by existing composition")
    assert compiled["managed_assets"]["manifest"]["workflow_inputs"]["video_reference_0"]

    workflow = load_workflow_any(compiled["workflow"]["workflow.py"]["path"])
    api = workflow.compile("api", run_inputs=compiled["workflow_inputs"])
    target = next(row for row in api.values() if row["class_type"] == "MiniMaxH3ReferenceToVideo")
    assert target["inputs"]["ref_videos.ref_video_0"]
    assert target["inputs"]["ref_images.ref_image_0"]
    video_loader = api[target["inputs"]["ref_videos.ref_video_0"][0]]
    assert video_loader["class_type"] == "VHS_LoadVideoFFmpeg"
    assert video_loader["inputs"]["start_time"] == 1
    assert video_loader["inputs"]["frame_load_cap"] == 48
    by_class = {row["class_type"]: row["inputs"] for row in api.values()}
    assert by_class["ModelAttentionBackend"]["attention"] == "comfy kitchen attention"
    loras = [row["inputs"]["lora_name"] for row in api.values() if row["class_type"] == "LoraLoaderModelOnly"]
    assert loras == ([CHARACTER_SWAP_FILENAME, PIKA_REF2VA_FILENAME] if turbo_enabled else [CHARACTER_SWAP_FILENAME])
    character = next(row for row in api.values() if row["inputs"].get("lora_name") == CHARACTER_SWAP_FILENAME)
    assert character["inputs"]["strength_model"] == 0.7
    assert by_class["BasicScheduler"]["scheduler"] == "karras"
    assert by_class["BasicScheduler"]["steps"] == 13
    assert by_class["RandomNoise"]["noise_seed"] == 731
    assert by_class["KSamplerSelect"]["sampler_name"] == "heun"
    if turbo_enabled:
        turbo_node = next(row for row in api.values() if row["inputs"].get("lora_name") == PIKA_REF2VA_FILENAME)
        assert turbo_node["inputs"]["strength_model"] == 0.4
    assert workflow.validate().ok


@pytest.mark.integration
def test_native_v2_compile_uses_only_the_selected_synthetic_boundary_digest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import vibecomfy  # noqa: F401  (a sibling checkout; compile loads it lazily)
    from astrid.packs.h3_av.shared import generation

    synthetic_digest = "a1" * 32
    monkeypatch.setattr(generation, "character_swap_asset_sha256", lambda: synthetic_digest)
    raw = _request(turbo=False, source=False)
    raw["settings"]["adapter"]["strength"] = 0.7
    compiled = compile_preparation(
        _preparation(raw, _files(tmp_path)),
        out_dir=tmp_path / "compiled-synthetic-model-boundary",
    )

    assert compiled["effective_configuration"]["adapter"]["sha256"] == synthetic_digest
    assert compiled["effective_configuration"]["adapter"]["asset"]["sha256"] == synthetic_digest
    connected = {
        row["name"]: row
        for row in compiled["effective_configuration"]["connected_model_assets"]
    }
    assert connected[CHARACTER_SWAP_FILENAME]["sha256"] == synthetic_digest
    assert connected[CHARACTER_SWAP_FILENAME]["hf_revision"] == CHARACTER_SWAP_REVISION




@pytest.mark.integration
def test_character_swap_rejects_spatial_and_channel_specific_composition_before_execution(tmp_path: Path) -> None:
    import vibecomfy  # noqa: F401  (a sibling checkout; compile loads it lazily)
    raw = _request(source=True)
    raw["media"][0]["edit"][0]["mask"] = {"rectangle": [0, 0, 0.5, 0.5]}
    with pytest.raises(CompilationError, match="integer pixel coordinates"):
        compile_preparation(_preparation(raw, _files(tmp_path, source=True)), out_dir=tmp_path / "regional")

    raw = _request(source=True)
    raw["media"][0]["edit"].append({"stream": "audio", "during": [0, 1], "channels": "voice", "action": "generate"})
    with pytest.raises(CompilationError, match="channel-specific audio"):
        compile_preparation(_preparation(raw, _files(tmp_path, source=True)), out_dir=tmp_path / "voice-only")


@pytest.mark.ffmpeg
def test_character_swap_preserve_only_publishes_authoritative_source_bytes(tmp_path: Path) -> None:

    from astrid.packs.h3_av.shared.compose import compose_candidate
    from astrid.packs.h3_av.shared.prepare import prepare_request
    from astrid.packs.h3_av.shared.verify import verify_candidate

    files = _files(tmp_path, source=True)
    source = tmp_path / "source.mkv"
    files["baseline.mp4"] = source
    generated = tmp_path / "model-output.mkv"
    for path, color, tone in ((source, "blue", 440), (generated, "red", 880)):
        subprocess.run(
            [
                "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                "-f", "lavfi", "-i", f"color=c={color}:s=1024x576:r=24:d=1",
                "-f", "lavfi", "-i", f"sine=frequency={tone}:sample_rate=48000:duration=1",
                "-map", "0:v:0", "-map", "1:a:0", "-c:v", "ffv1", "-pix_fmt", "yuv420p",
                "-c:a", "pcm_s16le", "-shortest", str(path),
            ],
            check=True,
            capture_output=True,
        )

    raw = _request(source=True)
    raw["media"][0]["edit"][0]["action"] = "preserve"
    request = normalize_request(raw)
    preparation = prepare_request(
        request,
        asset_map={asset: str(path) for asset, path in files.items()},
    )
    assert preparation["mask_schedule"]["source_protected"] is True
    assert preparation["mask_schedule"]["video"]["generated_intervals"] == []
    assert preparation["mask_schedule"]["audio"]["generated_intervals"] == []

    composition = compose_candidate(
        preparation=preparation,
        generated=generated,
        source=source,
        out_dir=tmp_path / "preserve-only",
    )
    verification = verify_candidate(
        preparation=preparation,
        composition=composition,
        source=source,
    )

    candidate = Path(composition["candidate"]["path"])
    assert composition["composition"]["method"] == "h3-source-preservation-v1"
    assert candidate.read_bytes() == source.read_bytes()
    assert verification["preservation"]["status"] == "exact_whole_file_match"


@pytest.mark.integration
def test_character_swap_compilation_accepts_resolved_image_mask_asset(tmp_path: Path) -> None:
    import vibecomfy  # noqa: F401  (a sibling checkout; compile loads it lazily)
    from PIL import Image

    raw = _request(source=True)
    raw["media"][0]["edit"][0]["mask"] = {"asset": "region.png"}
    files = _files(tmp_path, source=True)
    mask = tmp_path / "region.png"
    Image.new("L", (64, 64), 255).save(mask)
    files["region.png"] = mask

    compiled = compile_preparation(
        _preparation(raw, files),
        out_dir=tmp_path / "regional-mask-asset",
    )

    assert compiled["capabilities"]["source_binding"] == "source_video"
    assert compiled["workflow_inputs"]["reference_0"]


def test_silent_timeline_source_does_not_claim_an_audio_baseline(monkeypatch, tmp_path: Path) -> None:
    from astrid.packs.h3_av.shared import prepare as prepare_module

    raw = _request(source=True)
    files = _files(tmp_path, source=True)
    request = normalize_request(raw)
    monkeypatch.setattr(prepare_module, "_video_stream_types", lambda _path: {"video"})
    asset_map = {asset: str(path) for asset, path in files.items()}
    prepared = prepare_module.prepare_request(request, asset_map=asset_map)
    audio = prepared["mask_schedule"]["audio"]
    assert audio["baseline_intervals"] == []
    assert audio["generated_intervals"] == [[0.0, 1.0]]
    assert audio["protected_intervals"] == []

    raw["media"][0]["edit"].append({
        "stream": "audio", "during": [0, 1], "action": "preserve",
    })
    with pytest.raises(prepare_module.PreparationError, match="audio preserve edit has no source audio coverage"):
        prepare_module.prepare_request(normalize_request(raw), asset_map=asset_map)
















@pytest.mark.parametrize("streams", [set(), {"audio"}])
def test_character_swap_timeline_without_video_fails_before_permissions(monkeypatch, tmp_path: Path, streams: set[str]) -> None:
    from astrid.packs.h3_av.shared import prepare as prepare_module
    from astrid.packs.h3_av.shared.errors import PreparationError
    monkeypatch.setattr(prepare_module, "_video_stream_types", lambda _path: streams)
    with pytest.raises(PreparationError, match="contains no video stream"):
        prepare_module.prepare_request(normalize_request(_request(source=True)), asset_map={name: str(path) for name, path in _files(tmp_path, source=True).items()})


def test_character_swap_inspection_requires_available_probe(monkeypatch, tmp_path: Path) -> None:
    from astrid.packs.h3_av.shared import prepare as prepare_module
    from astrid.packs.h3_av.shared.errors import PreparationError
    monkeypatch.setattr(prepare_module.shutil, "which", lambda _name: None)
    with pytest.raises(PreparationError, match="requires ffprobe"):
        prepare_module._video_stream_types(tmp_path / "source.mp4")


def test_masked_route_binds_mixed_reference_occurrences(tmp_path):
    from vibecomfy.cli_loader import load_workflow_any
    raw = _request(adapter=False, source=True)
    raw["prompt"] = "Use <Picture 1>, <Video 1>, <Audio 1>, and <Audio 2>."
    raw["media"][1]["audio"] = True
    raw["media"].append({"id": "voice", "asset": "voice.wav", "role": "reference", "modality": "audio"})
    request = normalize_request(raw)
    files = _real_adapter_files(raw, tmp_path)
    compiled = _compile_admitted_request(request, files, tmp_path / "out")
    rows = compiled["capabilities"]["conditioning"]
    assert [(row["occurrence"], row["tag"]) for row in rows] == [
        (request.value["media"][2]["occurrence_id"], "<Picture 1>"),
        (request.value["media"][1]["occurrence_id"], "<Video 1>"),
        (request.value["media"][3]["occurrence_id"], "<Audio 2>"),
    ]
    assert rows[1]["input_binding"]["soundtrack"]["tag"] == "<Audio 1>"
    workflow = load_workflow_any(compiled["workflow"]["workflow.py"]["path"])
    api = workflow.compile("api", run_inputs=compiled["workflow_inputs"])
    target = next(node for node in api.values() if node["class_type"] == "MiniMaxH3ReferenceToVideo")
    assert target["inputs"]["ref_video_audios.ref_video_audio_0"] == [target["inputs"]["ref_videos.ref_video_0"][0], 2]
    for port, cls, binding, field in (("ref_images.ref_image_0", "LoadImage", "reference_0", "image"),
                                      ("ref_videos.ref_video_0", "VHS_LoadVideoFFmpeg", "video_reference_0", "video"),
                                      ("ref_audios.ref_audio_0", "LoadAudio", "audio_reference_0", "audio")):
        loader = api[target["inputs"][port][0]]
        if cls == "LoadAudio":
            assert loader["class_type"] == "TrimAudioDuration"
            assert loader["inputs"]["start_index"] == 0.0
            assert loader["inputs"]["duration"] == 2.0
            loader = api[loader["inputs"]["audio"][0]]
        assert loader["class_type"] == cls
        assert loader["inputs"][field] == compiled["workflow_inputs"][binding]
    assert target["inputs"]["prompt"] == raw["prompt"]


def test_masked_route_missing_reference_fails_closed(tmp_path, valid_h3_av_source):
    from astrid.packs.h3_av.shared.compile import compile_job
    from astrid.packs.h3_av.shared.prepare import prepare_request

    request = normalize_request(_request(adapter=False, source=True))
    public = prepare_request(request, asset_map={"baseline.mp4": str(valid_h3_av_source)})
    with pytest.raises(CompilationError) as public_error:
        compile_preparation(public, out_dir=tmp_path / "public")
    assert str(public_error.value) == "preparation is not eligible for runtime submission"

    files = _files(tmp_path, source=True)
    prepared = prepare_request(request, asset_map={name: str(path) for name, path in files.items()})
    prepared["assets"] = [row for row in prepared["assets"] if row["asset"] != "performance.mp4"]
    bindings = {key: prepared[key] for key in ("assets", "occurrence_bindings", "request_digest")}
    for compile_call in (
        lambda: compile_preparation(prepared, out_dir=tmp_path / "prepared-defence"),
        lambda: compile_job(prepared["job"], bindings, tmp_path / "job-defence"),
    ):
        with pytest.raises(CompilationError) as compiler_error:
            compile_call()
        assert str(compiler_error.value) == "occurrence 'occurrence-2' prepared asset is unresolved"


def test_character_swap_with_pixel_rectangle_binds_adapter_and_mask(tmp_path, monkeypatch):
    from vibecomfy.cli_loader import load_workflow_any
    from astrid.packs.h3_av.shared import generation
    raw = _request(source=True)
    raw["media"][0]["edit"][0]["mask"] = {"rectangle": [0, 0, 128, 128]}
    request = normalize_request(raw)
    files = _real_adapter_files(raw, tmp_path)
    seen = []
    original = generation.build_generation_workflow
    def capture(inputs):
        seen.append(inputs)
        return original(inputs)
    monkeypatch.setattr(generation, "build_generation_workflow", capture)
    compiled = _compile_admitted_request(request, files, tmp_path / "out")
    job = seen[0]
    assert job.model["adapter"]["id"] == "character_swap_v1"
    assert job.model["adapter"]["strength"] == 1
    assert job.placed[0]["occurrence_id"] == request.value["media"][0]["occurrence_id"]
    assert job.grants[0]["stream"] == "video"
    assert job.grants[0]["interval"] == [0, 1]
    assert job.grants[0]["source_occurrence"] == job.placed[0]["occurrence_id"]
    assert job.grants[0]["region_raster"]["input_binding"] == "mask_0"
    assert job.grants[0]["strength"] == 1
    assert job.grants[0]["seed"] == request.value["settings"]["seed"]
    assert set(job.grants[0]["references"]) == {request.value["media"][1]["occurrence_id"], request.value["media"][2]["occurrence_id"]}
    workflow = load_workflow_any(compiled["workflow"]["workflow.py"]["path"])
    api = workflow.compile("api", run_inputs=compiled["workflow_inputs"])
    adapter = next(node for node in api.values() if node["class_type"] == "LoraLoaderModelOnly" and node["inputs"]["lora_name"] == CHARACTER_SWAP_FILENAME)
    mask = next(node for node in api.values() if node["class_type"] == "H3V2VGranularFractionalDenoise")
    assert adapter["inputs"]["strength_model"] == 1.0
    assert api[mask["inputs"]["source_mask"][0]]["class_type"] == "LoadImageMask"
    assert compiled["workflow_inputs"]["mask_0"]


def test_full_frame_character_swap_uses_only_selected_guides(tmp_path):
    from vibecomfy.cli_loader import load_workflow_any
    raw = _request(source=True)
    raw["media"][0]["edit"][0]["guides"] = ["performance", "replacement"]
    raw["media"].append({"id": "unused", "asset": "unused.png", "role": "reference", "modality": "image"})
    request = normalize_request(raw)
    assets = _real_adapter_files(raw, tmp_path)
    compiled = _compile_admitted_request(request, assets, tmp_path / "out")
    caps = compiled["capabilities"]
    assert caps["references"] == 2
    assert caps["reference_modality_counts"] == {"image": 1, "video": 1, "audio": 0}
    assert [row["occurrence"] for row in caps["conditioning"]] == [request.value["media"][2]["occurrence_id"], request.value["media"][1]["occurrence_id"]]
    assert "reference_1" not in compiled["workflow_inputs"]
    workflow = load_workflow_any(compiled["workflow"]["workflow.py"]["path"])
    api = workflow.compile("api", run_inputs=compiled["workflow_inputs"])
    target = next(node for node in api.values() if node["class_type"] == "MiniMaxH3ReferenceToVideo")
    assert "ref_images.ref_image_0" in target["inputs"]
    assert "ref_images.ref_image_1" not in target["inputs"]
    assert "ref_videos.ref_video_0" in target["inputs"]


def test_character_swap_refuses_differing_full_frame_guide_sets(tmp_path):
    raw = _request(source=True)
    raw["media"][0]["edit"][0]["guides"] = ["performance", "replacement"]
    raw["media"].append({"id": "unused", "asset": "unused.png", "role": "reference", "modality": "image"})
    raw["media"][0]["edit"].append({"stream": "video", "during": [0, 1], "mask": {"full_frame": True}, "guides": ["performance", "unused"]})
    request = normalize_request(raw)
    with pytest.raises(CompilationError, match="different reference sets"):
        _compile_admitted_request(request, _real_adapter_files(raw, tmp_path), tmp_path / "out")


def test_masked_character_swap_requires_bound_video_not_merely_declared(tmp_path):
    raw = _request(source=True)
    raw["media"][0]["edit"][0].update(mask={"rectangle": [0, 0, 128, 128]}, guides=["replacement"])
    raw["prompt"] = "Replace the character using <Picture 1>."
    request = normalize_request(raw)
    assets = _real_adapter_files(raw, tmp_path)
    with pytest.raises(CompilationError, match="effective references.*video.*image"):
        _compile_admitted_request(request, assets, tmp_path / "out")


def test_character_swap_refuses_differing_full_frame_grant_seeds(tmp_path):
    raw = _request(source=True)
    raw["media"][0]["edit"][0]["seed"] = 1
    raw["media"][0]["edit"].append({"stream": "video", "during": [0, 1], "mask": {"full_frame": True}, "seed": 2})
    request = normalize_request(raw)
    with pytest.raises(CompilationError, match="different seeds"):
        _compile_admitted_request(request, _real_adapter_files(raw, tmp_path), tmp_path / "out")


def test_character_swap_explicit_default_strength_preserves_default_graph(tmp_path):
    raw = _request(source=True)
    assets = _real_adapter_files(raw, tmp_path)
    omitted = _compile_admitted_request(normalize_request(raw), assets, tmp_path / "omitted")
    raw["media"][0]["edit"][0]["strength"] = 1
    explicit = _compile_admitted_request(normalize_request(raw), assets, tmp_path / "explicit")
    assert omitted["workflow"]["workflow.py"]["sha256"] == explicit["workflow"]["workflow.py"]["sha256"]
    assert omitted["workflow_inputs"] == explicit["workflow_inputs"]


def test_masked_character_swap_refuses_prompt_tag_for_unselected_video(tmp_path):
    raw = _request(source=True)
    raw["media"][0]["edit"][0].update(mask={"rectangle": [0, 0, 128, 128]}, guides=["replacement"])
    request = normalize_request(raw)
    assets = _real_adapter_files(raw, tmp_path)
    with pytest.raises(CompilationError, match="prompt reference tag <Video 1> has no effective binding"):
        _compile_admitted_request(request, assets, tmp_path / "out")

@pytest.mark.parametrize("size", [(1024, 576), (512, 288), (768, 448)])
def test_character_swap_canvas_is_emitted(tmp_path, size):
    from vibecomfy.cli_loader import load_workflow_any
    raw = _request()
    raw["output"] = {"size": list(size)}
    compiled = compile_preparation(_preparation(raw, _files(tmp_path)), out_dir=tmp_path / "out")
    api = load_workflow_any(compiled["workflow"]["workflow.py"]["path"]).compile("api", run_inputs=compiled["workflow_inputs"])
    sized = [(row["class_type"], key, value) for row in api.values() for key, value in row["inputs"].items() if key in ("width", "height")]
    assert sorted(sized) == sorted([("MiniMaxH3ReferenceToVideo", "width", size[0]), ("MiniMaxH3ReferenceToVideo", "height", size[1])])
    assert compiled["size"] == {"width": size[0], "height": size[1]}



def test_source_backed_selected_guide_order_is_provisional_until_compiled(tmp_path):
    from PIL import Image
    from astrid.packs.h3_av.shared.prepare import prepare_request

    raw = _request(source=True)
    raw["media"].append({"id": "other", "asset": "other.png", "role": "reference", "modality": "image"})
    raw["media"][0]["edit"][0]["guides"] = ["other", "replacement", "performance"]
    files = _files(tmp_path, source=True)
    files["other.png"] = tmp_path / "other.png"
    Image.new("RGB", (64, 64), color="blue").save(files["other.png"])
    request = normalize_request(raw)
    prepared = prepare_request(request, asset_map={name: str(path) for name, path in files.items()})
    assert all(row["tag"] is None and row["slot"] is None and
               row["binding_status"] == "provisional_until_lowering"
               for row in prepared["conditioning_measurements"])
    compiled = compile_preparation(prepared, out_dir=tmp_path / "compiled")
    rows = compiled["capabilities"]["conditioning"]
    assert [(row["occurrence"], row["tag"]) for row in rows] == [
        (request.value["media"][3]["occurrence_id"], "<Picture 1>"),
        (request.value["media"][2]["occurrence_id"], "<Picture 2>"),
        (request.value["media"][1]["occurrence_id"], "<Video 1>"),
    ]


def test_character_swap_unresolved_reference_modality_fails_with_compilation_error(tmp_path):
    from astrid.packs.h3_av.shared.compile import compile_job
    from astrid.packs.h3_av.shared.errors import PreparationError
    from astrid.packs.h3_av.shared.prepare import prepare_request

    raw = _request(source=True)
    raw["media"].append({"id": "unknown", "asset": "unknown", "role": "reference"})
    request = normalize_request(raw)
    with pytest.raises(PreparationError, match="unresolved modality") as public_error:
        _compile_admitted_request(request, {}, tmp_path / "public")
    assert str(public_error.value) == "conditioning occurrence 'occurrence-4' has unresolved modality; declare image, video, or audio"

    files = _files(tmp_path, source=True)
    prepared = prepare_request(normalize_request(_request(source=True)),
                               asset_map={name: str(path) for name, path in files.items()})
    prepared["job"]["conditioning"][0]["modality"] = None
    bindings = {key: prepared[key] for key in ("assets", "occurrence_bindings", "request_digest")}
    with pytest.raises(CompilationError) as compiler_error:
        compile_job(prepared["job"], bindings, tmp_path / "compiler-defence")
    assert str(compiler_error.value) == "occurrence 'occurrence-2' has no resolved modality"


@pytest.mark.parametrize("field", ["channels", "hard", "audio", "modality"])
def test_resolved_job_seals_lowering_discriminators_and_reloads(field):
    """Requests with different loader or permission semantics cannot share a job."""
    import copy

    from astrid.packs.h3_av.shared.prepare import (
        PreparationError, _resolve_v2_job_times, _resolved_job, validate_resolved_job,
    )
    from astrid.packs.h3_av.shared.request_v2 import json_times

    raw = {
        "version": 2, "prompt": "A person speaks.", "duration": 1,
        "media": [{"id": "clip", "asset": "clip", "role": "timeline", "modality": "video",
                   "at": {"frame": 0}, "range": [0, 1],
                   "edit": [{"stream": "audio", "during": [0, 1], "channels": "all"}]},
                  {"id": "reference", "asset": "clip", "role": "reference", "modality": "video",
                   "range": [0, 1], "audio": True}],
    }
    assets = [{"asset": "clip", "sha256": "a" * 64, "status": "resolved"}]
    measurements = {"a" * 64: {"tracks": [
        {"stream": "video", "duration": 1, "index": 0},
        {"stream": "audio", "duration": 1, "index": 1, "channels": 2},
    ]}}
    if field == "modality":
        raw["duration"] = "5/24"
        raw["media"] = [{"id": "clip", "asset": "clip", "role": "timeline",
                         "modality": "video", "at": {"frame": 0}}]
        measurements["a" * 64]["tracks"] = [{"stream": "video", "duration": "5/24", "index": 0}]

    changed = copy.deepcopy(raw)
    if field == "channels":
        changed["media"][0]["edit"][0][field] = "voice"
    elif field == "hard":
        changed["media"][0][field] = True
    elif field == "audio":
        changed["media"][1][field] = False
    else:
        changed["media"][0][field] = "image"

    sealed = []
    for document in (raw, changed):
        intent = normalize_request(document)
        resolved = _resolve_v2_job_times(intent, assets, measurements)
        envelope = _resolved_job(intent, resolved, assets, measurements, None)
        restored = json.loads(json.dumps(json_times({**envelope, "assets": assets})))
        validate_resolved_job(restored)
        assert restored["job"] == envelope["job"]
        sealed.append(restored)

    assert sealed[0]["job"] != sealed[1]["job"]
    assert sealed[0]["job_digest"] != sealed[1]["job_digest"]

    # Optional authored fields retain their existing normalized defaults.
    defaulted = copy.deepcopy(raw)
    if field == "channels":
        defaulted["media"][0]["edit"][0].pop(field)
    elif field == "hard":
        defaulted["media"][0][field] = False
    elif field == "audio":
        defaulted["media"][1].pop(field)
    else:
        defaulted["media"][0].pop(field)
    intent = normalize_request(defaulted, asset_modalities={"clip": "video"})
    resolved = _resolve_v2_job_times(intent, assets, measurements)
    assert _resolved_job(intent, resolved, assets, measurements, None)["job"] == sealed[0]["job"]

    # A sealed row without its discriminator must not acquire an invented default.
    from astrid.packs.h3_av.shared.stages import stable_digest
    legacy = copy.deepcopy(sealed[0])
    rows = legacy["job"]["grants"] if field == "channels" else (
        legacy["job"]["conditioning"] if field == "audio" else legacy["job"]["placed"])
    for row in rows:
        row.pop(field, None)
    legacy["job_digest"] = stable_digest({key: legacy[key] for key in
        ("job", "occurrence_bindings", "measurements", "intent", "intent_digest")})
    before = copy.deepcopy(legacy)
    with pytest.raises(PreparationError, match=f"missing required field {field}"):
        validate_resolved_job(legacy)
    from astrid.packs.h3_av.shared.compile import compile_job
    with pytest.raises(CompilationError, match=f"missing required field {field}"):
        compile_job(legacy["job"], {"assets": assets}, "unused-incomplete-job")
    assert legacy == before

    tampered = copy.deepcopy(sealed[0])
    if field in {"hard", "modality"}:
        tampered["job"]["placed"][0][field] = sealed[1]["job"]["placed"][0][field]
    elif field == "audio":
        tampered["job"]["conditioning"][0][field] = False
    else:
        tampered["job"]["grants"][0][field] = "voice"
    with pytest.raises(PreparationError, match="resolved job or occurrence bindings digest mismatch"):
        validate_resolved_job(tampered)


def test_resolved_job_retains_authored_seed_equal_to_global(tmp_path):
    from astrid.packs.h3_av.shared.compile import compile_job
    from astrid.packs.h3_av.shared.prepare import prepare_request

    files = _files(tmp_path, source=True)
    raw = _request(source=True)
    ordinary = prepare_request(normalize_request(raw), asset_map={key: str(path) for key, path in files.items()})
    raw["media"][0]["edit"][0]["seed"] = ordinary["job"]["sampling"]["seed"]
    explicit = prepare_request(normalize_request(raw), asset_map={key: str(path) for key, path in files.items()})
    assert explicit["job"]["grants"][0]["seed"] == ordinary["job"]["grants"][0]["seed"]
    assert ordinary["job"]["grants"][0]["seed_authored"] is False
    assert explicit["job"]["grants"][0]["seed_authored"] is True
    assert explicit["job"] != ordinary["job"]
    bindings = {key: explicit[key] for key in ("assets", "occurrence_bindings", "request_digest")}
    with pytest.raises(CompilationError, match="does not bind per-operation strength or seed"):
        compile_job(explicit["job"], bindings, tmp_path / "explicit")
    result = compile_job(ordinary["job"], {key: ordinary[key] for key in bindings}, tmp_path / "ordinary")
    assert result["capabilities"]["character_swap"]["id"] == "character_swap_v1"


@pytest.mark.ffmpeg
def test_resolved_job_retains_authored_continuation_strength(tmp_path):
    from astrid.packs.h3_av.shared.compile import compile_job
    from astrid.packs.h3_av.shared.prepare import prepare_request
    from tests.packs.h3_av.test_native_v2_contract import _av

    source = tmp_path / "source.mkv"
    _av(source, frames=42, color="blue", frequency=440)
    raw = {"version": 2, "prompt": "Continue", "duration": 2,
           "media": [{"asset": "source", "role": "timeline", "modality": "video",
                      "at": {"frame": 0}, "range": [0, 1.75],
                      "edit": [{"stream": "audio", "during": [1.75, 2]}]}]}
    ordinary = prepare_request(normalize_request(raw), asset_map={"source": str(source)})
    raw["media"][0]["edit"][0]["strength"] = 1
    explicit = prepare_request(normalize_request(raw), asset_map={"source": str(source)})
    assert ordinary["job"]["grants"][0]["strength_authored"] is False
    assert explicit["job"]["grants"][0]["strength_authored"] is True
    assert explicit["job"] != ordinary["job"]
    bindings = {key: explicit[key] for key in ("assets", "occurrence_bindings", "request_digest")}
    with pytest.raises(CompilationError, match=r"prefix continuation does not support media\[\]\.edit\[\]\.strength or media\[\]\.edit\[\]\.seed; remove those controls or use separate jobs\."):
        compile_job(explicit["job"], bindings, tmp_path / "explicit")
    result = compile_job(ordinary["job"], {key: ordinary[key] for key in bindings}, tmp_path / "ordinary")
    assert result["capabilities"]["source_binding"] == "source_video"
    from vibecomfy.cli_loader import load_workflow_any
    graph = load_workflow_any(result["workflow"]["workflow.py"]["path"]).compile("api", run_inputs=result["workflow_inputs"])
    context_id, context = next((key, row) for key, row in graph.items()
                               if row["class_type"] == "MiniMaxH3ExistingVideoMaskedContext")
    timing = result["continuation_timing"]
    assert context["inputs"]["context_length"] == timing["context_frames"] == 39
    assert context["inputs"]["audio_feather_ticks"] == 8
    assert (timing["source_frames"], timing["requested_new_frames"], timing["raw_extension_frames"]) == (42, 6, 56)
    assert any(row["class_type"] == "SamplerCustomAdvanced"
               and row["inputs"]["latent_image"] == [context_id, 0] for row in graph.values())


@pytest.mark.ffmpeg
def test_character_swap_full_frame_fixed_audio_enters_paired_source_latent(tmp_path):
    from vibecomfy.cli_loader import load_workflow_any
    from astrid.packs.h3_av.shared.prepare import prepare_request

    files = _files(tmp_path, source=True)
    voice = tmp_path / "voice.wav"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                    "sine=frequency=880:sample_rate=48000:duration=1", "-ac", "1",
                    "-c:a", "pcm_s16le", str(voice)], check=True, capture_output=True)
    files["voice"] = voice
    raw = _request(source=True)
    raw["media"].append({"id": "voice", "asset": "voice", "role": "reference", "modality": "audio"})
    raw["media"][0]["edit"].append({"stream": "audio", "during": [0, 0.5], "guides": ["voice"]})
    prepared = prepare_request(normalize_request(raw), asset_map={key: str(path) for key, path in files.items()})
    result = compile_preparation(prepared, out_dir=tmp_path / "compiled")
    graph = load_workflow_any(result["workflow"]["workflow.py"]["path"]).compile("api", run_inputs=result["workflow_inputs"])
    source = next(row for row in graph.values() if row["class_type"] == "H3V2VGranularFractionalDenoise")
    audio = graph[source["inputs"]["source_audio"][0]]
    if audio["class_type"] == "AudioConcat":
        padding = graph[audio["inputs"]["audio2"][0]]
        assert padding["class_type"] == "EmptyAudio"
        audio = graph[audio["inputs"]["audio1"][0]]
    assert audio["class_type"] == "LoadAudio"
    assert audio["inputs"]["audio"] == result["workflow_inputs"]["source_audio_prepared"]
    assert source["inputs"]["audio_strength"] == 0
    assert sum(row["class_type"] == "SamplerCustomAdvanced" for row in graph.values()) == 1


def test_compile_job_seals_mask_bytes_against_mutable_asset_records(tmp_path):
    from PIL import Image
    from astrid.packs.h3_av.shared.compile import compile_job
    from astrid.packs.h3_av.shared.prepare import PreparationError, prepare_request, validate_resolved_job

    files = _files(tmp_path, source=True)
    mask = tmp_path / "mask.png"
    Image.new("L", (1024, 576), 255).save(mask)
    files["mask"] = mask
    raw = _request(source=True, adapter=False)
    raw["media"][0]["edit"][0]["mask"] = {"asset": "mask"}
    prepared = prepare_request(normalize_request(raw), asset_map={key: str(path) for key, path in files.items()})
    grant = prepared["job"]["grants"][0]
    assert grant["region"]["asset"] == "mask"
    assert grant["region_sha256"] == hashlib.sha256(mask.read_bytes()).hexdigest()
    validate_resolved_job(prepared)
    bindings = {key: prepared[key] for key in ("assets", "occurrence_bindings", "request_digest")}
    assert compile_job(prepared["job"], bindings, tmp_path / "unchanged")["status"] == "compiled"

    # An attacker can update the mutable locator record as well as the file;
    # neither update grants authority to change the sealed regional permission.
    Image.new("L", (1024, 576), 0).save(mask)
    record = next(row for row in prepared["assets"] if row["asset"] == "mask")
    record.update(sha256=hashlib.sha256(mask.read_bytes()).hexdigest(), size=mask.stat().st_size)
    match = r"grant baseline\.edit\[0\] mask asset 'mask'.*sealed digest"
    with pytest.raises(PreparationError, match=match):
        validate_resolved_job(prepared)
    with pytest.raises(CompilationError, match=match):
        compile_job(prepared["job"], bindings, tmp_path / "changed")


def test_sealed_character_swap_keeps_channel_specific_audio_refusal(tmp_path):
    from astrid.packs.h3_av.shared.prepare import prepare_request

    files = _files(tmp_path, source=True)
    raw = _request(source=True)
    raw["media"][0]["edit"].append({"stream": "audio", "during": [0, 1], "channels": "voice"})
    prepared = prepare_request(normalize_request(raw), asset_map={key: str(path) for key, path in files.items()})
    with pytest.raises(CompilationError, match="channel-specific audio"):
        compile_preparation(prepared, out_dir=tmp_path / "compiled")


@pytest.mark.ffmpeg
def test_bound_static_mask_survives_original_move_and_recompile(tmp_path):
    from PIL import Image
    from astrid.packs.h3_av.shared.compile import compile_job
    from astrid.packs.h3_av.shared.compose import compose_candidate
    from astrid.packs.h3_av.shared.prepare import prepare_request, validate_resolved_job
    from tests.packs.h3_av.test_moving_masks import _fixtures

    source, generated = _fixtures(tmp_path)
    original = tmp_path / "small.png"
    image = Image.new("L", (2, 2), 0)
    image.putpixel((0, 0), 200)
    image.save(original)
    request = normalize_request({
        "version": 2, "prompt": "Change one quadrant", "duration": 1,
        "media": [{"asset": "source.mkv", "role": "timeline", "modality": "video",
                   "at": {"frame": 0}, "range": [0, 1],
                   "edit": [{"stream": "video", "during": [0, 1],
                             "mask": {"asset": "small.png", "threshold": 128}}]}],
    })
    prepared = prepare_request(request, asset_map={"source.mkv": str(source), "small.png": str(original)})
    frozen = (copy.deepcopy(prepared["job"]), prepared["job_digest"])
    compile_preparation(prepared, out_dir=tmp_path / "compiled")
    first_mask = next(row for row in prepared["assets"] if row.get("binding") == "permission_mask_0")
    expected = Path(first_mask["path"]).read_bytes()
    original.rename(tmp_path / "moved-small.png")
    from astrid.packs.h3_av.shared.prepare import write_preparation
    restored = json.loads(write_preparation(tmp_path / "prepared.json", prepared).read_text())
    validate_resolved_job(restored)
    compose_candidate(preparation=restored, generated=generated, source=source, out_dir=tmp_path / "composition")
    compile_preparation(restored, out_dir=tmp_path / "recompiled")
    second_mask = next(row for row in restored["assets"] if row.get("binding") == "permission_mask_0")
    assert Path(second_mask["path"]).read_bytes() == expected
    assert (restored["job"], restored["job_digest"]) == frozen

    # The original remains required if it also serves a media occurrence.
    reused = copy.deepcopy(restored)
    reused["occurrence_bindings"][0]["asset"] = "small.png"
    with pytest.raises(CompilationError, match="asset 'small.png' is not a regular file"):
        compile_job(reused["job"], {key: reused[key] for key in
                    ("assets", "occurrence_bindings", "request_digest")}, tmp_path / "reused")


def test_original_mask_tamper_before_first_compile_is_refused(tmp_path):
    from PIL import Image
    from astrid.packs.h3_av.shared.compile import compile_job
    from astrid.packs.h3_av.shared.prepare import prepare_request

    files = _files(tmp_path, source=True)
    mask = tmp_path / "mask.png"
    Image.new("L", (2, 2), 200).save(mask)
    files["mask"] = mask
    raw = _request(source=True, adapter=False)
    raw["media"][0]["edit"][0]["mask"] = {"asset": "mask", "threshold": 128}
    prepared = prepare_request(normalize_request(raw), asset_map={key: str(path) for key, path in files.items()})
    Image.new("L", (2, 2), 0).save(mask)
    record = next(row for row in prepared["assets"] if row["asset"] == "mask")
    record.update(sha256=hashlib.sha256(mask.read_bytes()).hexdigest(), size=mask.stat().st_size)
    bindings = {key: prepared[key] for key in ("assets", "occurrence_bindings", "request_digest")}
    with pytest.raises(CompilationError, match=r"mask asset 'mask'.*sealed digest"):
        compile_job(prepared["job"], bindings, tmp_path / "changed")


def test_no_mask_compilation_preserves_sealed_job(tmp_path):
    from astrid.packs.h3_av.shared.prepare import prepare_request, validate_resolved_job

    files = _files(tmp_path, source=True)
    prepared = prepare_request(normalize_request(_request(source=True, adapter=False)),
                               asset_map={key: str(path) for key, path in files.items()})
    frozen = (copy.deepcopy(prepared["job"]), prepared["job_digest"])
    assert all((grant.get("region") or {}).get("asset") is None for grant in prepared["job"]["grants"])
    assert compile_preparation(prepared, out_dir=tmp_path / "compiled")["status"] == "compiled"
    validate_resolved_job(prepared)
    assert (prepared["job"], prepared["job_digest"]) == frozen

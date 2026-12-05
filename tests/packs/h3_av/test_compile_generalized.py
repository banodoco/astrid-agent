from __future__ import annotations

import json
from pathlib import Path

import pytest

from astrid.packs.h3_av.shared.stages import _generation_intent
from astrid.packs.h3_av.shared.compile import CompilationError, compile_preparation
from astrid.packs.h3_av.shared.prepare import PreparationError, prepare_request
from astrid.packs.h3_av.shared.request import normalize_request
from astrid.packs.vibecomfy.invocation_preflight import InvocationPreflightError, preflight_invocation


def _feature_job(tmp_path, kind):
    from tests.packs.h3_av.test_character_swap import _files, _request

    files = _files(tmp_path, source=kind == "masked")
    raw = _request(source=kind == "masked", adapter=kind == "character_swap")
    if kind == "masked":
        raw["media"][0]["edit"][0]["mask"] = {"rectangle": [0, 0, 64, 64]}
    prepared = prepare_request(normalize_request(raw), asset_map={key: str(path) for key, path in files.items()})
    return prepared["job"], {key: prepared[key] for key in ("assets", "occurrence_bindings", "request_digest")}


@pytest.mark.parametrize("kind", ["source_free", "masked", "character_swap"])
def test_compile_job_assembles_same_executable_contributions(tmp_path, monkeypatch, kind):
    from dataclasses import replace
    from vibecomfy.cli_loader import load_workflow_any
    from astrid.packs.h3_av.shared import compile as compiler, generation
    import vibecomfy.model_assets

    job, bindings = _feature_job(tmp_path, kind)
    for name in ("_compile_generation", "_compile_native_masked_edit", "_compile_character_swap_v2"):
        assert not hasattr(compiler, name)
    executed = []
    resolved = []
    resolve = vibecomfy.model_assets.resolve_referenced_assets
    def resolve_once(graph, *, registry=None, models_root=None):
        import inspect
        caller = inspect.currentframe().f_back
        resolved.append(Path(caller.f_code.co_filename))
        return resolve(graph, registry=registry, models_root=models_root)
    monkeypatch.setattr(vibecomfy.model_assets, "resolve_referenced_assets", resolve_once)
    original = generation._generation_lowerings
    def traced(callbacks):
        result = []
        for lowering in original(callbacks):
            def apply(state, lowering=lowering):
                executed.append(lowering.name)
                return lowering.apply(state)
            result.append(replace(lowering, apply=apply))
        return tuple(result)
    monkeypatch.setattr(generation, "_generation_lowerings", traced)
    compiled = compiler.compile_job(job, bindings, tmp_path / "compiled")
    assert executed == ["model", "references", "masks", "sample", "compose"]
    # VibeComfy independently validates requirements when emitting its bundle;
    # H3 resolves the shared pass once, rather than once in every contribution.
    assert sum(path.is_relative_to(Path(compiler.__file__).parent) for path in resolved) == 1
    graph = load_workflow_any(compiled["workflow"]["workflow.py"]["path"]).compile("api", run_inputs=compiled["workflow_inputs"])
    assert sum(row["class_type"] == "SamplerCustomAdvanced" for row in graph.values()) == 1
    target = next(row for row in graph.values() if row["class_type"] == "MiniMaxH3ReferenceToVideo")
    assert target["inputs"]["prompt"] == job["prompt"]
    assert "ref_images.ref_image_0" in target["inputs"]
    assert "ref_videos.ref_video_0" in target["inputs"]
    assert compiled["workflow_inputs"]["reference_0"]
    assert compiled["workflow_inputs"]["video_reference_0"]
    if kind == "masked":
        source = next(row for row in graph.values() if row["class_type"] == "H3V2VGranularFractionalDenoise")
        loader = graph[source["inputs"]["source_mask"][0]]
        assert loader["inputs"]["image"] == compiled["workflow_inputs"]["mask_0"]
    if kind == "character_swap":
        assert any(row["class_type"] == "LoraLoaderModelOnly" and row["inputs"]["lora_name"] == generation.CHARACTER_SWAP_FILENAME for row in graph.values())


@pytest.mark.parametrize("kind", ["source_free", "masked", "character_swap"])
def test_compile_job_missing_actual_mask_contribution_fails_before_emission(tmp_path, monkeypatch, kind):
    from astrid.packs.h3_av.shared import compile as compiler, generation
    import vibecomfy.workflow_bundle

    job, bindings = _feature_job(tmp_path, kind)
    original = generation._generation_lowerings
    monkeypatch.setattr(generation, "_generation_lowerings", lambda callbacks:
                        tuple(stage for stage in original(callbacks) if stage.name != "masks"))
    monkeypatch.setattr(vibecomfy.workflow_bundle, "emit_bundle", lambda *args, **kwargs: pytest.fail("emission preceded dependency resolution"))
    with pytest.raises(CompilationError, match="sample requires missing handles.*sampling_model.*sampling_latent"):
        compiler.compile_job(job, bindings, tmp_path / "compiled")
    assert not list((tmp_path / "compiled").rglob("workflow.py"))


@pytest.mark.parametrize("fixed", [False, True])
def test_continuation_refuses_prefix_audio_grants_before_artifacts(tmp_path, fixed):
    import subprocess
    from astrid.packs.h3_av.shared.compile import compile_job
    from tests.packs.h3_av.test_native_v2_contract import _av

    source = tmp_path / "source.mkv"
    _av(source, frames=42, color="blue", frequency=440)
    raw = {"version": 2, "prompt": "Continue", "duration": 2, "continuation": True,
           "media": [{"id": "prefix", "asset": "source", "role": "timeline", "modality": "video",
                      "at": {"frame": 0}, "range": [0, 1.75], "edit": [{"stream": "audio", "during": [0, 1]}]}]}
    files = {"source": str(source)}
    if fixed:
        voice = tmp_path / "voice.wav"
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                        "sine=frequency=880:sample_rate=48000:duration=1", "-ac", "1", str(voice)], check=True, capture_output=True)
        files["voice"] = str(voice)
        raw["media"].append({"id": "voice", "asset": "voice", "role": "reference", "modality": "audio"})
        raw["media"][0]["edit"][0]["guides"] = ["voice"]
    prepared = prepare_request(normalize_request(raw), asset_map=files)
    with pytest.raises(CompilationError, match=r"prefix.edit\[0\].*continuation prefix.*second job"):
        compile_job(prepared["job"], {key: prepared[key] for key in
                    ("assets", "occurrence_bindings", "request_digest")}, tmp_path / "compiled")
    assert not list((tmp_path / "compiled").rglob("*"))


def test_zero_only_grant_order_seals_the_inert_sampler_seed(tmp_path):
    import copy
    from tests.packs.h3_av.test_character_swap import _files, _request
    from vibecomfy.cli_loader import load_workflow_any
    from astrid.packs.h3_av.shared.compile import compile_job

    files = _files(tmp_path, source=True)
    jobs = []
    for first, second in ((0, 17), (17, 0)):
        raw = _request(source=True, adapter=False)
        raw["settings"]["seed"] = 99
        edit = raw["media"][0]["edit"][0]
        edit.update(mask={"rectangle": [0, 0, 64, 64]}, strength=0, seed=first)
        raw["media"][0]["edit"].append({**copy.deepcopy(edit), "seed": second})
        prepared = prepare_request(normalize_request(raw), asset_map={key: str(path) for key, path in files.items()})
        job = prepared["job"]
        assert all(grant["seed"] is None for grant in job["grants"])
        assert job["sampling"]["seed"] == first
        compiled = compile_job(job, {key: prepared[key] for key in
                    ("assets", "occurrence_bindings", "request_digest")}, tmp_path / f"compiled-{first}")
        graph = load_workflow_any(compiled["workflow"]["workflow.py"]["path"]).compile("api", run_inputs=compiled["workflow_inputs"])
        assert next(row["inputs"]["noise_seed"] for row in graph.values() if row["class_type"] == "RandomNoise") == first
        jobs.append(job)
    assert jobs[0]["grants"] == jobs[1]["grants"]
    assert jobs[0] != jobs[1]


def test_compile_job_uses_frozen_job_without_request_or_route_selection(tmp_path, monkeypatch):
    from PIL import Image
    from vibecomfy.cli_loader import load_workflow_any
    from astrid.packs.h3_av.shared import compile as compiler

    reference = tmp_path / "reference.png"
    Image.new("RGB", (64, 64), "blue").save(reference)
    preparation = prepare_request(normalize_request({
        "version": 2, "duration": 1, "prompt": "The subject in <Picture 1> waves.",
        "media": [{"id": "subject", "asset": "subject", "role": "reference", "modality": "image"}],
    }), asset_map={"subject": str(reference)})
    bindings = {key: preparation[key] for key in ("assets", "occurrence_bindings", "request_digest")}
    preparation["request"]["prompt"] = "This unsealed request must never be consulted."
    from astrid.packs.h3_av.shared import request_v2
    assert not hasattr(compiler, "branch_for")
    assert not hasattr(request_v2, "branch_for")
    result = compiler.compile_job(preparation["job"], bindings, tmp_path / "compiled")
    graph = load_workflow_any(result["workflow"]["workflow.py"]["path"]).compile("api", run_inputs=result["workflow_inputs"])
    target = next(row for row in graph.values() if row["class_type"] == "MiniMaxH3ReferenceToVideo")
    assert target["inputs"]["prompt"] == preparation["job"]["prompt"]
    assert result["request_digest"] == bindings["request_digest"]
    assert result["capabilities"]["conditioning"][0]["occurrence"] == preparation["job"]["conditioning"][0]["occurrence"]


def _assert_single_public_video(compiled: dict, *, internal_outputs: list[str]) -> None:
    persisted = json.loads(Path(compiled["manifest_path"]).read_text())
    public = persisted["capabilities"]["public_generation"]
    assert public == {
        "modality": "video",
        "selectors": [{"selector": "main-0", "ordinal": 0, "variant_key": "original", "required": True}],
        "internal_outputs": internal_outputs,
    }
    intent = _generation_intent(persisted)
    assert intent["groups"] == [{"group_key": "main", "selectors": public["selectors"]}]


def _request(**overrides):
    value = {
        "version": 1,
        "operation": "edit",
        "source": {"asset": "source.mp4", "range": [0, 4]},
        "output": {"duration": 4},
        "content": {"prompt": "Keep the shot and replace the spoken line."},
        "changes": {
            "video": [{"during": [1, 3], "area": {"full_frame": True}, "action": "generate"}],
            "audio": [{"during": [0.5, 1.25], "action": "generate", "dialogue": "Say hello."}],
        },
        "references": [],
        "overrides": {"steps": 12, "seed": 7},
    }
    value.update(overrides)
    return normalize_request(value)


def _prepared(
    tmp_path: Path, request, *, masks: bool = False, references: bool = False,
    source_path: Path | None = None,
):
    source = source_path or (tmp_path / "source.mp4")
    if source_path is None:
        source.write_bytes(b"source-video")
    asset_map = {"source.mp4": str(source)}
    if masks:
        mask = tmp_path / "mask.png"
        from PIL import Image
        Image.new("L", (1024, 576), 255).save(mask)
        asset_map["mask.png"] = str(mask)
    if references:
        ref = tmp_path / "reference.png"
        ref.write_bytes(b"reference-image")
        asset_map["reference.png"] = str(ref)
    return prepare_request(request, asset_map=asset_map)


def _prepared_v2(tmp_path: Path, document):
    from PIL import Image
    from tests.packs.h3_av.test_native_v2_contract import _av

    source = tmp_path / "source.mkv"
    _av(source, frames=96, color="blue", frequency=440)
    mask = tmp_path / "mask.png"
    Image.new("L", (1024, 576), 255).save(mask)
    reference = tmp_path / "reference.png"
    Image.new("RGB", (32, 32), "blue").save(reference)
    return prepare_request(normalize_request(document), asset_map={
        "source.mp4": str(source), "mask.png": str(mask), "reference.png": str(reference),
    })


def _native_edit_document(*, during):
    return {"version": 2, "prompt": "Keep the shot and replace the spoken line.", "duration": 4,
            "media": [{"id": "source", "asset": "source.mp4", "role": "timeline", "modality": "video",
                       "at": {"frame": 0}, "range": [0, 4],
                       "edit": [{"stream": "video", "during": during, "mask": {"asset": "mask.png"}}]}],
            "settings": {"steps": 12, "seed": 7}}




def test_imported_v1_regional_change_binds_native_red_mask(tmp_path: Path) -> None:
    from vibecomfy.cli_loader import load_workflow_any

    compiled = compile_preparation(
        _prepared_v2(tmp_path, _native_edit_document(during=[1, 3])), out_dir=tmp_path / "compiled",
    )
    workflow = load_workflow_any(compiled["workflow"]["workflow.py"]["path"])
    api = workflow.compile("api", run_inputs=compiled["workflow_inputs"])
    mask = next(node for node in api.values() if node["class_type"] == "ImageToMask")
    assert mask["inputs"]["channel"] == "red"
    edit = next(node for node in api.values() if node["class_type"] == "H3V2VGranularFractionalDenoise")
    assert edit["inputs"]["mode"] == "spatial"
    assert edit["inputs"]["crop"] == "disabled"
    assert compiled["capabilities"]["edit_binding"]["during_frames"] == [24, 72]
    _assert_single_public_video(compiled, internal_outputs=[])


def test_native_masked_edit_source_binding_matches_worker_contract(tmp_path: Path) -> None:
    compiled = compile_preparation(
        _prepared_v2(tmp_path, _native_edit_document(during=[0, 4])), out_dir=tmp_path / "compiled",
    )
    workflow_path = compiled["workflow"]["workflow.py"]["path"]
    kwargs = {"run_inputs": compiled["workflow_inputs"], "expected_source_node": "99", "expected_source_field": "video"}

    receipt = preflight_invocation(workflow_path, **kwargs)
    assert receipt["run_inputs"]["source_video"] == compiled["workflow_inputs"]["source_video"]

    with pytest.raises(InvocationPreflightError, match="SOURCE_BINDING"):
        preflight_invocation(workflow_path, **{**kwargs, "expected_source_node": "wrong-node"})
    with pytest.raises(InvocationPreflightError, match="SOURCE_BINDING"):
        preflight_invocation(workflow_path, **{**kwargs, "expected_source_field": "wrong-field"})


@pytest.mark.parametrize("count", [0, 1, 2])
def test_native_continuation_binds_zero_one_or_two_actual_reference_slots(tmp_path: Path, count: int) -> None:
    document = {
        "version": 2, "prompt": "Continue the action without a reset.", "duration": 7,
        "continuation": True,
        "media": [{"id": "source", "asset": "source.mp4", "role": "timeline", "modality": "video",
                   "at": {"frame": 0}, "range": [0, 4]},
                  *[{"asset": "reference.png", "role": "reference", "modality": "image"}
                    for _ in range(count)]],
        "settings": {"seed": 9},
    }
    compiled = compile_preparation(_prepared_v2(tmp_path, document), out_dir=tmp_path / f"compiled-{count}")
    inputs = compiled["workflow_inputs"]
    assert inputs["prompt"] == "Continue the action without a reset."
    assert inputs["duration"] == 124 / 24
    assert inputs["source_frames"] == 96
    assert compiled["continuation_timing"]["requested_new_frames"] == 72
    assert compiled["continuation_timing"]["generated_capacity_frames"] == 85
    assert compiled["continuation_timing"]["trim_tail_frames"] == 13
    assert compiled["capabilities"]["output_contract"] == "muxed_av_full_timeline"
    _assert_single_public_video(compiled, internal_outputs=[])
    if count == 0:
        assert "reference_0" not in inputs
        assert Path(compiled["workflow"]["workflow.py"]["path"]).parent.name == "workflow-bundle"
    else:
        assert inputs["reference_0"].endswith("reference.png")
        assert inputs["reference_1"].endswith("reference.png")
        assert compiled["capabilities"]["references"] == count


def test_unsupported_capabilities_fail_before_graph_submission(tmp_path: Path) -> None:
    document = {"version": 2, "prompt": "continue", "duration": 7, "continuation": True,
                "media": [{"id": "source", "asset": "source.mp4", "role": "timeline", "modality": "video",
                           "at": {"frame": 0}, "range": [0, 4]},
                          *[{"asset": "reference.png", "role": "reference", "modality": "image"}
                            for _ in range(3)]]}
    with pytest.raises(PreparationError) as caught:
        _prepared_v2(tmp_path, document)
    assert str(caught.value) == "continuation references {'image': 2, 'video': 0, 'audio': 0}: supplied references exceed lowering slots"

    document = _native_edit_document(during=[0, 4])
    document["media"][0]["edit"][0]["mask"] = {"full_frame": True}
    document["media"].append({"asset": "reference.png", "role": "reference", "modality": "image"})
    compiled = compile_preparation(_prepared_v2(tmp_path, document), out_dir=tmp_path / "edit-refs")
    assert compiled["capabilities"]["reference_order"] == ["reference.png"]
    assert compiled["workflow_inputs"]["reference_0"].endswith("reference.png")


# Parent coverage retained during the Release-1 + Timeline merge.
def test_native_bindings_preserve_prompt_duration_masks_and_audio_intervals(tmp_path: Path) -> None:
    import subprocess
    from vibecomfy.cli_loader import load_workflow_any

    document = _native_edit_document(during=[1, 3])
    document["media"][0]["edit"][0]["mask"] = {"full_frame": True}
    document["media"][0]["edit"].append({"stream": "audio", "during": [0.5, 1.25]})
    prepared = _prepared_v2(tmp_path, document)
    compiled = compile_preparation(prepared, out_dir=tmp_path / "compiled")
    inputs = compiled["workflow_inputs"]
    api = load_workflow_any(compiled["workflow"]["workflow.py"]["path"]).compile("api", run_inputs=inputs)
    assert any(row["class_type"] == "H3V2VGranularFractionalDenoise" for row in api.values())
    assert not any("LanPaint" in row["class_type"] for row in api.values())
    assert prepared["request"]["duration"] == 4
    canvas = prepared["job"]["canvas"]
    assert canvas == {"width": 1024, "height": 576, "fps": 24, "sample_rate": 48000, "frames": 96}
    assert canvas["frames"] / canvas["fps"] == 4
    assert "Keep the shot" in inputs["prompt"]
    audio = next(row for row in prepared["job"]["grants"] if row["stream"] == "audio")
    video = next(row for row in prepared["job"]["grants"] if row["stream"] == "video")
    assert (audio["action"], audio["interval"], canvas["sample_rate"]) == ("generate", [24000, 60000], 48000)
    assert (video["action"], video["interval"], canvas["fps"]) == ("generate", [24, 72], 24)
    assert prepared["mask_schedule"]["video"]["protected_intervals"] == [[0, 1], [3, 4]]
    assert prepared["mask_schedule"]["audio"]["protected_intervals"] == [[0, 0.5], [1.25, 4]]
    assert api["audio_time_mask"]["inputs"]["video"] == inputs["audio_time_mask"]
    assert api["audio_time_mask_apply"]["class_type"] == "MiniMaxH3SetAVNoiseMask"
    mask = api[api["audio_time_mask_apply"]["inputs"]["audio_mask"][0]]
    assert mask["class_type"] == "CropMask"
    assert {key: mask["inputs"][key] for key in ("height", "width", "x", "y")} == {"height": 1, "width": 1, "x": 0, "y": 0}
    decoded_mask = api[mask["inputs"]["mask"][0]]
    assert decoded_mask["class_type"] == "ImageToMask"
    assert decoded_mask["inputs"]["channel"] == "red"
    assert decoded_mask["inputs"]["image"] == ["audio_time_mask", 0]
    sampler = next(row for row in api.values() if row["class_type"] == "SamplerCustomAdvanced")
    assert sampler["inputs"]["latent_image"] == ["audio_time_mask_apply", 0]
    def pixels(name):
        return subprocess.check_output(["ffmpeg", "-v", "error", "-i", str(tmp_path / "compiled" / name),
                                        "-vf", "scale=1:1,format=gray", "-fps_mode", "passthrough",
                                        "-f", "rawvideo", "-pix_fmt", "gray", "-"])
    assert pixels("bounded-mask.mkv") == bytes(24) + bytes([255]) * 48 + bytes(24)
    assert pixels("audio-time-mask.mkv") == bytes(12) + bytes([255]) * 18 + bytes(77)
    assert compiled["capabilities"]["output_contract"] == "muxed_av_full_timeline"
    _assert_single_public_video(compiled, internal_outputs=[])



def test_v1_sequential_operations_remain_fail_closed(tmp_path, valid_h3_av_source):
    request = _request(changes={"video": [
        {"during": [0, 2], "area": {"full_frame": True}, "action": "generate"},
        {"during": [2, 4], "area": {"full_frame": True}, "action": "generate"},
    ], "audio": []})
    with pytest.raises(CompilationError, match=r"^Ordered version 1 requests must be planned before compilation\.$"):
        compile_preparation(
            _prepared(tmp_path, request, source_path=valid_h3_av_source),
            out_dir=tmp_path / "compiled",
        )


def test_lower_job_model_preserves_branch_selection():
    from types import SimpleNamespace
    from astrid.packs.h3_av.shared.compile import _lower_job_model

    branches = [{"id": "first", "encoder": "FirstFrame"}]
    state = {
        "job": {"canvas": {"width": 1024, "height": 576, "frames": 24},
                "prompt": "A scene.", "model": {"base": "model"},
                "sampling": {"steps": 8, "seed": 1}, "branches": branches},
        "request": SimpleNamespace(value={"settings": {"adapter": None,
            "turbo": {"strength": 0.95, "enabled": True}}}),
    }
    _lower_job_model(state)
    assert state["inputs"].branches == tuple(branches)


def test_compile_job_first_frame_branch_emits_bound_graph(tmp_path):
    from PIL import Image
    from vibecomfy.cli_loader import load_workflow_any
    from astrid.packs.h3_av.shared.compile import compile_job
    from astrid.packs.h3_av.shared.generation import describe_capabilities

    reference = tmp_path / "reference.png"
    Image.new("RGB", (64, 64), "blue").save(reference)
    prepared = prepare_request(normalize_request({
        "version": 2, "duration": 1, "prompt": "A subject waves.",
        "media": [{"id": "subject", "asset": "subject", "role": "reference", "modality": "image"}],
    }), asset_map={"subject": str(reference)})
    job = prepared["job"]
    job["branches"] = [{"id": "first", "encoder": "FirstFrame"}]
    # Decision 117: this newly authored FirstFrame job is admitted before use;
    # its preparation fixture's Omni snapshot cannot authorize changed branches.
    from astrid.packs.h3_av.shared.contributions import snapshot_for_job
    from astrid.packs.h3_av.shared.generation import LIMITS
    from astrid.packs.h3_av.shared.prepare import _native_model_pins
    from astrid.packs.h3_av.shared.prepare import _native_workflow_sources, _native_host_lock_identity
    from astrid.packs.h3_av.shared.generation import native_runtime_requirements
    snapshot = snapshot_for_job(LIMITS, job, native_models=_native_model_pins(job),
        native_runtime=native_runtime_requirements(), native_workflow_sources=_native_workflow_sources(job),
        native_host_lock_identity=_native_host_lock_identity(_native_model_pins(job)))
    job["contribution_snapshot"] = {"document": snapshot.as_dict(), "digest": snapshot.digest}
    bindings = {key: prepared[key] for key in ("assets", "occurrence_bindings", "request_digest")}
    result = compile_job(job, bindings, tmp_path / "compiled")
    graph = load_workflow_any(result["workflow"]["workflow.py"]["path"]).compile("api", run_inputs=result["workflow_inputs"])
    target = next(row for row in graph.values() if row["class_type"] == "MiniMaxH3ImageToVideo")
    values = target["inputs"]
    assert values["prompt"] == job["prompt"]
    assert (values["width"], values["height"], values["length"]) == (1024, 576, 39)
    assert graph[values["first_frame"][0]]["inputs"]["image"] == result["workflow_inputs"]["reference_0"]
    assert graph[values["clip"][0]]["class_type"] == "CLIPLoader"
    assert graph[values["vae"][0]]["class_type"] == "VAELoader"
    assert "last_frame" not in values
    row = describe_capabilities()["reference"]["encoders"]["FirstFrame"]
    assert row["node"] == target["class_type"]
    assert row["source_kind"] in {"node_schema", "model_card", "astrid_rule"}
    assert row["source_ref"] == "Plan 66 CC-15"
    assert "schema marked unresolved" in row["node_provenance"]
    assert "unverified" in row["verification"]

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


def _bridge_inputs(*, left=39, right=39, gap=63, offsets=(0, 0), adapter=False):
    from dataclasses import replace
    from astrid.packs.h3_av.shared.generation import generation_inputs_from_bindings, REF2VA_MODEL

    inputs = generation_inputs_from_bindings(references=["reference_0"], prompt="Bridge <Picture 1>.",
        frames=left + gap + right, canvas_size=(512, 288), model=REF2VA_MODEL, steps=8, seed=123456789,
        adapter_strength=0.7 if adapter else None)
    placed = []
    for label, interval, offset in zip(("clip-A", "clip-B"), ([0, left], [left + gap, left + gap + right]), offsets, strict=True):
        placed.extend([
            {"occurrence": label, "id": label, "modality": "video", "stream": "video", "interval": interval,
             "source_offset": offset, "input_binding": label, "frame_count": interval[1] - interval[0]},
            {"occurrence": label, "id": label, "modality": "video", "stream": "audio",
             "interval": [point * 2000 for point in interval], "source_offset": offset * 2000},
        ])
    return replace(inputs, placed=tuple(placed))


def _bridge_api(inputs, *, preserve_frames=39):
    from astrid.packs.h3_av.shared.generation import build_bridge_workflow

    workflow = build_bridge_workflow(inputs, preserve_frames=preserve_frames)
    suffixes = {"video": ".mkv", "audio": ".wav", "image": ".png"}
    bindings = {name: name + suffixes[port.media_semantics]
                for name, port in workflow.inputs.items() if port.media_semantics}
    return workflow, workflow.compile("api", run_inputs=bindings)


@pytest.mark.parametrize("left,right,gap,offsets,n", [(39, 39, 63, (0, 0), 39),
    (39, 39, 12, (0, 0), 39), (120, 90, 63, (17, 29), 39), (90, 90, 12, (0, 0), 90)])
def test_bridge_native_edges_complete_owners_and_shared_preserve_count(left, right, gap, offsets, n):
    workflow, api = _bridge_api(_bridge_inputs(left=left, right=right, gap=gap, offsets=offsets), preserve_frames=n)
    context = api["bridge_context"]
    assert context["class_type"] == "MiniMaxH3MaskedAVBridge"
    assert context["inputs"]["latent"] == ["target", 1]
    assert context["inputs"]["preserve_frames"] == n
    assert context["inputs"]["start_fps"] == context["inputs"]["end_fps"] == 24
    assert context["inputs"]["crop"] == "disabled"
    assert api["target"]["inputs"]["length"] == 2 * n + gap
    for side, count, offset in zip(("start", "end"), (left, right), offsets, strict=True):
        source = api[f"bridge_{side}"]["inputs"]
        assert (source["custom_width"], source["custom_height"], source["force_rate"]) == (512, 288, 24)
        assert (source["start_time"], source["frame_load_cap"]) == (0, offset + count)
        image, audio = api[f"bridge_{side}_pictures"]["inputs"], api[f"bridge_{side}_audio"]["inputs"]
        assert image["batch_index"] == offset
        assert image["length"] == [f"bridge_{side}_picture_coverage", 1]
        assert api[f"bridge_{side}_picture_coverage"]["inputs"]["expression"] == f"{count} / (a == {offset + count})"
        assert (audio["start_index"], audio["duration"]) == (offset / 24, count / 24)
        assert context["inputs"][f"{side}_frames"] == [f"bridge_{side}_pictures", 0]
        assert context["inputs"][f"{side}_audio"] == [f"bridge_{side}_audio", 0]
    sampled = next(row["inputs"] for row in api.values() if row["class_type"] == "SamplerCustomAdvanced")
    assert sampled["latent_image"] == ["bridge_context", 0]
    assert api["bridge_generated_pictures"]["inputs"]["batch_index"] == ["bridge_context", 2]
    assert api["bridge_picture_coverage"]["inputs"] == {
        "expression": f"b / (a == {2 * n + gap})", "values.a": ["bridge_decoded_size", 2], "values.b": ["bridge_context", 1]}
    assert api["bridge_start_and_gap"]["inputs"] == {"image1": ["bridge_start_pictures", 0], "image2": ["bridge_generated_pictures", 0]}
    assert api["bridge_complete_pictures"]["inputs"] == {"image1": ["bridge_start_and_gap", 0], "image2": ["bridge_end_pictures", 0]}
    assembled = api["bridge_assemble_audio"]["inputs"]
    assert assembled["preserve_frames"] == ["bridge_context", 2]
    assert assembled["target_frames"] == ["bridge_decoded_size", 2]
    for name in ("start_frames", "start_audio", "end_frames", "end_audio"):
        assert assembled[name] == context["inputs"][name]
    assert api[assembled["generated_audio"][0]]["class_type"] == "VAEDecodeAudio"
    mux = next(row["inputs"] for row in api.values() if row["class_type"] == "VHS_VideoCombine")
    assert mux["images"] == ["bridge_complete_pictures", 0]
    assert mux["audio"] == ["bridge_assemble_audio", 0]
    assert mux["frame_rate"] == 24 and not mux["trim_to_audio"]
    assert not any(row["class_type"] in {"MiniMaxH3ExistingVideoMaskedContext", "MiniMaxH3AssembleExtension"} for row in api.values())
    facts = workflow.metadata["bridge_context"]
    assert facts["raw_frames"] == 2 * n + gap and facts["delivered_frames"] == left + gap + right
    assert facts["frame_map"][n: n + gap] == list(range(left, left + gap))
    assert facts["generated_interval"] == [left, left + gap]
    assert [row["interval"] for row in facts["owners"]] == [[0, left], [left + gap, left + gap + right]]
    assert [row["source_range"] for row in facts["owners"]] == [[offsets[0], offsets[0] + left], [offsets[1], offsets[1] + right]]


def test_bridge_character_swap_preserves_initializer_and_ordered_model_chain():
    _, plain = _bridge_api(_bridge_inputs())
    _, api = _bridge_api(_bridge_inputs(adapter=True))
    assert api["bridge_context"] == plain["bridge_context"]
    assert api["bridge_assemble_audio"] == plain["bridge_assemble_audio"]
    assert api["turbo_lora"]["inputs"]["model"] == ["character_swap", 0]
    assert api["character_swap"]["inputs"]["strength_model"] == 0.7
    guider = next(row["inputs"] for row in api.values() if row["class_type"] == "BasicGuider")
    shifted = api[guider["model"][0]]
    assert shifted["inputs"]["model"] == ["turbo_lora", 0]
    assert api["target"]["inputs"]["ref_images.ref_image_0"] == plain["target"]["inputs"]["ref_images.ref_image_0"]


@pytest.mark.parametrize("case,message", [("left_short", "clip-A.*39 \\+ 51k"),
    ("right_short", "clip-B.*39 \\+ 51k"), ("no_middle", "non-empty generated middle"),
    ("invalid_run", "13-frame gap.*5 \\+ 17k"), ("missing_audio", "clip-B.*matching picture and PCM"),
    ("wrong_audio_trim", "clip-A.*matching picture and PCM"), ("edit", "clip-A.edit.*second job"),
    ("mask_claim", "test.provider.*bridge context masks"), ("clock", "socket clocks"),
    ("outside_guide", "outside-guide.*sampled bridge")])
def test_bridge_refusals_precede_graph_creation(monkeypatch, case, message):
    from dataclasses import replace
    from astrid.packs.h3_av.shared import generation

    inputs = _bridge_inputs(left=38 if case == "left_short" else 39,
        right=38 if case == "right_short" else 39, gap=0 if case == "no_middle" else 13 if case == "invalid_run" else 63)
    placed = [dict(row) for row in inputs.placed]
    if case == "missing_audio":
        placed.pop()
    elif case == "wrong_audio_trim":
        placed[1]["source_offset"] = 1
    inputs = replace(inputs, placed=tuple(placed))
    if case == "edit":
        inputs = replace(inputs, grants=({"id": "clip-A.edit[0]", "stream": "video", "action": "generate", "interval": [0, 1]},))
    elif case == "mask_claim":
        inputs = replace(inputs, socket_assembly={"mask_claims": [{"provider": "test.provider"}]})
    elif case == "clock":
        inputs = replace(inputs, socket_assembly={"frame_map": [0]})
    elif case == "outside_guide":
        inputs = replace(_bridge_inputs(left=120, right=90), guides=({"id": "outside-guide", "modality": "image", "resolved_frame": 0},))
    monkeypatch.setattr(generation, "build_generation_workflow", lambda *a, **k: pytest.fail("must refuse before graph creation"))
    with pytest.raises(ValueError, match=message):
        generation.build_bridge_workflow(inputs)


@pytest.mark.parametrize("count", [0, 38, 40, 56, 73, 89, True])
def test_bridge_refuses_nonshared_context_count(count):
    from astrid.packs.h3_av.shared.generation import build_bridge_workflow

    with pytest.raises(ValueError, match="one shared 39 \\+ 51k"):
        build_bridge_workflow(_bridge_inputs(left=120, right=90), preserve_frames=count)


@pytest.mark.parametrize("samples", [None, 0, 111999, 112000, 114000])
def test_bridge_source_audio_guard_keeps_trim_samples_and_refuses_short_sources(samples):
    import numpy as np

    _, api = _bridge_api(_bridge_inputs(offsets=(17, 29)))
    methods = _pinned_audio_methods()
    waveform = None if samples is None else (np.arange(2 * samples, dtype=np.float32) + 1).reshape(1, 2, samples)
    cache = {"bridge_start": None if waveform is None else {"waveform": waveform, "sample_rate": 48000}}

    def evaluate(ident):
        if ident not in cache:
            item = api[ident]
            arguments = {key: evaluate(value[0]) if isinstance(value, list) else value for key, value in item["inputs"].items()}
            cache[ident] = methods[item["class_type"]](None, **arguments)[0]
        return cache[ident]

    if samples is None or samples < 112000:
        with pytest.raises(ValueError, match="within the audio length"):
            evaluate("bridge_start_audio")
    else:
        selected = evaluate("bridge_start_audio")
        assert selected["sample_rate"] == 48000
        np.testing.assert_array_equal(selected["waveform"], waveform[..., 34000:112000])


def test_bridge_emitted_bundle_roundtrip_preserves_native_contract(tmp_path):
    from vibecomfy.security.provenance import Provenance
    from vibecomfy.workflow_bundle import emit_bundle, load_bundle

    workflow, api = _bridge_api(_bridge_inputs(left=120, right=90, offsets=(17, 29)))
    emitted = tmp_path / "bridge" / "workflow.py"
    emit_bundle(workflow, emitted, provenance=Provenance.AGENT_AUTHORED)
    loaded = load_bundle(emitted, trust=Provenance.USER_CONFIRMED).workflow
    bindings = {name: name + (".mkv" if port.media_semantics == "video" else ".png")
                for name, port in loaded.inputs.items() if port.media_semantics}
    assert loaded.compile("api", run_inputs=bindings) == api
    motion = next(row for row in loaded.requirements.custom_node_refs if "ComfyUI-H3-Motion-Context-MultiRef" in row["url"])
    assert motion["commit"] == "361624fb406b63eb6694442eac6c895fc1533a70"
    assert {"MiniMaxH3MaskedAVBridge", "MiniMaxH3AssembleBridgeAudio"} <= set(motion["classes"])
    assert len(loaded.outputs) == 1 and loaded.outputs[0].expected_cardinality == "one"


@pytest.mark.parametrize("left,right,gap,offsets,repeated,adapter,inferred", [
    (39, 39, 63, (0, 0), False, False, False), (39, 39, 12, (0, 0), False, False, False),
    (120, 90, 63, (17, 29), False, False, False), (120, 90, 63, (17, 157), True, False, False),
    (39, 39, 63, (0, 0), False, True, False), (120, 90, 63, (17, 29), False, True, False),
    (120, 90, 63, (17, 29), False, False, True), (120, 90, 63, (17, 29), False, True, True),
])
def test_bridge_public_compilation_binds_both_owners_and_native_requirements(
    tmp_path, left, right, gap, offsets, repeated, adapter, inferred
):
    from PIL import Image
    from vibecomfy.cli_loader import load_workflow_any
    from tests.packs.h3_av.test_native_v2_contract import _bridge_prepared_fixture

    prepared, _, _, raw, assets = _bridge_prepared_fixture(
        tmp_path, left=left, right=right, gap=gap, offsets=offsets, repeated=repeated)
    if inferred:
        raw.pop("duration")
    if adapter:
        picture = tmp_path / "reference.png"
        Image.new("RGB", (64, 32), "green").save(picture)
        assets["look"] = str(picture)
        raw["media"].append({"id": "look", "asset": "look", "role": "reference", "modality": "image"})
        raw["settings"] = {"adapter": {"id": "character_swap_v1", "strength": 0.7}}
    if adapter or inferred:
        prepared = prepare_request(normalize_request(raw), asset_map=assets)
    compiled = compile_preparation(prepared, out_dir=tmp_path / "compiled")
    api = load_workflow_any(compiled["workflow"]["workflow.py"]["path"]).compile(
        "api", run_inputs=compiled["workflow_inputs"])
    context = compiled["capabilities"]["bridge_context"]
    assert context["raw_frames"] == 78 + gap and context["delivered_frames"] == left + gap + right
    assert context["generated_interval"] == [left, left + gap]
    assert compiled["socket_assembly"]["frame_map"] == list(range(left - 39, left + gap + 39))
    assert compiled["socket_assembly"]["arrangement"] == "bridge"
    assert compiled["capabilities"]["generation_timing"]["raw_frames"] == 78 + gap
    assert compiled["capabilities"]["output_contract"] == "muxed_av_full_timeline"
    assert api["target"]["inputs"]["length"] == 78 + gap
    assert api["bridge_context"]["class_type"] == "MiniMaxH3MaskedAVBridge"
    assert api["bridge_context"]["inputs"]["latent"] == ["target", 1]
    for index, (side, count, offset) in enumerate(zip(("start", "end"), (left, right), offsets, strict=True)):
        assert api[f"bridge_{side}"]["inputs"]["video"] == compiled["workflow_inputs"][f"bridge_source_{index}"]
        assert api[f"bridge_{side}"]["inputs"]["frame_load_cap"] == offset + count
        assert api[f"bridge_{side}_pictures"]["inputs"]["batch_index"] == offset
        assert api[f"bridge_{side}_audio"]["inputs"]["start_index"] == offset / 24
    sampled = next(row["inputs"] for row in api.values() if row["class_type"] == "SamplerCustomAdvanced")
    assert sampled["latent_image"] == ["bridge_context", 0]
    assert api["bridge_assemble_audio"]["inputs"]["preserve_frames"] == ["bridge_context", 2]
    classes = {row["class_type"] for row in api.values()}
    assert not {"H3V2VGranularFractionalDenoise", "MiniMaxH3ExistingVideoMaskedContext"} & classes
    snapshot = prepared["job"]["contribution_snapshot"]["document"]
    assert {"bridge", "generated_builder"} <= set(snapshot["requirement_conditions"])
    assert not {"masked_edit", "masked_edit_audio_mask", "continuation"} & set(snapshot["requirement_conditions"])
    motion = next(row for row in snapshot["node_requirements"] if "MiniMaxH3MaskedAVBridge" in row["classes"])
    assert motion["commit"] == "361624fb406b63eb6694442eac6c895fc1533a70"
    if repeated:
        assert compiled["workflow_inputs"]["bridge_source_0"] == compiled["workflow_inputs"]["bridge_source_1"]
        assert context["owners"][0]["occurrence"] != context["owners"][1]["occurrence"]
    if adapter:
        assert api["character_swap"]["inputs"]["strength_model"] == 0.7
        assert api["turbo_lora"]["inputs"]["model"] == ["character_swap", 0]
        guider = api[sampled["guider"][0]]["inputs"]
        assert api[guider["model"][0]]["inputs"]["model"] == ["turbo_lora", 0]
        assert api["target"]["inputs"]["ref_images.ref_image_0"] == ["reference_0", 0]
        assert compiled["capabilities"]["conditioning"][0]["tag"] == "<Picture 1>"


@pytest.mark.parametrize("mutation", ["overlap", "outside", "short", "bad_gap", "third", "edit"])
def test_bridge_character_swap_exception_keeps_other_multi_video_refusals(mutation):
    from copy import deepcopy
    from astrid.packs.h3_av.shared.generation import LIMITS
    from astrid.packs.h3_av.shared.request import H3RequestError

    raw = {"version": 2, "prompt": "Bridge.", "duration": "141/24",
        "settings": {"adapter": {"id": "character_swap_v1", "strength": 0.7}}, "media": [
            {"id": "A", "asset": "a", "role": "timeline", "modality": "video", "at": {"frame": 0},
             "range": [{"frame": 0}, {"frame": 39}]},
            {"id": "B", "asset": "b", "role": "timeline", "modality": "video", "at": {"frame": 102},
             "range": [{"frame": 0}, {"frame": 39}]},
            {"asset": "picture", "role": "reference", "modality": "image"},
            {"asset": "speaker", "role": "reference", "modality": "video", "range": [0, 1]},
        ]}
    if mutation == "overlap":
        raw["media"][1]["at"] = {"frame": 0}
    elif mutation == "outside":
        raw["duration"] = "142/24"
    elif mutation == "short":
        raw["media"][0]["range"][1] = {"frame": 38}
    elif mutation == "bad_gap":
        raw["media"][1]["at"] = {"frame": 103}
        raw["duration"] = "142/24"
    elif mutation == "third":
        raw["media"].append({**deepcopy(raw["media"][1]), "id": "C"})
    else:
        raw["media"][0]["edit"] = [{"stream": "video", "during": [0, 1], "mask": {"full_frame": True}}]
    with pytest.raises(H3RequestError) as error:
        normalize_request(raw)
    conflict = LIMITS["LoRA"]["conflicts"][4]
    assert all(feature in str(error.value) for feature in conflict["features"])
    assert conflict["fix"] in str(error.value)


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


def _prepared_v2(tmp_path: Path, document, *, audio=True):
    from PIL import Image
    from tests.packs.h3_av.test_native_v2_contract import _av

    source = tmp_path / "source.mkv"
    if audio:
        _av(source, frames=96, color="blue", frequency=440)
    else:
        from tests.packs.h3_av.test_real_media_preflight import _ffmpeg
        _ffmpeg("-f", "lavfi", "-i", "color=c=blue:s=1024x576:r=24",
                "-frames:v", "96", "-c:v", "ffv1", "-an", str(source))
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


@pytest.mark.parametrize("captured", [False, True])
def test_captured_compatibility_route_is_sealed(tmp_path, captured):
    from copy import deepcopy
    from astrid.packs.h3_av.shared.compile import compile_job
    from vibecomfy.cli_loader import load_workflow_any

    document = {"version": 2, "prompt": "Continue the same prefix.", "duration": 7,
                "media": [{"id": "prefix", "asset": "source.mp4", "role": "timeline",
                           "modality": "video", "at": {"frame": 0}, "range": [0, 4]}]}
    if captured:
        document["continuation"] = True
    prepared = _prepared_v2(tmp_path, document, audio=not captured)
    job = prepared["job"]
    bindings = {key: prepared[key] for key in ("assets", "occurrence_bindings", "request_digest")}
    sealed = deepcopy(job)
    compiled = compile_job(job, bindings, tmp_path / "compiled")
    graph = load_workflow_any(compiled["workflow"]["workflow.py"]["path"]).compile(
        "api", run_inputs=compiled["workflow_inputs"])
    assert job == sealed
    assert "continuation" not in job
    assert compiled["contribution_snapshot_digest"] == job["contribution_snapshot"]["digest"]
    assert job["passes"] == [{"id": "captured-continuation" if captured else "pass-1"}]
    assert ("captured_continuation" in job["contribution_snapshot"]["document"]["requirement_conditions"]) is captured
    if captured:
        assert graph["935"]["class_type"] == "LoraLoaderModelOnly"
        assert compiled["workflow_inputs"]["source_frames"] == 96
        assert compiled["workflow_inputs"]["duration"] == 124 / 24
    else:
        assert graph["prefix_context"]["class_type"] == "MiniMaxH3ExistingVideoMaskedContext"
        assert graph["target"]["inputs"]["length"] == 124
        assert compiled["continuation_timing"]["expected_graph_output_frames"] == 168
    changed = deepcopy(job)
    changed["passes"][0]["id"] = "pass-1" if captured else "captured-continuation"
    destination = tmp_path / "changed-route"
    with pytest.raises(CompilationError, match="does not match its admitted contribution snapshot"):
        compile_job(changed, bindings, destination)
    assert not destination.exists()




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
        "media": [{"id": "source", "asset": "source.mp4", "role": "timeline", "modality": "video",
                   "at": {"frame": 0}, "range": [0, 4]},
                  *[{"asset": "reference.png", "role": "reference", "modality": "image"}
                    for _ in range(count)]],
        "settings": {"seed": 9},
    }
    compiled = compile_preparation(_prepared_v2(tmp_path, document), out_dir=tmp_path / f"compiled-{count}")
    inputs = compiled["workflow_inputs"]
    assert inputs["prompt"] == "Continue the action without a reset."
    assert compiled["continuation_timing"]["workflow_duration"] == 124 / 24
    assert compiled["continuation_timing"]["source_frames"] == 96
    assert compiled["continuation_timing"]["expected_graph_output_frames"] == 168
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
        if count == 2:
            assert inputs["reference_1"].endswith("reference.png")
        assert compiled["capabilities"]["references"] == count
    assert {key for key in inputs if key.startswith("reference_")} == {f"reference_{i}" for i in range(count)}
    from vibecomfy.cli_loader import load_workflow_any
    graph = load_workflow_any(compiled["workflow"]["workflow.py"]["path"]).compile("api", run_inputs=inputs)
    assert {key for key in graph["target"]["inputs"] if key.startswith("ref_images.")} == {
        f"ref_images.ref_image_{i}" for i in range(count)}
    assert sum(row["class_type"] == "LoadImage" for row in graph.values()) == count


def test_unsupported_capabilities_fail_before_graph_submission(tmp_path: Path) -> None:
    document = {"version": 2, "prompt": "continue", "duration": 7, "continuation": True,
                "media": [{"id": "source", "asset": "source.mp4", "role": "timeline", "modality": "video",
                           "at": {"frame": 0}, "range": [0, 4]},
                          *[{"asset": "reference.png", "role": "reference", "modality": "image"}
                            for _ in range(3)]]}
    document["media"].append({"id": "speaker", "asset": "source.mp4", "role": "reference",
                              "modality": "video", "range": [0, 2], "audio": True})
    compiled = compile_preparation(_prepared_v2(tmp_path, document), out_dir=tmp_path / "prefix-refs")
    assert compiled["capabilities"]["reference_modality_counts"] == {"image": 3, "video": 1, "audio": 0}
    assert compiled["capabilities"]["effective_audio_tags"] == ["<Audio 1>"]
    assert compiled["size"] == {"width": 1024, "height": 576}
    too_many = {**document, "media": [document["media"][0], *[
        {"asset": "reference.png", "role": "reference", "modality": "image"} for _ in range(10)]]}
    with pytest.raises(PreparationError, match="image has 10 references"):
        _prepared_v2(tmp_path, too_many)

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


def _native_prefix_inputs(*, source_frames=120, new_frames=24, images=1, speaker=False, adapter=False):
    """Graph-only prepared bindings; no model weights or ComfyUI are loaded."""
    from dataclasses import replace
    from astrid.packs.h3_av.shared.generation import generation_inputs_from_bindings, REF2VA_MODEL

    inputs = generation_inputs_from_bindings(
        references=[f"reference_{i}" for i in range(images)],
        video_references=[{"binding": "speaker", "audio": True, "frame_load_cap": 48}] if speaker else [],
        prompt="Continue <Picture 1> with <Video 1> and <Audio 1>.",
        frames=source_frames + new_frames, canvas_size=(512, 288),
        model=REF2VA_MODEL, steps=8, seed=123456789,
        adapter_strength=0.7 if adapter else None,
    )
    return replace(inputs, placed=(
        {"occurrence": "prefix", "id": "prefix", "modality": "video", "stream": "video",
         "interval": [0, source_frames], "source_offset": 0,
         "input_binding": "source_video", "frame_count": source_frames},
        {"occurrence": "prefix", "id": "prefix", "modality": "video", "stream": "audio",
         "interval": [0, source_frames * 2000], "source_offset": 0},
    ))


def _prefix_api(inputs):
    from astrid.packs.h3_av.shared.generation import build_prefix_continuation_workflow

    workflow = build_prefix_continuation_workflow(inputs)
    suffixes = {"video": ".mkv", "audio": ".wav", "image": ".png"}
    bindings = {name: name + suffixes[port.media_semantics]
                for name, port in workflow.inputs.items() if port.media_semantics}
    return workflow, workflow.compile("api", run_inputs=bindings)


def test_native_prefix_context_edges_trim_and_shared_canvas():
    workflow, api = _prefix_api(_native_prefix_inputs())
    target = api["target"]["inputs"]
    context = api["prefix_context"]["inputs"]
    source = api["99"]["inputs"]
    assert api["prefix_context"]["class_type"] == "MiniMaxH3ExistingVideoMaskedContext"
    assert (target["width"], target["height"], target["length"]) == (512, 288, 73)
    assert (source["custom_width"], source["custom_height"], source["force_rate"]) == (512, 288, 24)
    assert source["frame_load_cap"] == 120 and source["start_time"] == 0
    assert context["latent"] == ["target", 1]
    assert context["source_frames"] == ["99", 0]
    assert context["source_audio"] == ["99", 2]
    assert (context["source_fps"], context["context_length"], context["insert_frame"]) == (24, 39, 0)
    assert context["audio_feather_ticks"] == 8 and context["crop"] == "disabled"
    sampled = next(row["inputs"] for row in api.values() if row["class_type"] == "SamplerCustomAdvanced")
    assert sampled["latent_image"] == ["prefix_context", 0]
    picture = api["prefix_generated_pictures"]["inputs"]
    audio = api["prefix_generated_audio"]["inputs"]
    assert (picture["batch_index"], picture["length"]) == (39, ["prefix_picture_coverage", 1])
    assert api["prefix_picture_coverage"]["inputs"] == {
        "expression": "24 / (a == 73)", "values.a": ["prefix_decoded_size", 2]}
    assert api["prefix_decoded_size"]["inputs"]["image"] == picture["image"]
    assert (audio["start_index"], audio["duration"]) == (39 / 24, 1)
    assert api[picture["image"][0]]["class_type"] == "VAEDecode"
    assert audio["audio"] == ["prefix_checked_audio", 0]
    raw_audio = api["prefix_checked_audio"]["inputs"]["audio1"]
    assert api[raw_audio[0]]["class_type"] == "VAEDecodeAudio"
    assert api["prefix_checked_audio"]["inputs"]["audio2"] == ["prefix_audio_coverage", 0]
    assert api["prefix_audio_probe_source"]["inputs"]["audio1"] == raw_audio
    assembled = api["prefix_assemble"]["inputs"]
    assert api["prefix_assemble"]["class_type"] == "MiniMaxH3AssembleExtension"
    assert assembled["source_frames"] == context["source_frames"]
    assert assembled["source_audio"] == context["source_audio"]
    assert assembled["continuation_images"] == ["prefix_generated_pictures", 0]
    assert assembled["continuation_audio"] == ["prefix_generated_audio", 0]
    assert assembled["source_fps"] == assembled["fps"] == 24
    assert not {"trim_frames", "preserved_frames", "context_length"}.intersection(assembled)
    mux = next(row["inputs"] for row in api.values() if row["class_type"] == "VHS_VideoCombine")
    assert mux["images"] == ["prefix_assemble", 0] and mux["audio"] == ["prefix_assemble", 1]
    assert mux["frame_rate"] == 24 and mux["trim_to_audio"] is False
    assert workflow.metadata["prefix_context"]["delivered_frames"] == 144
    assert workflow.metadata["prefix_context"]["frame_map"][62] == 143
    assert workflow.metadata["prefix_context"]["discarded_capacity_frames"] == 10
    assert not {"MiniMaxH3StartMaskedContext", "MiniMaxH3StreamLiveExtensionAVToVHS",
                "ResolutionSelector", "RepeatImageBatch"}.intersection(row["class_type"] for row in api.values())


@pytest.mark.parametrize("count", [0, 1, 2, 3])
def test_native_prefix_binds_each_reference_once_and_keeps_speaker(count):
    inputs = _native_prefix_inputs(images=count, speaker=count == 3)
    workflow, api = _prefix_api(inputs)
    target = api["target"]["inputs"]
    assert [name for name in target if name.startswith("ref_images.")] == [
        f"ref_images.ref_image_{i}" for i in range(count)]
    for i in range(count):
        assert target[f"ref_images.ref_image_{i}"] == [f"reference_{i}", 0]
        assert inputs.conditioning[i]["tag"] == f"<Picture {i + 1}>"
    assert sum(row["class_type"] == "LoadImage" for row in api.values()) == count
    assert target["prompt"] == inputs.prompt
    if count == 3:
        assert target["ref_videos.ref_video_0"] == ["speaker", 0]
        assert target["ref_video_audios.ref_video_audio_0"] == ["speaker", 2]
        assert inputs.conditioning[3]["tag"] == "<Video 1>"
        assert inputs.conditioning[3]["input_binding"]["soundtrack"]["tag"] == "<Audio 1>"
        assert workflow.inputs["speaker"].media_semantics == "video"


def test_native_prefix_character_swap_keeps_both_adapters_and_reference():
    from astrid.packs.h3_av.shared.generation import CHARACTER_SWAP_FILENAME, PIKA_REF2VA_FILENAME

    inputs = _native_prefix_inputs(source_frames=39, adapter=True)
    _, api = _prefix_api(inputs)
    assert api["character_swap"]["inputs"]["lora_name"] == CHARACTER_SWAP_FILENAME
    assert api["turbo_lora"]["inputs"]["lora_name"] == PIKA_REF2VA_FILENAME
    assert api["turbo_lora"]["inputs"]["model"] == ["character_swap", 0]
    assert api["target"]["inputs"]["ref_images.ref_image_0"] == ["reference_0", 0]
    assert inputs.conditioning[0]["tag"] == "<Picture 1>"
    guider = next(row["inputs"] for row in api.values() if row["class_type"] == "BasicGuider")
    shifted = api[guider["model"][0]]
    assert shifted["class_type"] == "MiniMaxH3SigmaShift"
    assert shifted["inputs"]["model"] == ["turbo_lora", 0]
    sampled = next(row["inputs"] for row in api.values() if row["class_type"] == "SamplerCustomAdvanced")
    assert api[sampled["guider"][0]]["inputs"]["model"] == guider["model"]
    assert api["prefix_generated_pictures"]["inputs"]["length"] == ["prefix_picture_coverage", 1]
    assert api["prefix_picture_coverage"]["inputs"]["expression"] == "24 / (a == 73)"
    assert api["prefix_context"]["inputs"]["insert_frame"] == 0


@pytest.mark.parametrize("case,message", [
    ("short", "prefix.*at least 39"), ("silent", "prefix continuation requires source audio"),
    ("trim", "prefix.*origin.*explicit timeline placement"),
    ("region", "prefix.edit.*two jobs"), ("regenerate", "prefix.edit.*two jobs"),
    ("audio", "prefix.edit.*two jobs"), ("replacement", "prefix.edit.*two jobs"),
    ("end_still", "end-still.*prefix.*two jobs"),
    ("provider_mask", "masker.*provider mask_claims.*captured continuation context.*Omni"),
    ("guide_before", "early-guide.*sampled segment"),
])
def test_native_prefix_refusals_name_the_item_before_graph_build(monkeypatch, case, message):
    from dataclasses import replace
    from astrid.packs.h3_av.shared import generation

    inputs = _native_prefix_inputs(source_frames=38 if case == "short" else 120)
    placed = [dict(row) for row in inputs.placed]
    if case == "silent":
        placed = placed[:1]
    elif case == "trim":
        placed[0]["source_offset"] = 1
    elif case == "end_still":
        placed.append({"occurrence": "end-still", "id": "end-still", "modality": "image",
                       "stream": "video", "interval": [143, 144], "source_offset": 0})
    elif case in {"region", "regenerate", "audio", "replacement"}:
        grant = {"id": "prefix.edit[0]", "occurrence": "prefix", "action": "generate", "strength": 1,
                 "stream": "audio" if case in {"audio", "replacement"} else "video", "interval": [0, 1],
                 "region": {"rectangle": [0, 0, 32, 32]} if case == "region" else {"full_frame": True},
                 "references": [{"occurrence": "new-voice"}] if case == "replacement" else []}
        inputs = replace(inputs, grants=(grant,))
    elif case == "provider_mask":
        inputs = replace(inputs, socket_assembly={"mask_claims": [{"provider": "masker"}]})
    elif case == "guide_before":
        inputs = replace(inputs, guides=({"id": "early-guide", "modality": "image",
                                         "resolved_frame": 80, "source_range": [0, 1], "binding": "guide"},))
    inputs = replace(inputs, placed=tuple(placed))
    monkeypatch.setattr(generation, "build_generation_workflow", lambda *a, **k: pytest.fail("graph built before refusal"))
    with pytest.raises(ValueError, match=message):
        generation.build_prefix_continuation_workflow(inputs)


@pytest.mark.parametrize("modality", ["image", "audio"])
def test_native_prefix_rebases_guide_to_sampled_segment_without_tail_padding(modality):
    from dataclasses import replace

    inputs = replace(_native_prefix_inputs(), guides=({"id": "last-guide", "modality": modality,
        "resolved_frame": 143, "source_range": [0, 48000 if modality == "audio" else 1],
        "binding": "guide"},))
    workflow, api = _prefix_api(inputs)
    assert api["timed_guide_0"]["inputs"]["frame_idx"] == 62
    assert api["timed_guide_0"]["inputs"]["latent"] == ["target", 1]
    assert workflow.metadata["prefix_context"]["guides"] == [
        {"id": "last-guide", "delivered_frame": 143, "sampled_frame": 62,
         "audio_position_ticks": {"numerator": 310, "denominator": 3}}]
    if modality == "audio":
        guide = api["timed_guide_0"]["inputs"]
        trim = api[guide["audio"][0]]
        assert trim["class_type"] == "TrimAudioDuration"
        assert trim["inputs"]["audio"] == ["guide", 0]
        assert trim["inputs"]["start_index"] == 0
        assert trim["inputs"]["duration"] == 1 / 40
        assert guide["audio_vae"] == api["prefix_context"]["inputs"]["audio_vae"]


def test_native_prefix_emitted_bundle_retains_context_edges_and_requirements(tmp_path):
    from vibecomfy.security.provenance import Provenance
    from vibecomfy.workflow_bundle import emit_bundle, load_bundle

    workflow, api = _prefix_api(_native_prefix_inputs(images=3, speaker=True))
    emitted = tmp_path / "native-prefix" / "workflow.py"
    emit_bundle(workflow, emitted, provenance=Provenance.AGENT_AUTHORED)
    loaded = load_bundle(emitted, trust=Provenance.USER_CONFIRMED).workflow
    bindings = {name: f"{name}.mkv" if port.media_semantics == "video" else f"{name}.png"
                for name, port in loaded.inputs.items() if port.media_semantics}
    assert loaded.compile("api", run_inputs=bindings) == api
    sources = loaded.requirements.custom_node_refs
    motion = next(row for row in sources if "ComfyUI-H3-Motion-Context-MultiRef" in row["url"])
    assert motion["commit"] == "361624fb406b63eb6694442eac6c895fc1533a70"
    assert {"MiniMaxH3ExistingVideoMaskedContext", "MiniMaxH3AssembleExtension"} <= set(motion["classes"])
    assert len(loaded.outputs) == 1 and loaded.outputs[0].expected_cardinality == "one"


def _pinned_audio_methods():
    """Use pinned pure array methods without importing ComfyUI or torch.

    Comfy-Org/ComfyUI@6bfaacc67c2103481e5f0c84d75257cd0581d86a,
    comfy_extras/nodes_audio.py (GPL-3.0). The complete upstream source is
    hash-pinned; NumPy supplies concat, zeros and slicing for these methods.
    """
    import ast
    import hashlib
    import logging
    from types import SimpleNamespace
    import numpy as np

    source = (Path(__file__).parent / "fixtures/core_audio_6bfaacc.py.txt").read_bytes()
    assert hashlib.sha256(source).hexdigest() == "f3b386680319b45115f42af565f1e6006c758f5a9efc8d0bf22a7fe4995d00b6"
    tree = ast.parse(source)
    functions = [node for node in tree.body if isinstance(node, ast.FunctionDef)
                 and node.name == "match_audio_sample_rates"]
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name in {"EmptyAudio", "AudioConcat", "TrimAudioDuration"}:
            method = next(item for item in node.body if isinstance(item, ast.FunctionDef) and item.name == "execute")
            method.name = node.name
            method.decorator_list = []
            functions.append(method)
    scope = {"IO": SimpleNamespace(NodeOutput=lambda *values: values), "logging": logging,
             "torch": SimpleNamespace(zeros=np.zeros, float32=np.float32,
                                      cat=lambda values, dim: np.concatenate(values, axis=dim))}
    exec(compile(ast.Module(body=functions, type_ignores=[]), "pinned_core_audio_methods", "exec"), scope)
    return scope


@pytest.mark.parametrize("new_frames,samples", [(24, None), (24, 0), (24, 1), (24, 83999),
                                               (24, 84000), (24, 97600), (1, 53332), (1, 53333),
                                               (2, 54666), (2, 54667)])
def test_native_prefix_decoded_audio_guard_refuses_shortfall_without_changing_samples(new_frames, samples):
    import numpy as np
    from fractions import Fraction

    _, api = _prefix_api(_native_prefix_inputs(new_frames=new_frames))
    methods = _pinned_audio_methods()
    raw_id = api["prefix_checked_audio"]["inputs"]["audio1"][0]
    waveform = None if samples is None else (np.arange(2 * samples, dtype=np.float32) + 1).reshape(1, 2, samples)
    cache = {raw_id: None if waveform is None else {"waveform": waveform, "sample_rate": 32000}}

    def evaluate(ident):
        if ident not in cache:
            node = api[ident]
            arguments = {key: evaluate(value[0]) if isinstance(value, list) else value
                         for key, value in node["inputs"].items()}
            cache[ident] = methods[node["class_type"]](None, **arguments)[0]
        return cache[ident]

    required = round(Fraction((39 + new_frames) * 32000, 24))
    if samples is None or samples < required:
        with pytest.raises(ValueError, match="within the audio length"):
            evaluate("prefix_generated_audio")
    else:
        selected = evaluate("prefix_generated_audio")
        assert selected["sample_rate"] == 32000
        np.testing.assert_array_equal(selected["waveform"], waveform[..., 52000:required])
        assert selected["waveform"].shape[-1] == round(Fraction(new_frames * 32000, 24))


@pytest.mark.parametrize("actual", [0, 62, 72, 73, 74])
def test_native_prefix_decoded_picture_guard_checks_actual_raw_count(actual):
    _, api = _prefix_api(_native_prefix_inputs())
    guard = api["prefix_picture_coverage"]
    assert guard["class_type"] == "ComfyMathExpression"
    assert guard["inputs"]["values.a"] == ["prefix_decoded_size", 2]
    expression = guard["inputs"]["expression"]
    if actual == 73:
        assert eval(expression, {"__builtins__": {}}, {"a": actual}) == 24
    else:
        with pytest.raises(ZeroDivisionError):
            eval(expression, {"__builtins__": {}}, {"a": actual})


@pytest.mark.parametrize("source_frames,images,speaker,adapter", [(120, 3, True, False), (39, 1, False, True)])
def test_native_prefix_public_job_uses_shared_canvas_references_and_adapters(tmp_path, source_frames, images, speaker, adapter):
    import subprocess
    from fractions import Fraction
    from PIL import Image
    from vibecomfy.cli_loader import load_workflow_any

    files = {}
    for name, frames in [("prefix", source_frames), *([("speaker", 48)] if speaker else [])]:
        path = tmp_path / f"{name}.mkv"
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "color=c=blue:s=512x288:r=24",
                        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000", "-frames:v", str(frames),
                        "-t", str(frames / 24), "-c:v", "ffv1", "-c:a", "pcm_s16le", str(path)],
                       check=True, capture_output=True)
        files[name] = str(path)
    media = [{"id": "prefix", "asset": "prefix", "role": "timeline", "modality": "video",
              "at": 0, "range": [0, str(Fraction(source_frames, 24))]}]
    for index in range(images):
        name = f"look-{index}"
        path = tmp_path / f"{name}.png"
        Image.new("RGB", (32, 32), (index * 50, 20, 200)).save(path)
        files[name] = str(path)
        media.append({"id": name, "asset": name, "role": "reference", "modality": "image"})
    if speaker:
        media.append({"id": "speaker", "asset": "speaker", "role": "reference", "modality": "video",
                      "range": [0, 2], "audio": True})
    raw = {"version": 2, "prompt": "Continue <Picture 1>.", "duration": str(Fraction(source_frames + 24, 24)),
           "output": {"size": [512, 288]}, "media": media,
           "settings": {"adapter": {"id": "character_swap_v1", "strength": 0.7}} if adapter else {}}
    prepared = prepare_request(normalize_request(raw), asset_map=files)
    assert "continuation" not in raw and "continuation" not in prepared["job"]
    assert prepared["resource_estimate"]["target_rows"] == 73
    compiled = compile_preparation(prepared, out_dir=tmp_path / "compiled")
    api = load_workflow_any(compiled["workflow"]["workflow.py"]["path"]).compile("api", run_inputs=compiled["workflow_inputs"])
    assert compiled["continuation_timing"]["expected_graph_output_frames"] == source_frames + 24
    assert compiled["capabilities"]["reference_order"] == [f"look-{i}" for i in range(images)]
    assert api["target"]["inputs"]["width"] == api["99"]["inputs"]["custom_width"] == 512
    assert api["target"]["inputs"]["height"] == api["99"]["inputs"]["custom_height"] == 288
    assert api["prefix_context"]["inputs"]["insert_frame"] == 0
    assert api["prefix_context"]["inputs"]["latent"] == ["target", 1]
    assert {key for key in compiled["workflow_inputs"] if key.startswith("reference_")} == {f"reference_{i}" for i in range(images)}
    if speaker:
        assert api["target"]["inputs"]["ref_videos.ref_video_0"] == ["video_reference_0", 0]
        assert api["target"]["inputs"]["ref_video_audios.ref_video_audio_0"] == ["video_reference_0", 2]
        assert compiled["capabilities"]["effective_audio_tags"] == ["<Audio 1>"]
    if adapter:
        assert api["character_swap"]["inputs"]["strength_model"] == 0.7
        assert api["turbo_lora"]["inputs"]["model"] == ["character_swap", 0]
        assert compiled["capabilities"]["conditioning"][0]["tag"] == "<Picture 1>"


@pytest.mark.parametrize("case,message", [
    ("short", "prefix.*at least 39"), ("silent", "prefix continuation requires source audio"),
    ("trim", "prefix.*origin.*explicit timeline placement"),
    ("region", r"prefix.edit\[0\].*two jobs"), ("regenerate", r"prefix.edit\[0\].*two jobs"),
    ("audio", r"prefix.edit\[0\].*two jobs"), ("fixed", r"prefix.edit\[0\].*two jobs"),
    ("end_still", "end-still.*prefix.*two jobs"),
])
def test_native_prefix_public_refusals_precede_workflow_artifacts(tmp_path, case, message):
    import subprocess
    from PIL import Image
    from astrid.packs.h3_av.shared.request import H3RequestError

    source = tmp_path / "source.mkv"
    command = ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "color=c=blue:s=32x32:r=24"]
    if case != "silent":
        command += ["-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000"]
    command += ["-frames:v", "60", "-t", "2.5", "-c:v", "ffv1", "-c:a", "pcm_s16le", str(source)]
    subprocess.run(command, check=True, capture_output=True)
    still = tmp_path / "still.png"
    Image.new("RGB", (32, 32), "red").save(still)
    prefix = {"id": "prefix", "asset": "source", "role": "timeline", "modality": "video", "at": 0, "range": [0, 2]}
    media = [prefix]
    if case == "short":
        prefix["range"] = [0, "19/12"]
    elif case == "trim":
        prefix["range"] = ["1/24", "49/24"]
    elif case in {"region", "regenerate"}:
        prefix["edit"] = [{"stream": "video", "during": [0, 1],
                           "mask": {"rectangle": [0, 0, 8, 8]} if case == "region" else {"full_frame": True}}]
    elif case in {"audio", "fixed"}:
        prefix["edit"] = [{"stream": "audio", "during": [0, 1]}]
        if case == "fixed":
            voice = tmp_path / "voice.wav"
            subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(source), "-vn", "-c:a", "pcm_s16le", str(voice)], check=True, capture_output=True)
            media.append({"id": "replacement", "asset": "voice", "role": "reference", "modality": "audio"})
            prefix["edit"][0]["guides"] = ["replacement"]
    elif case == "end_still":
        media.append({"id": "end-still", "asset": "still", "role": "timeline", "modality": "image", "at": {"frame": 71}})
    raw = {"version": 2, "prompt": "Continue.", "duration": 3, "output": {"size": [32, 32]}, "media": media}
    with pytest.raises((PreparationError, CompilationError, H3RequestError), match=message):
        prepared = prepare_request(normalize_request(raw), asset_map={"source": str(source), "still": str(still), "voice": str(tmp_path / "voice.wav")})
        compile_preparation(prepared, out_dir=tmp_path / "compiled")
    assert not list((tmp_path / "compiled").rglob("workflow.py"))


@pytest.mark.parametrize("adapter_mode,source_frames", [
    ("none", 120), ("static", 39), ("scheduled", 39),
])
def test_joined_prefix_keeps_timed_prompt_guide_adapter_and_snapshot(tmp_path, adapter_mode, source_frames):
    """The public join retains both native context and sealed soft guidance."""
    from copy import deepcopy
    from fractions import Fraction
    import subprocess

    from PIL import Image
    from vibecomfy.cli_loader import load_workflow_any
    from astrid.packs.h3_av.shared.generation import CHARACTER_SWAP_FILENAME, PIKA_REF2VA_FILENAME
    from astrid.packs.h3_av.shared.stages import _resolved_job_view

    source, look, guide = (tmp_path / name for name in ("prefix.mkv", "look.png", "guide.png"))
    subprocess.run([
        "ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "color=c=blue:s=32x32:r=24",
        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000", "-frames:v", str(source_frames),
        "-t", str(source_frames / 24), "-c:v", "ffv1", "-c:a", "pcm_s16le", str(source),
    ], check=True, capture_output=True)
    Image.new("RGB", (32, 32), "red").save(look)
    Image.new("RGB", (32, 32), "green").save(guide)
    end = source_frames + 24
    settings = {}
    if adapter_mode != "none":
        settings["adapter"] = {"id": "character_swap_v1", "strength": 0.7}
        if adapter_mode == "scheduled":
            settings["adapter"]["phase"] = [0.2, 0.8]
    raw = {
        "version": 2, "duration": str(Fraction(end, 24)), "output": {"size": [32, 32]},
        "prompt": [
            {"during": [0, {"frame": source_frames}], "text": "Keep <Picture 1>."},
            {"during": [{"frame": source_frames}, "end"], "text": "Continue."},
        ],
        "media": [
            {"id": "prefix", "asset": "prefix", "role": "timeline", "modality": "video",
             "at": 0, "range": [0, str(Fraction(source_frames, 24))]},
            {"id": "look", "asset": "look", "role": "reference", "modality": "image", "for": "actor"},
            {"id": "last-guide", "asset": "guide", "role": "guide", "modality": "image",
             "at": {"frame": end - 1}},
        ],
        "settings": settings,
    }
    request = normalize_request(raw)
    prepared = prepare_request(request, asset_map={"prefix": str(source), "look": str(look), "guide": str(guide)})
    keys = ("intent", "intent_digest", "request", "request_digest", "job", "job_digest", "occurrence_bindings")
    frozen = deepcopy({key: prepared[key] for key in keys})
    compiled = compile_preparation(prepared, out_dir=tmp_path / "compiled")
    assert {key: prepared[key] for key in keys} == frozen
    assert "continuation" not in raw and "continuation" not in prepared["job"]
    assert compiled["contribution_snapshot_digest"] == prepared["job"]["contribution_snapshot"]["digest"]
    workflow = load_workflow_any(compiled["workflow"]["workflow.py"]["path"])
    api = workflow.compile("api", run_inputs=compiled["workflow_inputs"])
    timestamp = "00:05.000" if source_frames == 120 else "00:01.625"
    expected_prompt = f"[Shot 1] Keep <Picture 1>.\n[Shot 2] At {timestamp}, Continue."
    assert compiled["workflow_inputs"]["prompt"] == api["target"]["inputs"]["prompt"] == expected_prompt
    assert api["target"]["inputs"]["length"] == 73
    assert api["prefix_context"]["class_type"] == "MiniMaxH3ExistingVideoMaskedContext"
    assert api["prefix_context"]["inputs"]["latent"] == ["target", 1]
    assert api["prefix_context"]["inputs"]["insert_frame"] == 0
    assert api["prefix_assemble"]["class_type"] == "MiniMaxH3AssembleExtension"
    assert api["timed_guide_0"]["inputs"]["frame_idx"] == 62
    assert api["timed_guide_0"]["inputs"]["latent"] == ["target", 1]
    assert compiled["socket_assembly"]["frame_map"][62] == end - 1
    assert compiled["continuation_timing"]["expected_graph_output_frames"] == end
    assert api["target"]["inputs"]["ref_images.ref_image_0"] == ["reference_0", 0]
    snapshot = prepared["job"]["contribution_snapshot"]["document"]
    assert sorted(workflow.requirements.models, key=lambda row: row["name"]) == sorted(
        snapshot["model_requirements"], key=lambda row: row["name"])
    view = _resolved_job_view(prepared, compiled)
    assert view["prompt_timing"]["status"] == "soft"
    assert [row["interval"] for row in view["prompt_timing"]["segments"]] == [[0, source_frames], [source_frames, end]]
    assert view["guides"] == prepared["job"]["guides"]
    assert [(row["tag"], row["for"]) for row in view["tag_bindings"]] == [("<Picture 1>", "actor")]
    assert api["turbo_lora"]["inputs"]["lora_name"] == PIKA_REF2VA_FILENAME
    if adapter_mode == "static":
        assert api["character_swap"]["inputs"]["lora_name"] == CHARACTER_SWAP_FILENAME
        assert api["turbo_lora"]["inputs"]["model"] == ["character_swap", 0]
    elif adapter_mode == "scheduled":
        hook = next(row for row in api.values() if row["class_type"] == "CreateHookLoraModelOnly")
        assert hook["inputs"]["lora_name"] == CHARACTER_SWAP_FILENAME
        assert hook["inputs"]["strength_model"] == 0.7
        attach_id, attach = next((name, row) for name, row in api.items() if row["class_type"] == "ConditioningSetProperties")
        assert attach["inputs"]["cond_NEW"] == ["timed_guide_0", 0]
        guider = next(row for row in api.values() if row["class_type"] == "BasicGuider")
        assert guider["inputs"]["conditioning"] == [attach_id, 0]


@pytest.mark.parametrize("socket", ["model", "conditioning", "guider", "sampler_wrap", "loop"])
def test_joined_native_prefix_sockets_keep_edges_and_clock(tmp_path, monkeypatch, socket):
    """Keep the native socket witness alongside the unchanged captured oracle."""
    from dataclasses import replace
    from astrid.packs.h3_av.shared.compile import compile_job
    from astrid.packs.h3_av.shared.contributions import thaw
    from tests.packs.h3_av.test_socket_assembly import (
        _api, _class_id, _continuation_fixture, _socket_inputs, _socket_provider,
    )

    provider = _socket_provider(socket)
    fields = thaw(provider.fields)
    fields["parameters_schema"]["properties"]["at"] = {"type": "object"}
    if socket == "loop":
        fields["loop"] = {"length": 73, "time_map": list(range(81, 154)), "arrangement": "continuation"}
    provider = replace(provider, fields=fields)
    injected = replace(_socket_inputs(monkeypatch, provider), parameters={provider.id: {"at": {"frame": 143}}})
    job, bindings = _continuation_fixture(tmp_path, injected,
        branches=[{"id": "left", "encoder": "Omni"}, {"id": "right", "encoder": "Omni"}])
    result = compile_job(job, bindings, tmp_path / "compiled")
    graph = _api(result)
    ident = "socket_fixture_sampler__wrap_apply" if socket == "sampler_wrap" else f"socket_fixture_{socket}_apply"
    assert graph[ident]["inputs"]["amount"] == 0.375
    assert graph["target"]["inputs"]["prompt"] == graph["target_1"]["inputs"]["prompt"] == job["prompt"]
    assert graph["branch_join_1"]["inputs"] == {
        "conditioning_1": ["target", 0], "conditioning_2": ["target_1", 0]}
    context = graph["prefix_context"]
    assert context["class_type"] == "MiniMaxH3ExistingVideoMaskedContext"
    assert context["inputs"]["latent"] == ["target", 1]
    assert context["inputs"]["insert_frame"] == 0
    assert context["inputs"]["context_length"] == 39
    assert context["inputs"]["audio_feather_ticks"] == 8
    assert not any(row["class_type"] == "MiniMaxH3SetAVNoiseMask" for row in graph.values())
    shifted_id = _class_id(graph, "MiniMaxH3SigmaShift")
    schedule_id = _class_id(graph, "BasicScheduler")
    if socket == "loop":
        guider_id = _class_id(graph, "BasicGuider")
        assert graph[ident]["inputs"] == {
            "amount": 0.375, "guider_in": [guider_id, 0], "sampler_in": ["sampler", 0],
            "latent_in": ["prefix_context", 0], "sigmas_in": [schedule_id, 0],
            "noise_in": ["noise", 0], "length_in": 73,
        }
        assert graph[_class_id(graph, "VAEDecode")]["inputs"]["samples"] == [ident, 0]
        assert graph[_class_id(graph, "VAEDecodeAudio")]["inputs"]["samples"] == [ident, 0]
        assert not any(row["class_type"] == "SamplerCustomAdvanced" for row in graph.values())
    else:
        sampled = graph[_class_id(graph, "SamplerCustomAdvanced")]["inputs"]
        assert sampled["latent_image"] == ["prefix_context", 0]
        if socket == "model":
            guider_id = _class_id(graph, "BasicGuider")
            assert graph[ident]["inputs"]["model_in"] == [shifted_id, 0]
            assert graph[guider_id]["inputs"]["model"] == graph[schedule_id]["inputs"]["model"] == [ident, 0]
        elif socket == "conditioning":
            guider_id = _class_id(graph, "BasicGuider")
            assert graph[ident]["inputs"]["conditioning_in"] == ["branch_join_1", 0]
            assert graph[ident]["inputs"]["at"] == 62
            assert graph[guider_id]["inputs"]["conditioning"] == [ident, 0]
        elif socket == "guider":
            assert graph[ident]["inputs"]["conditioning_in"] == ["branch_join_1", 0]
            assert graph[ident]["inputs"]["model_in"] == [shifted_id, 0]
            assert sampled["guider"] == [ident, 0]
        else:
            assert graph[ident]["inputs"]["sampler_in"] == ["sampler", 0]
            assert sampled["sampler"] == [ident, 0]
    assert graph["prefix_assemble"]["class_type"] == "MiniMaxH3AssembleExtension"
    assert result["socket_assembly"]["frame_map"] == list(range(81, 154))
    assert result["socket_assembly"]["parameters"][provider.id]["at"] == 62
    assert result["socket_assembly"]["calls"][0]["inputs"] == graph[ident]["inputs"]
    assert result["socket_assembly"]["receipt_labels"]["combination_status"] == "untested"
    assert result["contribution_snapshot_digest"] == job["contribution_snapshot"]["digest"]


def test_joined_native_prefix_firstframe_keeps_reference_and_latent(tmp_path):
    from astrid.packs.h3_av.shared.compile import compile_job
    from tests.packs.h3_av.test_socket_assembly import _api, _class_id, _continuation_fixture

    job, bindings = _continuation_fixture(tmp_path, None,
        branches=[{"id": "first", "encoder": "FirstFrame"}, {"id": "omni", "encoder": "Omni"}], reference=True)
    result = compile_job(job, bindings, tmp_path / "compiled")
    graph = _api(result)
    assert graph["target"]["class_type"] == "MiniMaxH3ImageToVideo"
    assert graph["target"]["inputs"]["first_frame"] == ["reference_0", 0]
    assert graph["reference_0"]["inputs"]["image"] == result["workflow_inputs"]["reference_0"]
    assert graph["target"]["inputs"]["prompt"] == graph["target_1"]["inputs"]["prompt"] == job["prompt"]
    assert graph["prefix_context"]["inputs"]["latent"] == ["target", 1]
    assert graph["branch_join_1"]["inputs"] == {
        "conditioning_1": ["target", 0], "conditioning_2": ["target_1", 0]}
    assert graph[_class_id(graph, "SamplerCustomAdvanced")]["inputs"]["latent_image"] == ["prefix_context", 0]
    assert result["contribution_snapshot_digest"] == job["contribution_snapshot"]["digest"]


def test_joined_native_prefix_mask_refusal_names_owners_before_artifacts(tmp_path, monkeypatch):
    from astrid.packs.h3_av.shared.compile import compile_job
    from tests.packs.h3_av.test_socket_assembly import _continuation_fixture, _mask_provider, _socket_inputs

    injected = _socket_inputs(monkeypatch, _mask_provider())
    job, bindings = _continuation_fixture(tmp_path, injected)
    destination = tmp_path / "refused"
    with pytest.raises(CompilationError) as caught:
        compile_job(job, bindings, destination)
    assert str(caught.value) == (
        "prefix: fixture.conditioning: provider mask_claims and captured continuation context: "
        "the captured initializer owns context and feather masks and exposes no mask inlet; "
        "Use source-free Omni or native masked edit, or remove the provider mask claim.")
    assert not destination.exists()


@pytest.mark.parametrize("adapter_mode", ["none", "static", "scheduled"])
def test_joined_bridge_keeps_timed_prompt_guide_adapter_and_snapshot(tmp_path, adapter_mode):
    from copy import deepcopy

    from PIL import Image
    from vibecomfy.cli_loader import load_workflow_any
    from astrid.packs.h3_av.shared.generation import CHARACTER_SWAP_FILENAME, PIKA_REF2VA_FILENAME
    from astrid.packs.h3_av.shared.stages import _resolved_job_view
    from tests.packs.h3_av.test_native_v2_contract import _bridge_prepared_fixture

    _, _, _, raw, assets = _bridge_prepared_fixture(
        tmp_path, left=120, right=90, gap=63, offsets=(17, 29))
    look, guide = tmp_path / "look.png", tmp_path / "guide.png"
    Image.new("RGB", (64, 32), "red").save(look)
    Image.new("RGB", (64, 32), "green").save(guide)
    assets.update(look=str(look), guide=str(guide))
    raw["prompt"] = [
        {"during": [0, {"frame": 120}], "text": "Keep <Picture 1>."},
        {"during": [{"frame": 120}, {"frame": 183}], "text": "Cross the gap."},
        {"during": [{"frame": 183}, "end"], "text": "Reach the second clip."},
    ]
    raw["media"].extend([
        {"id": "look", "asset": "look", "role": "reference", "modality": "image", "for": "actor"},
        {"id": "bridge-guide", "asset": "guide", "role": "guide", "modality": "image", "at": {"frame": 182}},
    ])
    if adapter_mode != "none":
        raw["settings"] = {"adapter": {"id": "character_swap_v1", "strength": 0.7}}
        if adapter_mode == "scheduled":
            raw["settings"]["adapter"]["phase"] = [0.2, 0.8]
    request = normalize_request(raw)
    prepared = prepare_request(request, asset_map=assets)
    keys = ("intent", "intent_digest", "request", "request_digest", "job", "job_digest", "occurrence_bindings")
    frozen = deepcopy({key: prepared[key] for key in keys})
    compiled = compile_preparation(prepared, out_dir=tmp_path / "compiled")
    assert {key: prepared[key] for key in keys} == frozen
    assert prepared["intent_digest"] == request.digest
    assert compiled["request_digest"] == prepared["request_digest"]
    assert compiled["contribution_snapshot_digest"] == prepared["job"]["contribution_snapshot"]["digest"]
    workflow = load_workflow_any(compiled["workflow"]["workflow.py"]["path"])
    api = workflow.compile("api", run_inputs=compiled["workflow_inputs"])
    expected_prompt = ("[Shot 1] Keep <Picture 1>.\n[Shot 2] At 00:05.000, Cross the gap."
                       "\n[Shot 3] At 00:07.625, Reach the second clip.")
    assert compiled["workflow_inputs"]["prompt"] == api["target"]["inputs"]["prompt"] == expected_prompt
    assert api["target"]["inputs"]["length"] == 141
    assert api["bridge_context"]["class_type"] == "MiniMaxH3MaskedAVBridge"
    assert api["bridge_context"]["inputs"]["latent"] == ["target", 1]
    sampled = next(row["inputs"] for row in api.values() if row["class_type"] == "SamplerCustomAdvanced")
    assert sampled["latent_image"] == ["bridge_context", 0]
    assert api["bridge_assemble_audio"]["class_type"] == "MiniMaxH3AssembleBridgeAudio"
    assert api["bridge_assemble_audio"]["inputs"]["preserve_frames"] == ["bridge_context", 2]
    assert api["timed_guide_0"]["inputs"]["frame_idx"] == 101
    assert api["timed_guide_0"]["inputs"]["latent"] == ["target", 1]
    assert compiled["socket_assembly"]["frame_map"] == list(range(81, 222))
    assert compiled["socket_assembly"]["arrangement"] == "bridge"
    context = compiled["capabilities"]["bridge_context"]
    assert (context["raw_frames"], context["delivered_frames"], context["generated_interval"]) == (141, 273, [120, 183])
    assert context["guides"] == [{"id": "bridge-guide", "delivered_frame": 182, "sampled_frame": 101,
                                   "audio_position_ticks": {"numerator": 505, "denominator": 3}}]
    assert [row["source_range"] for row in context["owners"]] == [[17, 137], [29, 119]]
    assert api["target"]["inputs"]["ref_images.ref_image_0"] == ["reference_0", 0]
    snapshot = prepared["job"]["contribution_snapshot"]["document"]
    assert {"bridge", "generated_builder"} <= set(snapshot["requirement_conditions"])
    assert "masked_edit" not in snapshot["requirement_conditions"]
    assert sorted(workflow.requirements.models, key=lambda row: row["name"]) == sorted(
        snapshot["model_requirements"], key=lambda row: row["name"])
    view = _resolved_job_view(prepared, compiled)
    assert view["prompt_timing"]["status"] == "soft"
    assert [row["interval"] for row in view["prompt_timing"]["segments"]] == [[0, 120], [120, 183], [183, 273]]
    assert view["guides"] == prepared["job"]["guides"]
    assert [(row["tag"], row["for"]) for row in view["tag_bindings"]] == [("<Picture 1>", "actor")]
    assert api["turbo_lora"]["inputs"]["lora_name"] == PIKA_REF2VA_FILENAME
    if adapter_mode == "static":
        assert api["character_swap"]["inputs"]["lora_name"] == CHARACTER_SWAP_FILENAME
        assert api["turbo_lora"]["inputs"]["model"] == ["character_swap", 0]
    elif adapter_mode == "scheduled":
        hook = next(row for row in api.values() if row["class_type"] == "CreateHookLoraModelOnly")
        assert hook["inputs"]["lora_name"] == CHARACTER_SWAP_FILENAME
        assert hook["inputs"]["strength_model"] == 0.7
        attach_id, attach = next((name, row) for name, row in api.items() if row["class_type"] == "ConditioningSetProperties")
        assert attach["inputs"]["cond_NEW"] == ["timed_guide_0", 0]
        guider = next(row for row in api.values() if row["class_type"] == "BasicGuider")
        assert guider["inputs"]["conditioning"] == [attach_id, 0]


def _native_insert_inputs(*, offset=51, count=39, target=141, source_offset=7):
    from dataclasses import replace

    inputs = _native_prefix_inputs(source_frames=count, new_frames=target - count)
    return replace(inputs, prompt="Insert <Picture 1> between generated time.", placed=(
        {"occurrence": "insert", "id": "insert", "modality": "video", "stream": "video",
         "interval": [offset, offset + count], "source_offset": source_offset,
         "input_binding": "source_video", "frame_count": count},
        {"occurrence": "insert", "id": "insert", "modality": "video", "stream": "audio",
         "interval": [offset * 2000, (offset + count) * 2000], "source_offset": source_offset * 2000},
    ))


def _native_insert_api(inputs):
    from astrid.packs.h3_av.shared.generation import build_insert_workflow

    workflow = build_insert_workflow(inputs)
    extensions = {"video": ".mkv", "audio": ".wav", "image": ".png"}
    bindings = {name: name + extensions[port.media_semantics]
                for name, port in workflow.inputs.items() if port.media_semantics}
    return workflow, workflow.compile("api", run_inputs=bindings)


@pytest.mark.parametrize("offset,count,target", [(51, 39, 141), (51, 90, 192), (102, 39, 192)])
def test_native_insert_context_edges_match_source_mapping_and_exact_clocks(monkeypatch, offset, count, target):
    from astrid.packs.h3_av.shared import generation

    called = []
    shared = generation._existing_video_context

    def observe(*args, **kwargs):
        called.append(kwargs)
        return shared(*args, **kwargs)

    monkeypatch.setattr(generation, "_existing_video_context", observe)
    workflow, api = _native_insert_api(_native_insert_inputs(offset=offset, count=count, target=target))
    assert len(called) == 1 and called[0]["insert_frame"] == offset
    assert called[0]["source_frames"] == called[0]["context_frames"] == count
    context = api["insert_context"]["inputs"]
    assembler = api["insert_assemble"]["inputs"]
    assert api["insert_context"]["class_type"] == "MiniMaxH3ExistingVideoMaskedContext"
    assert api["insert_assemble"]["class_type"] == "MiniMaxH3AssembleInterior"
    assert context["latent"] == ["target", 1]
    sampler = next(node for node in api.values() if node["class_type"] == "SamplerCustomAdvanced")
    assert sampler["inputs"]["latent_image"] == ["insert_context", 0]
    assert (context["insert_frame"], context["context_length"]) == (offset, count)
    assert assembler["insert_frame"] == ["insert_context", 2]
    assert assembler["preserved_frames"] == ["insert_context", 3]
    assert context["source_frames"] == assembler["source_frames"] == ["insert_source_pictures", 0]
    assert context["source_audio"] == assembler["source_audio"] == ["insert_source_audio", 0]
    assert context["source_fps"] == assembler["source_fps"] == assembler["fps"] == 24
    assert context["crop"] == assembler["crop"] == "disabled"
    assert context["audio_feather_ticks"] == 8
    source = api["99"]["inputs"]
    assert (source["start_time"], source["frame_load_cap"], source["force_rate"]) == (7 / 24, count, 24)
    assert (source["custom_width"], source["custom_height"]) == (512, 288)
    assert api["insert_source_pictures"]["inputs"]["image"] == ["99", 0]
    assert api["insert_source_audio_probe_source"]["inputs"]["audio1"] == ["99", 2]
    target_inputs = api["target"]["inputs"]
    assert (target_inputs["width"], target_inputs["height"], target_inputs["length"]) == (512, 288, target)
    assert target_inputs["ref_images.ref_image_0"] == ["reference_0", 0]
    assert assembler["continuation_images"] == ["insert_decoded_pictures", 0]
    assert assembler["continuation_audio"] == ["insert_decoded_audio", 0]
    mux = next(node["inputs"] for node in api.values() if node["class_type"] == "VHS_VideoCombine")
    assert mux["images"] == ["insert_assemble", 0] and mux["audio"] == ["insert_assemble", 1]
    assert mux["frame_rate"] == 24
    facts = workflow.metadata["insert_context"]
    assert facts["kept_interval"] == [offset, offset + count]
    assert facts["source_range"] == [7, 7 + count]
    assert facts["generated_intervals"] == [[0, offset], [offset + count, target]]
    assert facts["audio_position_ticks"] == offset * 5 // 3
    assert facts["frame_map"] == list(range(target))
    assert workflow.validate().ok


@pytest.mark.parametrize("case,message", [
    ("offset34", "insert.*offset 34.*multiple of 51"),
    ("offset50", "insert.*offset 50.*multiple of 51"),
    ("zero", "insert.*positive multiple of 51"),
    ("overflow", "insert.*does not fit"), ("no_after", "insert.*both sides"),
    ("short", "insert.*39.*51k"), ("snapped_count", "insert.*39.*51k"),
    ("silent", "insert.*paired source audio"), ("shifted_audio", "insert.*paired source audio"),
    ("edit", "insert.edit.*cannot modify insert"), ("mask_claim", "masker.*mask_claims.*insert context"),
])
def test_native_insert_refusals_precede_graph_build(monkeypatch, case, message):
    from dataclasses import replace
    from astrid.packs.h3_av.shared import generation

    choices = {"offset34": {"offset": 34}, "offset50": {"offset": 50}, "zero": {"offset": 0},
               "overflow": {"target": 89}, "no_after": {"target": 90},
               "short": {"count": 38}, "snapped_count": {"count": 40}}
    inputs = _native_insert_inputs(**choices.get(case, {}))
    if case == "silent":
        inputs = replace(inputs, placed=inputs.placed[:1])
    elif case == "shifted_audio":
        inputs = replace(inputs, placed=(inputs.placed[0], {**inputs.placed[1], "source_offset": 14001}))
    elif case == "edit":
        inputs = replace(inputs, grants=({"id": "insert.edit[0]", "stream": "video", "action": "generate",
                                         "strength": 1, "interval": [51, 52]},))
    elif case == "mask_claim":
        inputs = replace(inputs, socket_assembly={"mask_claims": [{"provider": "masker"}]})
    monkeypatch.setattr(generation, "build_generation_workflow", lambda *_args, **_kwargs: pytest.fail("graph build reached"))
    with pytest.raises(ValueError, match=message):
        generation.build_insert_workflow(inputs)


@pytest.mark.parametrize("ident,rate,frames", [("insert_source_audio", 48000, 39),
                                              ("insert_decoded_audio", 32000, 141),
                                              ("insert_decoded_audio", 32000, 158)])
@pytest.mark.parametrize("delta", [None, -78000, -1, 0, 1000])
def test_native_insert_audio_guards_reject_missing_samples_and_preserve_every_sample(ident, rate, frames, delta):
    import numpy as np
    from fractions import Fraction

    workflow, api = _native_insert_api(_native_insert_inputs(target=frames if ident == "insert_decoded_audio" else 141))
    methods = _pinned_audio_methods()
    end = round(Fraction(frames * rate, 24))
    needed = round(Fraction(frames * 40, 24)) * 800 if ident == "insert_decoded_audio" else end
    samples = None if delta is None else max(0, needed + delta)
    waveform = None if samples is None else (np.arange(2 * samples, dtype=np.float32) + 1).reshape(1, 2, samples)
    raw_id = api[f"{ident}_probe_source"]["inputs"]["audio1"][0]
    cache = {raw_id: None if waveform is None else {"waveform": waveform, "sample_rate": rate}}

    def evaluate(name):
        if name not in cache:
            node = api[name]
            arguments = {key: evaluate(value[0]) if isinstance(value, list) else value for key, value in node["inputs"].items()}
            cache[name] = methods[node["class_type"]](None, **arguments)[0]
        return cache[name]

    if samples is None or samples < needed:
        with pytest.raises(ValueError, match="within the audio length"):
            evaluate(ident)
    else:
        selected = evaluate(ident)
        assert selected["sample_rate"] == rate
        retained = min(samples, end)
        np.testing.assert_array_equal(selected["waveform"][..., :retained], waveform[..., :retained])
        if retained < end:
            np.testing.assert_array_equal(selected["waveform"][..., retained:], np.zeros((1, 2, end - retained)))
        assert selected["waveform"].shape[-1] == end
    if frames == 158:
        assert workflow.metadata["insert_context"]["decoded_audio_ticks"] == 263
        assert workflow.metadata["insert_context"]["decoded_audio_samples"] == 210400
        assert workflow.metadata["insert_context"]["generated_tail_padding_samples"] == 267


@pytest.mark.parametrize("ident,frames", [("insert_source_pictures", 39), ("insert_decoded_pictures", 141)])
@pytest.mark.parametrize("delta", [-1, 0, 1])
def test_native_insert_picture_guards_require_exact_measured_counts(ident, frames, delta):
    _, api = _native_insert_api(_native_insert_inputs())
    guard = api[f"{ident}_coverage"]["inputs"]
    assert guard["values.a"] == [f"{ident}_size", 2]
    if delta:
        with pytest.raises(ZeroDivisionError):
            eval(guard["expression"], {"__builtins__": {}}, {"a": frames + delta})
    else:
        assert eval(guard["expression"], {"__builtins__": {}}, {"a": frames}) == frames


def test_native_insert_emitted_bundle_retains_context_outputs_and_requirements(tmp_path):
    from vibecomfy.cli_loader import load_workflow_any
    from vibecomfy.security.provenance import Provenance
    from vibecomfy.workflow_bundle import emit_bundle

    workflow, original = _native_insert_api(_native_insert_inputs())
    path = tmp_path / "insert-bundle" / "workflow.py"
    emit_bundle(workflow, path, provenance=Provenance.AGENT_AUTHORED)
    restored = load_workflow_any(str(path))
    api = restored.compile("api", run_inputs={"source_video": "source_video.mkv", "reference_0": "reference_0.png"})
    assert api == original
    assert restored.validate().ok
    requirements = next(row for row in restored.requirements.custom_node_refs
                        if row["slug"] == "ComfyUI-H3-Motion-Context-MultiRef")
    assert requirements["commit"] == "361624fb406b63eb6694442eac6c895fc1533a70"
    assert set(requirements["classes"]) >= {"MiniMaxH3ExistingVideoMaskedContext", "MiniMaxH3AssembleInterior"}


def _native_insert_source(path, *, silent=False):
    import subprocess

    inputs = ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=s=64x32:r=24:d=5"]
    if not silent:
        inputs += ["-f", "lavfi", "-i", "aevalsrc=0.1*sin(2*PI*440*t)|0.1*cos(2*PI*331*t):s=48000:d=5"]
    subprocess.run([*inputs, "-frames:v", "120", "-t", "5", "-c:v", "ffv1", "-pix_fmt", "gbrp",
                    *([] if silent else ["-c:a", "pcm_s16le"]), str(path)],
                   check=True, capture_output=True, timeout=60)


@pytest.mark.parametrize("conform,source_offset", [(False, 0), (False, 7), (True, 7)])
def test_native_insert_public_job_binds_the_selected_occurrence(tmp_path, conform, source_offset):
    from vibecomfy.cli_loader import load_workflow_any
    from astrid.packs.h3_av.shared.prepare import prepare_request

    source = tmp_path / "source.mkv"
    _native_insert_source(source)
    request = normalize_request({"version": 2, "prompt": "Insert the complete selected clip.",
        "duration": "141/24", "output": {"size": [64, 32]}, "media": [
            {"id": "insert", "asset": "source", "role": "timeline", "modality": "video",
             "at": {"frame": 51}, "range": [{"frame": source_offset}, {"frame": source_offset + 39}]}]})
    prepared = prepare_request(request, asset_map={"source": str(source)},
                               **({"out_dir": tmp_path / "prepared"} if conform else {}))
    compiled = compile_preparation(prepared, out_dir=tmp_path / "compiled")
    assert "continuation" not in prepared["job"]
    assert compiled.get("continuation_timing") is None
    assert compiled["capabilities"]["generation_timing"]["raw_frames"] == 141
    conditions = prepared["job"]["contribution_snapshot"]["document"]["requirement_conditions"]
    assert "insert" in conditions and "masked_edit" not in conditions
    video, audio = sorted(prepared["job"]["placed"], key=lambda row: row["stream"], reverse=True)
    assert video["stream"] == "video" and video["interval"] == [51, 90]
    assert audio["stream"] == "audio" and audio["interval"] == [102000, 180000]
    assert video["source_offset"] == source_offset
    workflow = load_workflow_any(compiled["workflow"]["workflow.py"]["path"])
    api = workflow.compile("api", run_inputs=compiled["workflow_inputs"])
    assert api["99"]["inputs"]["start_time"] == (0 if conform else source_offset / 24)
    assert api["99"]["inputs"]["frame_load_cap"] == 39
    assert api["insert_context"]["inputs"]["insert_frame"] == 51
    assert api["insert_assemble"]["inputs"]["insert_frame"] == ["insert_context", 2]
    assert api["insert_assemble"]["inputs"]["preserved_frames"] == ["insert_context", 3]
    assert workflow.metadata["insert_context"]["source_range"] == ([0, 39] if conform else [source_offset, source_offset + 39])
    assert workflow.validate().ok


@pytest.mark.parametrize("offset,count,target,silent,message", [
    (34, 39, 141, False, "insert.*offset 34.*multiple of 51"),
    (50, 39, 141, False, "insert.*offset 50.*multiple of 51"),
    (51, 39, 89, False, "insert.*does not fit"),
    (51, 39, 90, False, "insert.*both sides"),
    (51, 38, 141, False, "insert.*39.*51k"),
    (51, 40, 141, False, "insert.*39.*51k"),
    (51, 39, 141, True, "insert.*paired source audio"),
])
def test_native_insert_public_refusals_precede_conformance_and_compilation(tmp_path, offset, count, target, silent, message):
    from astrid.packs.h3_av.shared.prepare import PreparationError, prepare_request

    source = tmp_path / "source.mkv"
    _native_insert_source(source, silent=silent)
    request = normalize_request({"version": 2, "prompt": "Refuse silently shifted or shortened inserts.",
        "duration": f"{target}/24", "output": {"size": [64, 32]}, "media": [
            {"id": "insert", "asset": "source", "role": "timeline", "modality": "video",
             "at": {"frame": offset}, "range": [{"frame": 0}, {"frame": count}]}]})
    with pytest.raises(PreparationError, match=message):
        prepare_request(request, asset_map={"source": str(source)}, out_dir=tmp_path / "prepared")
    assert not (tmp_path / "prepared").exists()


@pytest.mark.parametrize("count,nearest", [(1, "39"), (38, "39"), (40, "39 or 90"),
                                          (89, "39 or 90"), (91, "90 or 141"),
                                          (140, "90 or 141"), (142, "141 or 192")])
def test_native_insert_non_lattice_refusal_names_nearest_explicit_source_lengths(count, nearest):
    from astrid.packs.h3_av.shared.generation import build_insert_workflow

    inputs = _native_insert_inputs(count=count, target=102 + count)
    with pytest.raises(ValueError) as error:
        build_insert_workflow(inputs)
    assert str(error.value) == (
        f"insert: selected insert has {count} frames and must contain 39 + 51k frames; "
        f"nearest valid counts: {nearest} frames. Choose an explicit source range; "
        "the clip will not be shortened or enlarged automatically")
    assert inputs.placed[0]["interval"] == [51, 51 + count]


def test_joined_insert_keeps_timed_prompt_guide_and_snapshot(tmp_path):
    """The joined public path keeps exact placement and sealed soft guidance."""
    from copy import deepcopy
    from shutil import copyfile

    from PIL import Image
    from vibecomfy.cli_loader import load_workflow_any
    from astrid.packs.h3_av.shared.generation import PIKA_REF2VA_FILENAME
    from astrid.packs.h3_av.shared.stages import _resolved_job_view

    source, speaker, look, guide = (tmp_path / name for name in
                                   ("insert.mkv", "speaker.mkv", "look.png", "guide.png"))
    _native_insert_source(source)
    copyfile(source, speaker)
    Image.new("RGB", (64, 32), "red").save(look)
    Image.new("RGB", (64, 32), "green").save(guide)
    raw = {
        "version": 2, "duration": "158/24", "output": {"size": [64, 32]},
        "prompt": [
            {"during": [0, {"frame": 51}], "text": "Approach <Picture 1>."},
            {"during": [{"frame": 51}, {"frame": 90}], "text": "Keep the inserted clip."},
            {"during": [{"frame": 90}, "end"], "text": "Continue <Video 1>."},
        ],
        "media": [
            {"id": "insert", "asset": "source", "role": "timeline", "modality": "video",
             "at": {"frame": 51}, "range": [{"frame": 7}, {"frame": 46}]},
            {"id": "look", "asset": "look", "role": "reference", "modality": "image", "for": "actor"},
            {"id": "speaker", "asset": "speaker", "role": "reference", "modality": "video",
             "range": [0, 2], "audio": True, "for": "motion"},
            {"id": "last-guide", "asset": "guide", "role": "guide", "modality": "image",
             "at": {"frame": 157}},
        ],
    }
    request = normalize_request(raw)
    prepared = prepare_request(request, asset_map={"source": str(source), "speaker": str(speaker),
        "look": str(look), "guide": str(guide)}, out_dir=tmp_path / "prepared")
    keys = ("intent", "intent_digest", "request", "request_digest", "job", "job_digest", "occurrence_bindings")
    frozen = deepcopy({key: prepared[key] for key in keys})
    compiled = compile_preparation(prepared, out_dir=tmp_path / "compiled")
    assert {key: prepared[key] for key in keys} == frozen
    assert prepared["intent_digest"] == request.digest
    assert compiled["request_digest"] == prepared["request_digest"]
    assert compiled["contribution_snapshot_digest"] == prepared["job"]["contribution_snapshot"]["digest"]
    assert "continuation" not in raw and "continuation" not in prepared["job"]
    workflow = load_workflow_any(compiled["workflow"]["workflow.py"]["path"])
    api = workflow.compile("api", run_inputs=compiled["workflow_inputs"])
    expected_prompt = ("[Shot 1] Approach <Picture 1>.\n[Shot 2] At 00:02.125, Keep the inserted clip."
                       "\n[Shot 3] At 00:03.750, Continue <Video 1>.")
    assert compiled["workflow_inputs"]["prompt"] == api["target"]["inputs"]["prompt"] == expected_prompt
    assert api["target"]["inputs"]["length"] == 158
    assert api["insert_context"]["class_type"] == "MiniMaxH3ExistingVideoMaskedContext"
    context = api["insert_context"]["inputs"]
    assert (context["insert_frame"], context["context_length"]) == (51, 39)
    assert context["latent"] == ["target", 1]
    sampled = next(row["inputs"] for row in api.values() if row["class_type"] == "SamplerCustomAdvanced")
    assert sampled["latent_image"] == ["insert_context", 0]
    assert api["insert_assemble"]["class_type"] == "MiniMaxH3AssembleInterior"
    assert api["insert_assemble"]["inputs"]["insert_frame"] == ["insert_context", 2]
    assert api["insert_assemble"]["inputs"]["preserved_frames"] == ["insert_context", 3]
    assert (api["99"]["inputs"]["start_time"], api["99"]["inputs"]["frame_load_cap"]) == (0, 39)
    assert workflow.metadata["insert_context"]["source_range"] == [0, 39]
    assert workflow.metadata["insert_context"]["generated_intervals"] == [[0, 51], [90, 158]]
    assert [row["source_offset"] for row in prepared["job"]["placed"] if row["stream"] == "video"] == [7]
    assert api["timed_guide_0"]["inputs"]["frame_idx"] == 157
    assert api["timed_guide_0"]["inputs"]["latent"] == ["target", 1]
    assert compiled["socket_assembly"]["frame_map"] == list(range(158))
    assert api["target"]["inputs"]["ref_images.ref_image_0"] == ["reference_0", 0]
    assert api["target"]["inputs"]["ref_videos.ref_video_0"] == ["video_reference_0", 0]
    assert api["target"]["inputs"]["ref_video_audios.ref_video_audio_0"] == ["video_reference_0", 2]
    snapshot = prepared["job"]["contribution_snapshot"]["document"]
    assert {"insert", "generated_builder", "video_reference"} <= set(snapshot["requirement_conditions"])
    assert not {"bridge", "continuation", "masked_edit", "masked_edit_audio_mask"} & set(snapshot["requirement_conditions"])
    assert sorted(workflow.requirements.models, key=lambda row: row["name"]) == sorted(
        snapshot["model_requirements"], key=lambda row: row["name"])
    view = _resolved_job_view(prepared, compiled)
    assert view["prompt_timing"]["status"] == "soft"
    assert [row["interval"] for row in view["prompt_timing"]["segments"]] == [[0, 51], [51, 90], [90, 158]]
    assert view["guides"] == prepared["job"]["guides"]
    tags = {row["tag"]: row["for"] for row in view["tag_bindings"]}
    assert tags["<Picture 1>"] == "actor" and tags["<Video 1>"] == "motion"
    assert api["turbo_lora"]["inputs"]["lora_name"] == PIKA_REF2VA_FILENAME


@pytest.mark.parametrize("phase", [None, [0.2, 0.8]], ids=["static", "scheduled"])
def test_joined_insert_keeps_character_swap_origin_refusal(phase):
    from astrid.packs.h3_av.shared.request import H3RequestError

    adapter = {"id": "character_swap_v1", "strength": 0.7}
    if phase is not None:
        adapter["phase"] = phase
    raw = {"version": 2, "duration": "141/24", "prompt": "Insert <Picture 1> with <Video 1>.",
        "output": {"size": [64, 32]}, "settings": {"adapter": adapter}, "media": [
            {"id": "insert", "asset": "source", "role": "timeline", "modality": "video",
             "at": {"frame": 51}, "range": [{"frame": 7}, {"frame": 46}]},
            {"id": "look", "asset": "look", "role": "reference", "modality": "image"},
            {"id": "speaker", "asset": "speaker", "role": "reference", "modality": "video"},
        ]}
    with pytest.raises(H3RequestError, match=r"^character_swap_v1 requires its timeline video at frame 0$"):
        normalize_request(raw)

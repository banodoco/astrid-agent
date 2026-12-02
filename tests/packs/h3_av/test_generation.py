from __future__ import annotations

from astrid.packs.h3_av.shared.generation import generation_inputs_from_bindings

import hashlib
import json
import shutil
from dataclasses import replace
from fractions import Fraction
from pathlib import Path

import pytest
from PIL import Image

from astrid.packs.h3_av.shared.request import H3RequestError, normalize_request
from astrid.packs.h3_av.shared.prepare import PreparationError, prepare_request
from astrid.packs.h3_av.shared.compile import CompilationError, compile_preparation
from astrid.packs.h3_av.shared.generation import generation_timing
from astrid.packs.h3_av.shared.stages import _generation_intent


def test_guide_phase_partitions_active_sets_without_changing_rows():
    from copy import deepcopy
    from astrid.packs.h3_av.shared.generation import _guide_phase_ranges

    guides = [
        {"id": "constant", "resolved_frame": 0},
        {"id": "picture", "resolved_frame": 40, "phase": [0, 0.2]},
        {"id": "sound", "resolved_frame": 0, "phase": [0.3, 1]},
    ]
    before = deepcopy(guides)
    parts = _guide_phase_ranges(guides, 12.0)
    assert [row["phase"] for row in parts] == [[0, 0.2], [0.2, 0.3], [0.3, 1]]
    assert [row["guides"] for row in parts] == [(0, 1), (0,), (0, 2)]
    assert parts[0]["range"] == [0, 0.1999994450804115]
    assert parts[1]["range"] == [0.2, 0.29999974071971025]
    assert parts[2]["range"] == [0.3, 1]
    assert guides == before
    assert _guide_phase_ranges([], 12.0) == []
    assert _guide_phase_ranges([{}, {"phase": [0, 1]}], 0.01) == []


def test_guide_phase_describe_reports_h3_stock_schedule():
    from astrid.packs.h3_av.shared.generation import describe_capabilities

    guide = describe_capabilities()["guide"]
    assert guide["shared_fields"]["phase"] == {
        "default": [0, 1], "clock": "denoising_progress",
        "interval": "[start, end); end=1 includes the final boundary",
        "status": "compiles", "writer": "h3_av", "lowering": "stock_conditioning_ranges",
        "precision": "float32", "source_kind": "astrid_rule", "source_ref": "Plan 67 CS-3"}
    assert guide["family"] == "Context"
    assert not any("NKD" in name for row in guide["node_requirements"] for name in row["classes"])


@pytest.mark.parametrize("phase", [None, [], [0], [0, 0], [1, 0], [-0.1, 1],
                                        [0, 1.1], [False, 1], [0, "1"],
                                        [float("nan"), 1], [0, float("inf")], [0, 10 ** 400]])
def test_guide_phase_validation_names_the_field(phase):
    from astrid.packs.h3_av.shared.generation import _guide_phase

    with pytest.raises(ValueError, match=r"picture.phase.*0 <= start < end <= 1"):
        _guide_phase(phase, label="picture.phase")


@pytest.mark.parametrize("phase", [[0, 1e-12], [1 - 1e-12, 1], [0.2, 0.200000000001]])
def test_guide_phase_refuses_unrepresentable_float32_intervals(phase):
    from astrid.packs.h3_av.shared.generation import _guide_phase_ranges

    with pytest.raises(ValueError, match=r"picture.phase.*float32.*[Ww]iden"):
        _guide_phase_ranges([{"id": "picture", "phase": phase}], 12.0)


@pytest.mark.parametrize("shift", [0.01, 0.2, 1.32, 16.03, 64.01])
def test_guide_phase_refuses_stock_range_initial_sigma_overshoot(shift):
    from astrid.packs.h3_av.shared.generation import _guide_phase_ranges

    with pytest.raises(ValueError, match=r"picture.phase.*video_shift.*Remove.*phase"):
        _guide_phase_ranges([{"id": "picture", "phase": [0, 0.2]}], shift)
    assert _guide_phase_ranges([{"id": "picture"}], shift) == []


@pytest.mark.engine_deps
def test_guide_phase_actual_pinned_float32_sampler_boundaries(tmp_path):
    """Real CPU res_multistep/predicate; no weights, GPU or fabricated sampler."""
    import os
    import subprocess
    import sys
    from astrid.packs.h3_av.shared.generation import _guide_phase_ranges

    engine = Path(os.environ["ASTRID_H3_TESTKIT_ENGINE"])
    manifest = json.loads((Path(__file__).resolve().parents[3] / "astrid/packs/h3_av/testkit/engine.json").read_text())
    assert subprocess.check_output(["git", "-C", str(engine), "rev-parse", "HEAD"], text=True).strip() == manifest["comfyui"]["revision"]
    assert not subprocess.check_output(["git", "-C", str(engine), "status", "--porcelain", "--untracked-files=no"], text=True).strip()
    guides = [{"id": "constant"}, {"id": "picture", "phase": [0, 0.2]},
              {"id": "sound", "phase": [0.3, 0.8]}]
    payload = {str(shift): _guide_phase_ranges(guides, shift) for shift in (0.1, 1, 3, 12, 100)}
    program = r'''
import ast, json, struct, sys
from pathlib import Path
from types import SimpleNamespace
engine, payload = Path(sys.argv[1]), json.loads(sys.argv[2])
sys.path.insert(0, str(engine))
import comfy.options
comfy.options.enable_args_parsing(False)
from comfy.cli_args import args
args.cpu = True
import torch
import node_helpers
from comfy import model_sampling, samplers
from comfy.k_diffusion.sampling import sample_res_multistep
assert torch.__version__ == '2.10.0+cpu'
# nodes.py also imports unrelated audio-model dependencies. Load only these
# exact pinned stock class ASTs with real node_helpers; sampler modules above
# are actual imports, including the denoising loop and its temporal predicate.
source = ast.parse((engine / 'nodes.py').read_text())
classes = [row for row in source.body if isinstance(row, ast.ClassDef)
           and row.name in {'ConditioningSetTimestepRange', 'ConditioningCombine'}]
assert len(classes) == 2
namespace = {'node_helpers': node_helpers}
exec(compile(ast.Module(body=classes, type_ignores=[]), str(engine / 'nodes.py'), 'exec'), namespace)
Range, Combine = namespace['ConditioningSetTimestepRange'], namespace['ConditioningCombine']
def stock_rows(native, parts):
    combined = []
    for index, part in enumerate(parts):
        value = [[torch.zeros((1, 1, 1)), {'tag': index, 'guides': part['guides']}]]
        ranged = Range().set_range(value, *part['range'])[0]
        combined = Combine().combine(combined, ranged)[0]
    rows = [dict(values, model_conds={}, uuid=str(values['tag'])) for _, values in combined]
    samplers.calculate_start_end_timesteps(SimpleNamespace(model_sampling=native), rows)
    return rows
latent = torch.zeros((1, 1, 1, 1), dtype=torch.float32)
def active(rows, sigma):
    return [row['tag'] for row in rows
            if samplers.get_area_and_mult(row, latent, torch.tensor([sigma], dtype=torch.float32)) is not None]
calls, boundaries = [], []
for shift, parts in payload.items():
    native = model_sampling.ModelSamplingAV()
    native.set_parameters(shift=float(shift), audio_shift=3.)
    rows = stock_rows(native, parts)
    assert [row['guides'] for row in rows] == [[0, 1], [0], [0, 2], [0]]
    class DiagnosticDenoiser:
        inner_model = SimpleNamespace(model_patcher=SimpleNamespace(get_model_object=lambda _: native))
        def __call__(self, x, timestep, **kwargs):
            assert x.device.type == timestep.device.type == 'cpu'
            assert x.dtype == timestep.dtype == torch.float32
            chosen = [row['tag'] for row in rows if samplers.get_area_and_mult(row, x, timestep) is not None]
            assert len(chosen) == 1, (shift, float(timestep[0]), chosen)
            calls.append([shift, float(timestep[0]), chosen[0]])
            return torch.zeros_like(x)
    def sample(sigmas):
        before = len(calls)
        result = sample_res_multistep(DiagnosticDenoiser(), latent.clone(), sigmas,
                                     disable=True, noise_sampler=lambda *a: torch.zeros_like(latent))
        assert result.dtype == torch.float32 and torch.isfinite(result).all()
        return [call[2] for call in calls[before:]]
    for steps in (5, 8, 10, 20):
        chosen = sample(samplers.simple_scheduler(native, steps))
        assert len(chosen) == steps
        if shift == '12' and steps == 10:
            assert chosen == [0, 0, 1, 2, 2, 2, 2, 2, 3, 3]
    assert active(rows, 1.) == [0] and active(rows, 0.) == [3]
    for index, percent in enumerate((.2, .3, .8)):
        sigma = torch.tensor(native.percent_to_sigma(percent), dtype=torch.float32)
        points = [torch.nextafter(sigma, torch.tensor(float('inf'))).item(), sigma.item(),
                  torch.nextafter(sigma, torch.tensor(float('-inf'))).item()]
        expected = [index, index + 1, index + 1]
        observed = [sample(torch.tensor([point, 0.], dtype=torch.float32))[0] for point in points]
        assert observed == expected, (shift, percent, observed)
        naive = stock_rows(native, [{'range': [0, percent], 'guides': []}, {'range': [percent, 1], 'guides': []}])
        assert active(naive, sigma.item()) == [0, 1]  # negative control
        boundaries.append([shift, percent, points, observed])
# Demonstrate why the product refuses these selected shifts only when phased.
for shift in (.01, .2, 1.32, 16.03, 64.01):
    native = model_sampling.ModelSamplingAV()
    native.set_parameters(shift=shift, audio_shift=3.)
    assert native.sigmas[-1].item() > 1.
    plain = {'model_conds': {}, 'uuid': 'plain', 'tag': 0}
    bounded = stock_rows(native, [{'range': [0, 1], 'guides': []}])
    assert active([plain], native.sigmas[-1].item()) == [0]
    assert active(bounded, native.sigmas[-1].item()) == []
print(json.dumps({'model_calls': len(calls), 'dtype': 'float32', 'device': 'cpu',
                  'boundaries': boundaries, 'negative_controls': 15, 'overshoot_controls': 5}))
'''
    completed = subprocess.run([sys.executable, "-c", program, str(engine), json.dumps(payload)],
                               text=True, capture_output=True, env={**os.environ, "CUDA_VISIBLE_DEVICES": ""})
    (tmp_path / "actual-sampler.log").write_text(completed.stdout + completed.stderr)
    assert completed.returncode == 0, completed.stdout + completed.stderr
    report = json.loads(completed.stdout.splitlines()[-1])
    assert report["model_calls"] == 260
    assert (report["dtype"], report["device"], report["negative_controls"], report["overshoot_controls"]) == ("float32", "cpu", 15, 5)


def _phase_guide_request(tmp_path):
    image, sound = tmp_path / "guide.png", tmp_path / "guide.wav"
    Image.new("RGB", (64, 64), "blue").save(image)
    _reference_media(sound, "audio")
    return {"version": 2, "prompt": "A scene.", "duration": 3,
            "output": {"size": [64, 64]}, "settings": {"turbo": {"enabled": False}},
            "media": [
                {"id": "constant", "asset": "picture", "role": "guide", "modality": "image", "at": 4},
                {"id": "picture", "asset": "picture", "role": "guide", "modality": "image", "at": 40, "phase": [0, 0.2]},
                {"id": "sound", "asset": "sound", "role": "guide", "modality": "audio", "at": 0, "phase": [0.3, 1]},
            ]}, {"picture": str(image), "sound": str(sound)}


def _phase_guide_sealed_fixture(tmp_path):
    """Author compiler-input rows independently of public request admission."""
    raw, assets = _phase_guide_request(tmp_path)
    phases = [item.pop("phase", [0, 1]) for item in raw["media"]]
    prepared = prepare_request(normalize_request(raw), asset_map=assets)
    for row, phase in zip(prepared["job"]["guides"], phases):
        row["phase"] = phase
        row["phase_lowering"] = "full_pass" if phase == [0, 1] else "stock_conditioning_ranges"
    return prepared


def _phase_chain(api, wire):
    """Follow actual emitted AddGuide edges back to unscheduled conditioning."""
    rows = []
    while api[wire[0]]["class_type"] == "MiniMaxH3AddGuide":
        values = api[wire[0]]["inputs"]
        rows.append((values["frame_idx"], "audio" if "audio" in values else "image"))
        wire = values["positive"]
    return list(reversed(rows)), wire


def test_guide_phase_image_audio_stock_graph_sealed_view_and_noninterference(tmp_path):
    from copy import deepcopy
    from astrid.packs.h3_av.shared.stages import _resolved_job_view
    from tests.packs.h3_av.test_socket_assembly import _api

    raw, assets = _phase_guide_request(tmp_path)
    prepared = prepare_request(normalize_request(raw), asset_map=assets)
    before = deepcopy(prepared)
    compiled = compile_preparation(prepared, out_dir=tmp_path / "phased")
    api = _api(compiled)
    assert prepared == {**before, "compiled": {
        "manifest_path": compiled["manifest_path"],
        "compilation_digest": compiled["compilation_digest"],
    }}
    view = _resolved_job_view(prepared, compiled)
    assert [row["phase"] for row in view["guides"]] == [[0, 1], [0, 0.2], [0.3, 1]]
    assert [row["phase_lowering"] for row in view["guides"]] == ["full_pass", "stock_conditioning_ranges", "stock_conditioning_ranges"]
    assert [row["resolved_frame"] for row in view["guides"]] == [4, 40, 0]
    assert prepared["job"]["placed"] == prepared["job"]["conditioning"] == []
    assert view["delivered_frame_count"] == 72
    ranges = [api[f"guide_phase_{index}"]["inputs"] for index in range(3)]
    assert [(row["start"], row["end"]) for row in ranges] == [
        (0, 0.1999994450804115), (0.2, 0.29999974071971025), (0.3, 1)]
    assert [_phase_chain(api, row["conditioning"])[0] for row in ranges] == [
        [(4, "image"), (40, "image")], [(4, "image")], [(4, "image"), (0, "audio")]]
    assert all(_phase_chain(api, row["conditioning"])[1] == ["target", 0] for row in ranges)
    guide_nodes = [row["inputs"] for row in api.values() if row["class_type"] == "MiniMaxH3AddGuide"]
    assert all(row["latent"] == ["target", 1] for row in guide_nodes)
    assert all(("audio_vae" in row) != ("vae" in row) for row in guide_nodes)
    audio = next(row for row in guide_nodes if "audio" in row)
    assert api[audio["audio"][0]]["class_type"] == "TrimAudioDuration"
    assert api["guide_2"]["class_type"] == "LoadAudio"
    assert len([row for row in api.values() if row["class_type"] == "LoadAudio"]) == 1
    guider = next(row for row in api.values() if row["class_type"] == "BasicGuider")
    assert guider["inputs"]["conditioning"] == ["guide_phase_join_2", 0]
    assert not any(row["class_type"] == "NKDMiniMaxGuides" for row in api.values())
    assert not any("NKD" in name for name in compiled["workflow_inputs"])

    # Change only one guide's phase. Other sealed guide rows, loaders, shared
    # guide prefixes, target, model and sampler selection remain identical.
    raw["media"][1]["phase"] = [0.1, 0.2]
    changed = prepare_request(normalize_request(raw), asset_map=assets)
    changed_api = _api(compile_preparation(changed, out_dir=tmp_path / "changed"))
    assert [changed["job"]["guides"][i] for i in (0, 2)] == [prepared["job"]["guides"][i] for i in (0, 2)]
    for key in ("placed", "conditioning", "grants", "canvas", "prompt", "sampling", "model", "branches"):
        assert changed["job"][key] == prepared["job"][key]
    for node_id in ("guide_0", "guide_1", "guide_2", "timed_guide_0", "target", "model", "schedule", "sampler", "noise"):
        assert changed_api[node_id] == api[node_id]


def test_guide_phase_unphased_fast_path_is_identical_for_explicit_default():
    from copy import deepcopy
    from astrid.packs.h3_av.shared.generation import build_generation_workflow, guide_crop

    inputs = generation_inputs_from_bindings(references=[], prompt="A scene.", frames=72,
        model="minimax_h3_ref2va_pruned_int8_convrot.safetensors", steps=8, seed=1)
    guides = tuple({"id": name, "binding": f"guide_{index}", "modality": modality,
                    "resolved_frame": frame, "source_range": source,
                    **guide_crop(modality, frame, source, 72, label=name)}
                   for index, (name, modality, frame, source) in enumerate([
                       ("picture", "image", 40, [0, 1]), ("sound", "audio", 0, [0, 48000])]))
    before = deepcopy(guides)
    values = {"guide_0": "guide.png", "guide_1": "guide.wav"}
    implicit = build_generation_workflow(replace(inputs, guides=guides)).compile("api", run_inputs=values)
    explicit = build_generation_workflow(replace(inputs, guides=tuple({**row, "phase": [0, 1]} for row in guides))).compile("api", run_inputs=values)
    assert explicit == implicit
    assert guides == before
    assert not any(row["class_type"] == "ConditioningSetTimestepRange" for row in implicit.values())
    assert implicit["timed_guide_1"]["inputs"]["positive"] == ["timed_guide_0", 0]
    guider = next(row for row in implicit.values() if row["class_type"] == "BasicGuider")
    assert guider["inputs"]["conditioning"] == ["timed_guide_1", 0]


def test_guide_phase_stock_assembler_active_sets_and_adapter_hooks():
    from astrid.packs.h3_av.shared.generation import build_generation_workflow, guide_crop, CHARACTER_SWAP_ID

    inputs = generation_inputs_from_bindings(references=[], prompt="A scene.", frames=72,
        model="minimax_h3_ref2va_pruned_int8_convrot.safetensors", steps=8, seed=1)
    guides = tuple({"id": name, "binding": f"guide_{index}", "modality": modality,
                    "resolved_frame": frame, "source_range": source, "phase": phase,
                    **guide_crop(modality, frame, source, 72, label=name)}
                   for index, (name, modality, frame, source, phase) in enumerate([
                       ("constant", "image", 4, [0, 1], [0, 1]),
                       ("picture", "image", 40, [0, 1], [0, 0.2]),
                       ("sound", "audio", 0, [0, 48000], [0.3, 1])]))
    inputs = replace(inputs, guides=guides,
        model={**inputs.model, "adapter": {"id": CHARACTER_SWAP_ID, "strength": 0.7, "phase": [0.1, 0.8]}})
    api = build_generation_workflow(inputs).compile("api", run_inputs={
        "guide_0": "constant.png", "guide_1": "picture.png", "guide_2": "sound.wav"})
    assert [_phase_chain(api, api[f"guide_phase_{i}"]["inputs"]["conditioning"])[0] for i in range(3)] == [
        [(4, "image"), (40, "image")], [(4, "image")], [(4, "image"), (0, "audio")]]
    assert api["character_swap_phase_conditioning"]["inputs"]["cond_NEW"] == ["guide_phase_join_2", 0]
    assert api["character_swap_phase_start"]["inputs"]["start_percent"] == 0.1
    assert api["character_swap_phase_end"]["inputs"]["start_percent"] == 0.8
    assert not any(row["class_type"] == "NKDMiniMaxGuides" for row in api.values())
    assert len([row for row in api.values() if row["class_type"] == "LoadAudio"]) == 1


def test_guide_phase_empty_active_stretch_keeps_original_conditioning():
    from astrid.packs.h3_av.shared.generation import build_generation_workflow, guide_crop

    inputs = generation_inputs_from_bindings(references=[], prompt="A scene.", frames=72,
        model="minimax_h3_ref2va_pruned_int8_convrot.safetensors", steps=8, seed=1)
    guide = {"id": "picture", "binding": "guide_0", "modality": "image", "resolved_frame": 40,
             "source_range": [0, 1], "phase": [0, 0.2],
             **guide_crop("image", 40, [0, 1], 72, label="picture")}
    api = build_generation_workflow(replace(inputs, guides=(guide,))).compile(
        "api", run_inputs={"guide_0": "guide.png"})
    assert _phase_chain(api, api["guide_phase_0"]["inputs"]["conditioning"]) == ([(40, "image")], ["target", 0])
    assert api["guide_phase_1"]["inputs"]["conditioning"] == ["target", 0]
    assert api["guide_phase_1"]["inputs"]["end"] == 1


def test_guide_phase_sealed_noninterference_preserves_other_emitted_rows(tmp_path):
    from copy import deepcopy
    from astrid.packs.h3_av.shared.compile import compile_job
    from tests.packs.h3_av.test_socket_assembly import _api

    prepared = _phase_guide_sealed_fixture(tmp_path)
    job = prepared["job"]
    bindings = {key: prepared[key] for key in ("assets", "occurrence_bindings", "request_digest")}
    api = _api(compile_job(job, bindings, tmp_path / "original"))
    changed = deepcopy(job)
    changed["guides"][1]["phase"] = [0.1, 0.2]
    changed_api = _api(compile_job(changed, bindings, tmp_path / "changed"))
    assert [changed["guides"][i] for i in (0, 2)] == [job["guides"][i] for i in (0, 2)]
    for node_id in ("guide_0", "guide_2", "timed_guide_0", "timed_guide_set_0_2"):
        assert changed_api[node_id] == api[node_id]
    assert api["timed_guide_set_0_2"]["inputs"]["audio_vae"] == changed_api["timed_guide_set_0_2"]["inputs"]["audio_vae"]
    # Adding a phase to picture changes which cumulative chain contains sound,
    # but not sound's authored row or any emitted media/latent/VAE/frame value.
    without_phase = deepcopy(job)
    without_phase["guides"][1].pop("phase")
    without_phase["guides"][1]["phase_lowering"] = "full_pass"
    plain_api = _api(compile_job(without_phase, bindings, tmp_path / "without-phase"))
    assert [without_phase["guides"][i] for i in (0, 2)] == [job["guides"][i] for i in (0, 2)]
    sound = api["timed_guide_set_0_2"]["inputs"]
    plain_sound = plain_api["timed_guide_2"]["inputs"]
    assert {key: value for key, value in sound.items() if key != "positive"} == {
        key: value for key, value in plain_sound.items() if key != "positive"}


@pytest.mark.parametrize("socket", ["model", "conditioning", "guider"])
def test_guide_phase_preserves_admitted_provider_and_branch_paths(tmp_path, monkeypatch, socket):
    from astrid.packs.h3_av.shared.compile import compile_job
    from tests.packs.h3_av.test_socket_assembly import _admit_fixture, _api, _socket_inputs, _socket_provider

    prepared = _phase_guide_sealed_fixture(tmp_path)
    prepared["job"]["branches"] = [{"id": "left", "encoder": "Omni"}, {"id": "right", "encoder": "Omni"}]
    job, bindings = _admit_fixture(prepared, _socket_inputs(monkeypatch, _socket_provider(socket)))
    compiled = compile_job(job, bindings, tmp_path / "compiled")
    api = _api(compiled)
    socket_id = f"socket_fixture_{socket}_apply"
    root = [socket_id, 0] if socket == "conditioning" else ["branch_join_1", 0]
    assert all(_phase_chain(api, api[f"guide_phase_{i}"]["inputs"]["conditioning"])[1] == root for i in range(3))
    if socket == "model":
        assert api["schedule"]["inputs"]["model"] == [socket_id, 0]
    if socket == "guider":
        assert api[socket_id]["inputs"]["conditioning_in"] == ["guide_phase_join_2", 0]
        sampler = next(row for row in api.values() if row["class_type"] == "SamplerCustomAdvanced")
        assert sampler["inputs"]["guider"] == [socket_id, 0]
    assert compiled["contribution_snapshot_digest"] == job["contribution_snapshot"]["digest"]
    assert compiled["socket_assembly"]["receipt_labels"]["combination_status"] == "untested"
    assert not any(row["class_type"] == "NKDMiniMaxGuides" for row in api.values())


@pytest.mark.parametrize("socket,footprint", [
    ("sampler_wrap", {}), ("loop", {}),
    ("model", {"self_clocking": True}),
    ("model", {"writes": [{"surface": "object_patch:model_sampling"}]}),
])
def test_guide_phase_refuses_competing_clock_only_for_phased_requests(socket, footprint):
    from astrid.packs.h3_av.shared.generation import _guide_phase_provider_clock

    with pytest.raises(ValueError, match=r"guides.phase.*fixture.*Remove guide phase"):
        _guide_phase_provider_clock({"document": {"footprints": {"fixture": footprint}}},
                                    {"lowerings": [{"provider": "fixture", "socket": socket}]})
    _guide_phase_provider_clock({"document": {"footprints": {"fixture": {"writes": []}}}},
                                {"lowerings": [{"provider": "fixture", "socket": "model"}]})


@pytest.mark.parametrize("socket", ["sampler_wrap", "loop"])
def test_guide_phase_clock_provider_refusal_preserves_unphased_sealed_compile(tmp_path, monkeypatch, socket):
    from astrid.packs.h3_av.shared.compile import compile_job
    from tests.packs.h3_av.test_socket_assembly import _admit_fixture, _api, _socket_inputs, _socket_provider

    image = tmp_path / "guide.png"
    Image.new("RGB", (64, 64)).save(image)
    raw = {"version": 2, "duration": 1, "prompt": "A scene.", "output": {"size": [64, 64]},
           "settings": {"turbo": {"enabled": False}}, "media": [
               {"id": "picture", "asset": "guide", "role": "guide", "modality": "image", "at": -1}]}
    provider = _socket_inputs(monkeypatch, _socket_provider(socket))
    prepared = prepare_request(normalize_request(raw), asset_map={"guide": str(image)})
    job, bindings = _admit_fixture(prepared, provider)
    plain = _api(compile_job(job, bindings, tmp_path / "plain"))
    assert not any(row["class_type"] == "ConditioningSetTimestepRange" for row in plain.values())
    prepared = prepare_request(normalize_request(raw), asset_map={"guide": str(image)})
    prepared["job"]["guides"][0].update(phase=[0.3, 1], phase_lowering="stock_conditioning_ranges")
    job, bindings = _admit_fixture(prepared, provider)
    with pytest.raises(CompilationError, match=rf"guides.phase.*fixture.{socket}.*Remove guide phase"):
        compile_job(job, bindings, tmp_path / "refused")
    assert not list((tmp_path / "refused").rglob("workflow.py"))


@pytest.mark.parametrize("placement,delivered,picture_frame,sampled_picture,sampled_audio", [
    ("prefix", 144, 130, 49, 62),
    ("bridge", 222, 130, 49, 140),
    ("insert", 141, 20, 20, 140),
])
def test_guide_phase_joined_placements_keep_native_mapping_and_unphased_fast_path(
        tmp_path, placement, delivered, picture_frame, sampled_picture, sampled_audio):
    """Public phase admission reaches the accepted placement's shared sampler."""
    from copy import deepcopy
    import subprocess
    from vibecomfy.cli_loader import load_workflow_any
    from astrid.packs.h3_av.shared.stages import _resolved_job_view

    source, picture, sound = (tmp_path / name for name in ("source.mkv", "guide.png", "guide.wav"))
    subprocess.run([
        "ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "color=c=blue:s=64x32:r=24",
        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000", "-frames:v", "120",
        "-t", "5", "-c:v", "ffv1", "-c:a", "pcm_s16le", str(source),
    ], check=True, capture_output=True)
    Image.new("RGB", (64, 32), "green").save(picture)
    _reference_media(sound, "audio")
    raw = {"version": 2, "duration": str(Fraction(delivered, 24)), "prompt": "Continue the scene.",
           "output": {"size": [64, 32]}, "settings": {"turbo": {"enabled": False}}, "media": [
               {"id": "owner", "asset": "source", "role": "timeline", "modality": "video",
                "at": {"frame": 51 if placement == "insert" else 0},
                "range": [{"frame": 0}, {"frame": 39 if placement == "insert" else 120}]}]}
    if placement == "prefix":
        raw["continuation"] = True  # Exercise the returned native-prefix canvas guard.
    elif placement == "bridge":
        raw["media"].append({"id": "right", "asset": "source", "role": "timeline", "modality": "video",
                             "at": {"frame": 183}, "range": [{"frame": 0}, {"frame": 39}]})
    raw["media"].extend([
        {"id": "picture", "asset": "picture", "role": "guide", "modality": "image", "at": {"frame": picture_frame}},
        {"id": "sound", "asset": "sound", "role": "guide", "modality": "audio", "at": {"frame": delivered - 1}},
    ])
    assets = {"source": str(source), "picture": str(picture), "sound": str(sound)}
    results = {}
    stable_bindings = None
    for mode in ("implicit", "full", "phased"):
        authored = deepcopy(raw)
        if mode != "implicit":
            for guide, phase in zip(authored["media"][-2:], [[0, 0.2], [0.3, 1]]):
                guide["phase"] = phase if mode == "phased" else [0, 1]
        prepared = prepare_request(normalize_request(authored), asset_map=assets)
        before = deepcopy(prepared)
        compiled = compile_preparation(prepared, out_dir=tmp_path / mode)
        assert prepared == {**before, "compiled": {
            "manifest_path": compiled["manifest_path"], "compilation_digest": compiled["compilation_digest"]}}
        workflow = load_workflow_any(compiled["workflow"]["workflow.py"]["path"])
        if stable_bindings is None:
            stable_bindings = compiled["workflow_inputs"]
        assert set(compiled["workflow_inputs"]) == set(stable_bindings)
        # The same public assets bind all three emitted graphs; output-directory
        # differences are not changes to their unphased graph structure.
        api = workflow.compile("api", run_inputs=stable_bindings)
        results[mode] = prepared, compiled, api
        view = _resolved_job_view(prepared, compiled)
        assert view["guides"] == prepared["job"]["guides"]
        assert [row["resolved_frame"] for row in view["guides"]] == [picture_frame, delivered - 1]
        assert [row["phase"] for row in view["guides"]] == (
            [[0, 0.2], [0.3, 1]] if mode == "phased" else [[0, 1], [0, 1]])
        assert compiled["contribution_snapshot_digest"] == prepared["job"]["contribution_snapshot"]["digest"]
        assert api[f"{placement}_context"]["inputs"]["latent"] == ["target", 1]
        sampler = next(row for row in api.values() if row["class_type"] == "SamplerCustomAdvanced")
        assert sampler["inputs"]["latent_image"] == [f"{placement}_context", 0]
        assert compiled["socket_assembly"]["frame_map"][sampled_picture] == picture_frame
        assert compiled["socket_assembly"]["frame_map"][sampled_audio] == delivered - 1
        assert not any(row["class_type"] == "NKDMiniMaxGuides" for row in api.values())

    plain_job, plain_compiled, plain_api = results["implicit"]
    phased_job, phased_compiled, phased_api = results["phased"]
    assert results["full"][2] == plain_api
    assert not any(row["class_type"] == "ConditioningSetTimestepRange" for row in plain_api.values())
    ranges = [phased_api[f"guide_phase_{index}"]["inputs"] for index in range(3)]
    assert [(row["start"], row["end"]) for row in ranges] == [
        (0, 0.1999994450804115), (0.2, 0.29999974071971025), (0.3, 1)]
    assert [_phase_chain(phased_api, row["conditioning"])[0] for row in ranges] == [
        [(sampled_picture, "image")], [], [(sampled_audio, "audio")]]
    assert all(_phase_chain(phased_api, row["conditioning"])[1] == ["target", 0] for row in ranges)
    audio = next(row["inputs"] for row in phased_api.values()
                 if row["class_type"] == "MiniMaxH3AddGuide" and "audio" in row["inputs"])
    assert phased_api[audio["audio"][0]]["inputs"]["duration"] == 1 / 40
    assert phased_compiled["socket_assembly"]["frame_map"] == plain_compiled["socket_assembly"]["frame_map"]
    for key in ("placed", "conditioning", "grants", "canvas", "prompt", "sampling", "model", "branches"):
        assert phased_job["job"][key] == plain_job["job"][key]
    for node_id in ("target", "model", "schedule", "sampler", "noise", f"{placement}_context"):
        assert phased_api[node_id] == plain_api[node_id]


def test_guide_phase_joined_frame_hold_stays_active_without_new_authored_occurrences(tmp_path):
    from tests.packs.h3_av.test_socket_assembly import _api

    image = tmp_path / "still.png"
    Image.new("RGB", (64, 64), "red").save(image)
    raw = {"version": 2, "duration": 3, "prompt": "Animate", "output": {"size": [64, 64]}, "media": [
        {"id": "soft-first", "asset": "still", "role": "guide", "modality": "image",
         "at": {"frame": 17}, "phase": [0, 0.2]},
        {"id": "exact", "asset": "still", "role": "timeline", "modality": "image",
         "at": {"frame": 61}, "hold": "frame"}]}
    prepared = prepare_request(normalize_request(raw), asset_map={"still": str(image)})
    compiled = compile_preparation(prepared, out_dir=tmp_path / "compiled")
    api = _api(compiled)
    ranges = [api[f"guide_phase_{index}"]["inputs"] for index in range(2)]
    assert [(row["start"], row["end"]) for row in ranges] == [(0, 0.1999994450804115), (0.2, 1)]
    assert [_phase_chain(api, row["conditioning"])[0] for row in ranges] == [
        [(17, "image"), (61, "image")], [(61, "image")]]
    held = [row["inputs"] for row in api.values()
            if row["class_type"] == "MiniMaxH3AddGuide" and row["inputs"]["frame_idx"] == 61]
    assert len(held) == 2 and held[0]["image"] == held[1]["image"]
    assert api[held[0]["image"][0]]["class_type"] == "LoadImage"
    assert all(row["latent"] == ["target", 1] for row in held)
    assert [row["occurrence"] for row in prepared["job"]["guides"]] == ["occurrence-1"]
    assert [row["phase"] for row in prepared["job"]["guides"]] == [[0, 0.2]]
    assert [row["occurrence"] for row in prepared["job"]["placed"]] == ["occurrence-2"]
    assert len(prepared["occurrence_bindings"]) == 2
    assert prepared["job"]["conditioning"] == []


def _compile_admitted_request(request, files: dict[str, Path], destination: Path) -> dict:
    prepared = prepare_request(request, asset_map={name: str(path) for name, path in files.items()})
    return compile_preparation(prepared, out_dir=destination)


def _reference_media(path: Path, modality: str, *, timeline: bool = False) -> None:
    import subprocess

    duration = 6 if timeline else 4 if modality == "video" else 2
    command = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y"]
    if modality == "video":
        size = "1024x576" if timeline else "64x64"
        command += ["-f", "lavfi", "-i", f"color=c=blue:s={size}:r=24:d={duration}"]
    command += ["-f", "lavfi", "-i", f"sine=frequency=440:sample_rate=48000:duration={duration}"]
    if modality == "video":
        command += ["-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "pcm_s16le", "-ac", "2", "-f", "matroska"]
    else:
        command += ["-c:a", "pcm_s16le", "-ac", "2", "-f", "wav"]
    subprocess.run([*command, str(path)], check=True, capture_output=True)


def _locked_model_workflow(**kwargs):
    from astrid.packs.h3_av.shared.generation import build_generation_workflow

    return build_generation_workflow(generation_inputs_from_bindings(
        references=["reference.png"], prompt="A scene.", frames=24,
        model="minimax_h3_ref2va_pruned_int8_convrot.safetensors", steps=8, seed=1,
        **kwargs,
    ))


def test_generation_assets_use_recipe_lock_revisions():
    from astrid.core.generation.engine_recipe import load_recipe_model_lock
    from astrid.packs.h3_av.shared import generation

    lock = load_recipe_model_lock("comfyui", "linux-x86_64-cu130")
    workflow = _locked_model_workflow(adapter_strength=0.7)
    assets = {f'{row["subdir"]}/{row["name"]}': row for row in workflow.metadata["model_assets"]}
    assert len(lock.models) == 5
    assert set(assets) == {model.destination for model in lock.models} | {
        f"loras/{generation.CHARACTER_SWAP_FILENAME}"
    }
    for model in lock.models:
        assert assets[model.destination]["url"] == (
            f"https://huggingface.co/{model.repository}/resolve/{model.revision}/{model.path}"
        )
    character = assets[f"loras/{generation.CHARACTER_SWAP_FILENAME}"]
    assert character["url"] == (
        f"https://huggingface.co/{generation.CHARACTER_SWAP_REPOSITORY}/resolve/"
        f"{generation.CHARACTER_SWAP_REVISION}/{generation.CHARACTER_SWAP_FILENAME}"
    )
    assert character["hf_revision"] == generation.CHARACTER_SWAP_REVISION
    assert f"loras/{generation.TURBO_FILENAME}" not in {
        f'{row["subdir"]}/{row["name"]}'
        for row in _locked_model_workflow(turbo_enabled=False).metadata["model_assets"]
    }


def test_generation_binds_standalone_audio_to_audio_typed_reference_port():
    workflow = _locked_model_workflow(audio_references=[{"binding": "audio_reference_0"}])
    target = workflow.nodes["target"]
    ports = dict(zip(target.native_input_names, target.native_input_types, strict=True))
    assert ports["ref_audios.ref_audio_0"] == "AUDIO"
    assert workflow.inputs["audio_reference_0"].media_semantics == "audio"


def test_builder_reference_port_counts_match_the_limits_table():
    from astrid.packs.h3_av.shared.generation import LIMITS, build_generation_workflow

    capacities = LIMITS["reference"]["limits"]["builder_slots"]["value"]
    workflow = build_generation_workflow(generation_inputs_from_bindings(
        references=[f"image-{index}" for index in range(capacities["image"])],
        video_references=[{"binding": f"video-{index}"} for index in range(capacities["video"])],
        audio_references=[{"binding": f"audio-{index}"} for index in range(capacities["audio"])],
        prompt="A scene", frames=24, model="minimax_h3_ref2va_pruned_int8_convrot.safetensors", steps=8, seed=1,
    ))
    target = workflow.nodes["target"]
    ports = dict(zip(target.native_input_names, target.native_input_types, strict=True))
    assert sum(name.startswith("ref_images.") for name in ports) == capacities["image"]
    assert sum(name.startswith("ref_videos.") for name in ports) == capacities["video"]
    assert sum(name.startswith("ref_audios.") for name in ports) == capacities["audio"]
    assert all(ports[f"ref_audios.ref_audio_{index}"] == "AUDIO" for index in range(capacities["audio"]))
    dimensions = LIMITS["settings"]["limits"]["canvas_dimension"]["value"]
    assert (dimensions["min"], dimensions["max"], dimensions["multiple"]) == (32, 16384, 32)


def test_builder_rejects_one_past_standalone_audio_slots():
    from astrid.packs.h3_av.shared.generation import LIMITS, build_generation_workflow

    with pytest.raises(ValueError, match="at most three standalone audio references"):
        build_generation_workflow(generation_inputs_from_bindings(references=["image-0"], audio_references=[
            {"binding": f"audio-{index}"} for index in range(LIMITS["reference"]["limits"]["builder_slots"]["value"]["audio"] + 1)
        ], prompt="A scene", frames=24, model="minimax_h3_ref2va_pruned_int8_convrot.safetensors", steps=8, seed=1))


def test_limits_match_the_pinned_cached_h3_node_schema():
    from astrid.packs.h3_av.shared.generation import LIMITS

    import vibecomfy

    cache = Path(vibecomfy.__file__).parent / "porting/cache/object_info/comfy_core@cpu-runtime.json"
    classes = json.loads(cache.read_text())
    schema = classes["MiniMaxH3ReferenceToVideo"]
    assert schema["git_commit"] == "6bfaacc67c2103481e5f0c84d75257cd0581d86a"
    optional = schema["inputs"]["optional"]
    slots = LIMITS["reference"]["limits"]["builder_slots"]["value"]
    assert optional["ref_images"][1]["template"]["max"] == slots["image"]
    assert optional["ref_videos"][1]["template"]["max"] == slots["video"]
    assert optional["ref_audios"][1]["template"]["max"] == slots["audio"]
    width = schema["inputs"]["required"]["width"][1]
    height = schema["inputs"]["required"]["height"][1]
    for dim in (width, height):
        assert (dim["min"], dim["max"], dim["step"]) == (
            LIMITS["settings"]["limits"]["canvas_dimension"]["value"]["min"],
            LIMITS["settings"]["limits"]["canvas_dimension"]["value"]["max"],
            LIMITS["settings"]["limits"]["canvas_dimension"]["value"]["multiple"],
        )


@pytest.mark.parametrize("invalid", [
    {"revision": None}, {"revision": "main"}, {"repository": None},
    {"path": None}, {"url": "https://huggingface.co/owner/repo/resolve/main/model"},
])
def test_generation_rejects_incomplete_or_unpinned_lock_entry(monkeypatch, invalid):
    from astrid.packs.h3_av.shared import generation

    from astrid.core.generation.engine_recipe import load_recipe_model_lock
    lock = load_recipe_model_lock("comfyui", "linux-x86_64-cu130")
    broken = replace(lock.models[0], **invalid)
    _install_lock(replace(lock, models=(broken, *lock.models[1:])))
    with pytest.raises(ValueError, match="pinned Hugging Face source"):
        _locked_model_workflow()


@pytest.mark.parametrize("variant", ["default", "fl2v"])
def test_generation_rejects_missing_required_lock_destination(monkeypatch, variant):
    from astrid.packs.h3_av.shared import generation
    from astrid.core.generation.engine_recipe import load_recipe_model_lock

    # The selected LoRA varies with the active graph (2c58a6b21).
    kwargs = {} if variant == "default" else {"turbo_filename": generation.TURBO_FILENAME}
    lock = load_recipe_model_lock("comfyui", "linux-x86_64-cu130")
    active = {f'{row["subdir"]}/{row["name"]}' for row in _locked_model_workflow(**kwargs).metadata["model_assets"]}
    required = [model for model in lock.models if model.destination in active]
    assert {model.destination for model in required} == active
    assert len(required) == 5
    for missing in required:
        _install_lock(replace(lock, models=tuple(model for model in lock.models if model is not missing)))
        with pytest.raises(ValueError, match="missing destination") as error:
            _locked_model_workflow(**kwargs)
        assert missing.destination in str(error.value)
        _install_lock(lock)



def _install_lock(lock):
    """Hand the pack a modified model lock through its engine facts (the autouse fixture restores them)."""
    from astrid.core.generation.engine_facts import comfyui_facts
    from astrid.packs.h3_av.shared import engine_facts
    engine_facts.install(replace(comfyui_facts(), locked_models=lambda: {m.destination: m for m in lock.models}))


def request(count=4, **updates):
    raw = {"version": 2, "prompt": "A scene", "duration": 15,
           "media": [{"asset": f"image-{i}", "role": "reference", "modality": "image"}
                     for i in range(count)],
           "settings": {"steps": 8, "seed": 42}}
    raw.update(updates)
    return normalize_request(raw)


@pytest.mark.parametrize("updates,error,message", [
    ({"source": {"asset": "video"}}, H3RequestError,
     "request contains unsupported field(s): source"),
    ({"media": [{"asset": "image-0", "role": "reference", "modality": "image", "at": {"frame": 0}}]},
     H3RequestError, "media[0] reference entries cannot contain placement or edit fields"),
    ({"duration": 15.01}, H3RequestError, "duration is not representable on the native clock"),
    ({"duration": Fraction(1, 6)}, PreparationError,
     "job length frames 5..3600: requested duration exceeds the node grid"),
    ({"duration": Fraction(3593, 24)}, PreparationError,
     "job length frames 5..3600: requested duration exceeds the node grid"),
    ({"duration": float("inf")}, H3RequestError, "duration must be a rational number"),
    ({"media": [{"asset": "image-0", "role": "reference", "modality": "image"}] * 10}, PreparationError,
     "builder slots {'image': 9, 'video': 3, 'audio': 3}: image has 10 references (limit 9)"),
    ({"changes": {"video": [], "audio": [{"during": [0, 1], "action": "preserve"}]}},
     H3RequestError, "request contains unsupported field(s): changes"),
])
def test_unsupported_generation_requests_fail_at_admission(tmp_path, updates, error, message):
    image = tmp_path / "reference.png"
    Image.new("RGB", (32, 32)).save(image)
    with pytest.raises(error) as caught:
        prepare_request(request(1, **updates), asset_map={"image-0": str(image)})
    assert str(caught.value) == message


def test_generation_timing_covers_original_fifteen_second_request():
    assert generation_timing(15) == {"fps": 24, "requested_frames": 360,
                                   "raw_frames": 362, "trim_tail_frames": 2, "duration": 15}


@pytest.mark.integration
def test_reference_must_decode_as_still_image(tmp_path: Path):
    path = tmp_path / "fake.png"
    path.write_bytes(b"not an image")
    with pytest.raises(PreparationError) as caught:
        prepare_request(request(1), asset_map={"image-0": str(path)})
    assert str(caught.value) == "occurrence-1.range must have end > start on its video clock"






def _runpod_request():
    return {
        "target": {"kind": "runpod", "pod_id": "original-pod",
                   "provider_account_ref": "account-1",
                   "storage": {"network_volume_id": "original-volume"}},
        "remote_activation_required": True,
        "lifecycle": {"mode": "leave_running"},
    }


def _canonical_result(**changes):
    from astrid.sdk.results import InvocationResult
    return InvocationResult(
        capability_id="vibecomfy.run", capability_type="executor", native_kind="executor",
        kernel_task_id="task-1", kernel_run_id="run-1", kernel_attempt_id="attempt-1",
        **{"ok": True, **changes},
    )


@pytest.fixture
def prepared_client(tmp_path):
    from types import SimpleNamespace
    from unittest.mock import Mock
    from astrid.packs.runpod.prepared_task import PreparedWorkerSelection
    final = _canonical_result()
    underlying = SimpleNamespace(invoke_result=Mock(side_effect=[_canonical_result(), final]))

    def show(task_id):
        assert task_id == "task-1"
        return {"task_id": task_id, "run_id": "run-1", "attempt_id": "attempt-1",
                "capability_id": "vibecomfy.run",
                "state": "queued" if underlying.invoke_result.call_count == 1 else "succeeded",
                "execution_binding": {"effective_target": _runpod_request()["target"]}}

    underlying.tasks = SimpleNamespace(show=show)
    owner = SimpleNamespace(ensure_for_task=Mock(), retire_after_task=Mock())
    factory = Mock(return_value=owner)
    selection = PreparedWorkerSelection(
        claim_handle_path=tmp_path / "claim.json", deployment_profile_path=tmp_path / "profile.json",
        staging_inputs_path=tmp_path / "staging.json", journal_dir=tmp_path / "owner-journal",
        target=_runpod_request()["target"], deployment_profile={}, staging_inputs={},
        composition_factory=factory,
    )
    prepared = selection.bind_client(
        underlying, workflow_path=tmp_path / "workflow.py",
        workflow_bundle_path=tmp_path, workflow_inputs={"seed": 0},
    )
    prepared.invoke_result = Mock(wraps=prepared.invoke_result)
    return prepared, underlying, owner, factory, final
















def test_source_free_audio_trim_compiles_to_bound_audio_graph(tmp_path):
    import subprocess
    from vibecomfy.cli_loader import load_workflow_any
    from astrid.packs.h3_av.shared.request_v2 import normalize_v2

    image = tmp_path / "image.png"
    audio = tmp_path / "audio.wav"
    Image.new("RGB", (32, 32)).save(image)
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "sine=sample_rate=48000", "-t", "5", str(audio)], check=True)
    raw = {"version": 2, "prompt": "A scene", "duration": 6, "media": [
        {"asset": "image", "role": "reference", "modality": "image"},
        {"asset": "audio", "role": "reference", "modality": "audio", "range": [1, 4]},
    ]}
    prepared = prepare_request(normalize_v2(raw), asset_map={"image": str(image), "audio": str(audio)})
    compiled = compile_preparation(prepared, out_dir=tmp_path / "compiled")
    capabilities = compiled["capabilities"]
    assert capabilities["references"] == 1
    assert capabilities["reference_order"] == ["image"]
    assert capabilities["audio_references"] == 1
    assert capabilities["audio_reference_order"] == ["audio"]
    assert not any("image references only" in text for text in compiled["limitations"])
    assert prepared["resource_estimate"]["requested_target_rows"] == 144
    assert prepared["resource_estimate"]["target_rows"] == 158
    assert prepared["resource_estimate"]["target_raw_rgb_bytes"] == 158 * 1024 * 576 * 3
    workflow = load_workflow_any(compiled["workflow"]["workflow.py"]["path"])
    api = workflow.compile("api", run_inputs=compiled["workflow_inputs"])
    target = next(row for row in api.values() if row["class_type"] == "MiniMaxH3ReferenceToVideo")
    trim = api[target["inputs"]["ref_audios.ref_audio_0"][0]]
    assert trim["class_type"] == "TrimAudioDuration"
    assert trim["inputs"]["start_index"] == 1
    assert trim["inputs"]["duration"] == 3
    assert api[trim["inputs"]["audio"][0]]["class_type"] == "LoadAudio"


def test_source_free_video_reference_binds_occurrence_and_prompt_tag(tmp_path):
    from vibecomfy.cli_loader import load_workflow_any
    from astrid.packs.h3_av.shared.request_v2 import normalize_v2

    image = tmp_path / "image.png"
    video = tmp_path / "video.mp4"
    Image.new("RGB", (32, 32)).save(image)
    _reference_media(video, "video")
    request = normalize_v2({"version": 2, "prompt": "A scene with <Video 1>", "duration": 6, "media": [
        {"asset": "image", "role": "reference", "modality": "image"},
        {"asset": "video", "role": "reference", "modality": "video", "audio": False},
    ]})
    compiled = _compile_admitted_request(request, {"image": image, "video": video}, tmp_path / "out")
    row = compiled["capabilities"]["conditioning"][1]
    assert row["occurrence"] == request.value["media"][1]["occurrence_id"]
    assert row["input_binding"]["binding"] == "video_reference_0"
    assert row["tag"] == "<Video 1>"
    workflow = load_workflow_any(compiled["workflow"]["workflow.py"]["path"])
    api = workflow.compile("api", run_inputs=compiled["workflow_inputs"])
    target = next(node for node in api.values() if node["class_type"] == "MiniMaxH3ReferenceToVideo")
    assert target["inputs"]["prompt"] == "A scene with <Video 1>"
    loader = api[target["inputs"]["ref_videos.ref_video_0"][0]]
    assert loader["class_type"] == "VHS_LoadVideoFFmpeg"
    assert loader["inputs"]["video"] == compiled["workflow_inputs"]["video_reference_0"]


def test_sixteen_seconds_compiles_and_warns(tmp_path):
    from vibecomfy.cli_loader import load_workflow_any
    image = tmp_path / "reference.png"
    Image.new("RGB", (32, 32)).save(image)
    prepared = prepare_request(normalize_request({
        "version": 2, "prompt": "A subject crosses the scene in <Picture 1>.", "duration": 16,
        "media": [{"asset": "image-0", "role": "reference", "modality": "image"}],
        "settings": {"steps": 8, "seed": 42},
    }), asset_map={"image-0": str(image)})
    assert prepared["warnings"][0]["limit"] == "job_duration_seconds"
    compiled = compile_preparation(prepared, out_dir=tmp_path / "compiled-16")
    workflow = load_workflow_any(compiled["workflow"]["workflow.py"]["path"])
    api = workflow.compile("api", run_inputs=compiled["workflow_inputs"])
    target = next(row for row in api.values() if row["class_type"] == "MiniMaxH3ReferenceToVideo")
    assert target["inputs"]["length"] == 396


def test_node_frame_grid_maximum():
    assert generation_timing(3592 / 24)["raw_frames"] == 3592
    with pytest.raises(ValueError, match="job length frames"):
        generation_timing(3593 / 24)
    with pytest.raises(ValueError, match="job length frames"):
        generation_timing(4 / 24)
    from astrid.packs.h3_av.shared.generation import build_generation_workflow
    with pytest.raises(ValueError, match="job length frames"):
        build_generation_workflow(generation_inputs_from_bindings(references=["i"], prompt="scene", frames=3593, model="minimax_h3_ref2va_pruned_int8_convrot.safetensors", steps=8, seed=1))


def test_source_free_mixed_reference_tags_follow_connected_soundtracks(tmp_path):
    from vibecomfy.cli_loader import load_workflow_any
    from astrid.packs.h3_av.shared.request_v2 import normalize_v2

    image, video, audio = (tmp_path / name for name in ("image.png", "video.mp4", "voice.wav"))
    Image.new("RGB", (32, 32)).save(image)
    _reference_media(video, "video")
    _reference_media(audio, "audio")
    request = normalize_v2({"version": 2, "prompt": "<Picture 1> <Video 1> <Audio 1> <Audio 2>", "duration": 6, "media": [
        {"asset": "voice", "role": "reference", "modality": "audio"},
        {"asset": "video", "role": "reference", "modality": "video", "audio": True},
        {"asset": "image", "role": "reference", "modality": "image"},
    ]})
    compiled = _compile_admitted_request(request, {"image": image, "video": video, "voice": audio}, tmp_path / "out")
    rows = compiled["capabilities"]["conditioning"]
    assert [(row["occurrence"], row["tag"]) for row in rows] == [
        (request.value["media"][2]["occurrence_id"], "<Picture 1>"),
        (request.value["media"][1]["occurrence_id"], "<Video 1>"),
        (request.value["media"][0]["occurrence_id"], "<Audio 2>"),
    ]
    assert rows[1]["input_binding"]["soundtrack"]["tag"] == "<Audio 1>"
    caps = compiled["capabilities"]
    assert caps["references"] == 1 and caps["reference_count_modality"] == "image"
    assert caps["effective_reference_count"] == 3
    assert caps["reference_modality_counts"] == {"image": 1, "video": 1, "audio": 1}
    assert caps["effective_audio_tags"] == ["<Audio 1>", "<Audio 2>"]
    assert caps["effective_reference_order"] == [row["occurrence"] for row in rows]
    workflow = load_workflow_any(compiled["workflow"]["workflow.py"]["path"])
    api = workflow.compile("api", run_inputs=compiled["workflow_inputs"])
    target = next(node for node in api.values() if node["class_type"] == "MiniMaxH3ReferenceToVideo")
    video_port = target["inputs"]["ref_videos.ref_video_0"]
    assert target["inputs"]["ref_video_audios.ref_video_audio_0"] == [video_port[0], 2]
    audio_port = target["inputs"]["ref_audios.ref_audio_0"]
    trim = api[audio_port[0]]
    assert trim["class_type"] == "TrimAudioDuration"
    assert trim["inputs"]["start_index"] == 0.0
    assert trim["inputs"]["duration"] == 2.0
    audio_port = trim["inputs"]["audio"]
    assert api[audio_port[0]]["inputs"]["audio"] == compiled["workflow_inputs"]["audio_reference_0"]


def test_unbound_generated_reference_tag_is_refused(tmp_path):
    from astrid.packs.h3_av.shared.request_v2 import normalize_v2
    image = tmp_path / "image.png"
    Image.new("RGB", (32, 32)).save(image)
    request = normalize_v2({"version": 2, "prompt": "<Audio 1> and <ordinary text>", "duration": 6, "media": [
        {"asset": "image", "role": "reference", "modality": "image"},
    ]})
    with pytest.raises(CompilationError, match="prompt reference tag <Audio 1> has no effective binding"):
        _compile_admitted_request(request, {"image": image}, tmp_path / "out")
    allowed = normalize_v2({"version": 2, "prompt": "A scene with <ordinary text>", "duration": 6, "media": [
        {"asset": "image", "role": "reference", "modality": "image"},
    ]})
    assert _compile_admitted_request(allowed, {"image": image}, tmp_path / "allowed")["status"] == "compiled"


@pytest.mark.parametrize("location", ["request", "occurrence"])
def test_forged_request_reference_tags_are_refused(location):
    raw = {"version": 2, "prompt": "A scene", "duration": 6, "media": [
        {"asset": "image", "role": "reference", "modality": "image"},
    ]}
    if location == "request":
        raw["model_tags"] = {"image": "<Picture 42>"}
    else:
        raw["media"][0]["model_tag"] = "<Picture 42>"
    with pytest.raises(H3RequestError, match="unsupported field"):
        normalize_request(raw)


def test_graph_custom_node_requirements_follow_used_lowerings_and_pins():
    from astrid.core.generation.engine_facts import comfyui_facts
    pins = comfyui_facts().custom_node_sources()
    plain = _locked_model_workflow()
    with_video = _locked_model_workflow(video_references=[{"binding": "video_reference_0", "audio": False}])
    def rows(workflow):
        return {row["slug"]: row for row in workflow.requirements.custom_node_refs}
    plain_rows, video_rows = rows(plain), rows(with_video)
    for name, pin in pins.items():
        if name in plain_rows:
            assert plain_rows[name]["url"] == pin.repository
            assert plain_rows[name]["commit"] == pin.revision
    assert "VHS_LoadVideoFFmpeg" not in plain_rows["ComfyUI-VideoHelperSuite"]["classes"]
    assert "VHS_LoadVideoFFmpeg" in video_rows["ComfyUI-VideoHelperSuite"]["classes"]


@pytest.mark.parametrize("media", [[],
    [{"asset": "video", "role": "reference", "modality": "video", "audio": False}],
    [{"asset": "audio", "role": "reference", "modality": "audio"}],
    [{"asset": "video", "role": "reference", "modality": "video", "audio": False},
     {"asset": "audio", "role": "reference", "modality": "audio"}],
])
def test_source_free_without_image_compiles_with_correct_documented_use_note(monkeypatch, tmp_path, media):
    from vibecomfy.cli_loader import load_workflow_any
    from astrid.packs.h3_av.shared import generation, prepare
    from astrid.packs.h3_av.shared.request_v2 import normalize_v2

    request = normalize_v2({"version": 2, "prompt": "A scene", "duration": 6, "media": media})
    with monkeypatch.context() as dry_probe:
        dry_probe.setattr(prepare, "_resolve_assets", lambda *_: [])
        dry_probe.setattr(prepare, "_admit_conditioning", lambda *_: [])
        dry_probe.setattr(prepare, "_validate_mask_assets", lambda *_: None)
        dry_probe.setattr(prepare, "_check_source_av_rates", lambda *_: None)
        dry_probe.setattr(prepare, "_v2_mask_schedule", lambda *_args, **_kwargs: {"status": "ready"})
        dry_run = prepare.prepare_request(request)
    notes = [row for row in dry_run["warnings"] if row["limit"] == "text_only_documented_use"]
    assert bool(notes) is (not media)
    if notes:
        assert "outside the documented use of the Ref2VA checkpoint" in notes[0]["message"]
    assets = {}
    for item in media:
        path = tmp_path / item["asset"]
        _reference_media(path, item["modality"])
        assets[item["asset"]] = path
    seen = []
    original = generation.build_generation_workflow
    def capture(inputs):
        seen.append(inputs)
        return original(inputs)
    monkeypatch.setattr(generation, "build_generation_workflow", capture)
    compiled = _compile_admitted_request(request, assets, tmp_path / "out")
    assert seen[0].canvas == {"width": 1024, "height": 576, "frames": 158, "fps": 24, "sample_rate": 48000}
    assert seen[0].placed == ()
    assert seen[0].grants[0]["stream"] == "av"
    assert seen[0].grants[0]["interval"] == [0, 6]
    assert seen[0].model["base"] == request.value["settings"]["model"]
    assert seen[0].model["adapter"] is None
    assert seen[0].sampling["seed"] == request.value["settings"]["seed"]
    assert all(set(row) == {"occurrence", "modality", "trim", "input_binding", "tag"} for row in seen[0].conditioning)
    workflow = load_workflow_any(compiled["workflow"]["workflow.py"]["path"])
    api = workflow.compile("api", run_inputs=compiled["workflow_inputs"])
    target = next(node for node in api.values() if node["class_type"] == "MiniMaxH3ReferenceToVideo")
    assert not any(key.startswith("ref_images.") for key in target["inputs"])
    assert ("ref_videos.ref_video_0" in target["inputs"]) == any(item["modality"] == "video" for item in media)
    assert ("ref_audios.ref_audio_0" in target["inputs"]) == any(item["modality"] == "audio" for item in media)


def test_text_only_request_runs_public_hook_without_fabricated_assets(tmp_path):
    import importlib.util
    from astrid.core.generation.engine_facts import comfyui_facts

    path = Path(__file__).parents[3] / "astrid/packs/h3_av/extensions/vibecomfy.workflows/hooks.py"
    spec = importlib.util.spec_from_file_location("h3_text_only_test_hooks", path)
    hooks = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(hooks)
    request_file = tmp_path / "request.json"
    request_file.write_text(json.dumps({"version": 2, "prompt": "A scene", "duration": 6, "media": []}))
    results = []
    for name in ("one", "two"):
        out = tmp_path / name
        result = hooks.build({"request": str(request_file)}, {}, out, engine=comfyui_facts())
        preparation = json.loads((out / "h3/preparation.json").read_text())
        compilation = json.loads((out / "h3/plan/compile/compilation.json").read_text())
        assert result["assets"] == {}
        assert "managed_assets" not in compilation
        assert not (out / "h3/plan/compile/managed-assets.zip").exists()
        assert any(row["limit"] == "text_only_documented_use" and "outside the documented use" in row["message"] for row in preparation["warnings"])
        results.append((compilation["request_digest"], compilation["compilation_digest"]))
    assert results[0] == results[1]


def test_same_mixed_occurrences_bind_identically_on_source_free_and_masked_routes(tmp_path):
    from vibecomfy.cli_loader import load_workflow_any
    from astrid.packs.h3_av.shared.request_v2 import normalize_v2

    references = [
        {"id": "voice", "asset": "voice", "role": "reference", "modality": "audio"},
        {"id": "performance", "asset": "performance", "role": "reference", "modality": "video", "range": [1, 3], "audio": True},
        {"id": "picture", "asset": "picture", "role": "reference", "modality": "image"},
    ]
    image = tmp_path / "image.png"
    Image.new("RGB", (32, 32)).save(image)
    assets = {"picture": image}
    for name in ("voice", "performance", "source"):
        assets[name] = tmp_path / name
        _reference_media(assets[name], "audio" if name == "voice" else "video", timeline=name == "source")
    timeline = {"id": "source", "asset": "source", "role": "timeline", "modality": "video", "at": {"frame": 0}, "range": [0, 6],
                "edit": [{"stream": "video", "during": [0, 6], "mask": {"full_frame": True}}]}
    prompt = "<Picture 1> <Video 1> <Audio 1> <Audio 2>"
    outputs = []
    for name, media in (("free", references), ("masked", [*references, timeline])):
        request = normalize_v2({"version": 2, "prompt": prompt, "duration": 6, "media": media})
        compilation = _compile_admitted_request(request, assets, tmp_path / name)
        rows = compilation["capabilities"]["conditioning"]
        workflow = load_workflow_any(compilation["workflow"]["workflow.py"]["path"])
        api = workflow.compile("api", run_inputs=compilation["workflow_inputs"])
        target = next(node for node in api.values() if node["class_type"] == "MiniMaxH3ReferenceToVideo")
        assert target["inputs"]["prompt"] == prompt
        for row in rows:
            assert row["input_binding"]["port"] in target["inputs"]
            if "soundtrack" in row["input_binding"]:
                assert row["input_binding"]["soundtrack"]["port"] in target["inputs"]
        outputs.append(rows)
    assert outputs[0] == outputs[1]


def test_sealed_reference_view_uses_compiled_rows_and_labels_video_counts_as_estimates(tmp_path):
    from astrid.packs.h3_av.shared.request_v2 import normalize_v2
    from astrid.packs.h3_av.shared.stages import _sealed_plan

    media = [
        {"asset": "voice", "role": "reference", "modality": "audio"},
        {"asset": "performance", "role": "reference", "modality": "video", "range": [1, 3], "audio": True},
        {"asset": "picture", "role": "reference", "modality": "image"},
    ]
    image = tmp_path / "picture.png"
    Image.new("RGB", (32, 32)).save(image)
    assets = {"picture": image}
    for name in ("voice", "performance"):
        assets[name] = tmp_path / name
        _reference_media(assets[name], "audio" if name == "voice" else "video")
    request = normalize_v2({"version": 2, "prompt": "<Picture 1> <Video 1> <Audio 1> <Audio 2>", "duration": 6, "media": media})
    compilation = _compile_admitted_request(request, assets, tmp_path / "out")
    rows = compilation["capabilities"]["conditioning"]
    preparation = {"conditioning_measurements": [{
        "occurrence": "occurrence-2", "retained_picture_frames_estimate": {
            "value": 47, "kind": "metadata_upper_bound", "observed": False,
        }, "effective_size": {"width": 1024, "height": 576}, "bound_file": "/scratch/video.mp4",
    }]}
    view = _sealed_plan(compilation, preparation=preparation)["reference_view"]

    assert [{key: row[key] for key in ("occurrence", "modality", "trim", "input_binding", "tag")} for row in view["references"]] == rows
    video = next(row for row in view["references"] if row["modality"] == "video")
    assert video["retained_picture_frames_estimate"] == {
        "value": 47, "kind": "metadata_upper_bound", "observed": False,
    }
    assert video["effective_size"] == {"width": 1024, "height": 576}
    assert "/scratch" not in str(view)
    assert "retained_picture_frames" not in video

    # Character Swap's compiler places timing at compilation top level.
    character_swap = dict(compilation)
    character_swap["generation_timing"] = {"raw_frames": 3592}
    character_swap["capabilities"] = dict(compilation["capabilities"])
    character_swap["capabilities"].pop("generation_timing", None)
    assert _sealed_plan(character_swap, preparation=preparation)["reference_view"]["target_frame_cap"] == 3592


def test_sealed_view_preserves_sr5_audio_grants_mask_and_span_kinds():
    from astrid.packs.h3_av.shared.stages import _sealed_plan

    grants = [{"samples": [0, 48000], "strength": 0.8, "use": "generated", "occurrences": []}]
    mask = {"resampled_40hz": [0.0, 1.0], "decoded_frame_values": [0.0, 1.0], "precision": "1/65535"}
    expected = [{"samples": [0, 48000], "source": "generated"}]
    compilation = {"compilation_digest": "a" * 64, "workflow": {}, "workflow_inputs": {},
        "capabilities": {"output_contract": "muxed_av_full_timeline",
            "public_generation": {"modality": "video", "selectors": [{"selector": "main-0",
                "ordinal": 0, "variant_key": "original", "required": True}]},
            "conditioning": [{"occurrence": "performance", "modality": "video",
                "input_binding": {"binding": "video-1", "port": "ref_videos.ref_video_0"}}],
            "requested_audio_grants": grants, "audio_time_mask": mask,
            "expected_delivered_audio_spans": expected}}

    view = _sealed_plan(compilation)["reference_view"]
    assert view["audio"]["requested_grants"] == grants
    assert view["audio"]["effective_40hz_mask"] == {
        "values": [0.0, 1.0], "basis": "compiler resampling of the decoded per-frame mask",
        "precision": "1/65535"}
    assert view["audio"]["decoded_frame_mask"] == [0.0, 1.0]
    assert view["audio"]["expected_delivered_sample_spans"] == expected

    from astrid.packs.h3_av.shared.stages import _settled_reference_view
    from tempfile import TemporaryDirectory
    with TemporaryDirectory() as tmp:
        settled = _settled_reference_view(view, reference_assets={}, workdir=Path(tmp),
        composition={"exact_audio": {"delivered_spans": expected}})
        assert settled["audio"]["actual_delivered_sample_spans"] == expected


def test_resolved_job_view_separates_requested_latent_and_delivered_occurrences(monkeypatch):
    from types import SimpleNamespace
    from astrid.packs.h3_av.shared import contributions
    from astrid.packs.h3_av.shared.stages import _resolved_job_view

    snapshot = SimpleNamespace(as_dict=lambda: {"node_requirements": [], "model_requirements": []})
    monkeypatch.setattr(contributions, "snapshot_from_job", lambda job: snapshot)
    monkeypatch.setattr(contributions, "selected_provider_metadata", lambda snapshot: [
        {"id": "h3_av.reference", "api_version": "1", "pinned_identity": "sha256:" + "a" * 64}])
    job = {"canvas": {"width": 512, "height": 288, "frames": 10},
           "grants": [{"id": "source.edit[0]", "occurrence": "source", "stream": "video",
                       "interval": [3, 6], "action": "generate", "strength": 1}],
           "placed": [], "conditioning": [], "prompt": "<Picture 1> exact prompt",
           "contribution_snapshot": {"digest": "b" * 64}}
    preparation = {"job": job, "job_digest": "c" * 64, "intent_digest": "d" * 64,
                   "resource_estimate": {"estimated_frames": 10, "estimated_bytes": 1024},
                   "mask_schedule": {"video": {"protected_intervals": [[0, 3 / 24], [6 / 24, 10 / 24]],
                                                   "generated_intervals": [[3 / 24, 6 / 24]]},
                                     "audio": {"protected_intervals": [[0, 100 / 48000]],
                                                "generated_intervals": [[100 / 48000, 200 / 48000]]}}}
    compilation = {"compilation_digest": "e" * 64, "generation_timing": {
        "requested_frames": 10, "raw_frames": 35}, "workflow_inputs": {"prompt": "<Picture 1> exact prompt"},
        "capabilities": {"conditioning": [{"occurrence": "picture", "tag": "<Picture 1>",
                                              "modality": "image", "purpose": "reference",
                                              "mechanism": "reference_slot"}]}}
    view = _resolved_job_view(preparation, compilation)
    assert view["requested_grants"][0]["interval"] == [3, 6]
    assert view["requested_grants"][0]["interval_units"] == "frames"
    assert view["requested_grants"][0]["interval_semantics"] == "half_open"
    assert view["effective_video_latent_spans"] == [{"grant": "source.edit[0]", "requested_frames": [3, 6],
                                                       "effective_latent_spans": [[1, 5], [5, 9]]}]
    assert view["delivered_ownership"]["video_frames"] == {
        "protected": [[0, 3], [6, 10]], "generated": [[3, 6]]}
    assert view["delivered_ownership"]["audio_samples"] == {
        "protected": [[0, 100]], "generated": [[100, 200]]}
    assert view["canvas"] == {"width": 512, "height": 288}
    assert (view["raw_sampled_frame_count"], view["delivered_frame_count"]) == (35, 10)
    assert view["references"][0]["tag"] == "<Picture 1>"
    assert view["references"][0]["purpose"] == "conditioning"
    assert view["references"][0]["mechanism"] == "reference_slot"
    assert view["prompt"] == "<Picture 1> exact prompt"
    assert view["resource_estimate"] == preparation["resource_estimate"]



def test_resolved_job_view_reports_continuation_timing_on_output_frame_clock(monkeypatch):
    from fractions import Fraction
    from types import SimpleNamespace
    from astrid.packs.h3_av.shared import contributions
    from astrid.packs.h3_av.shared.stages import _resolved_job_view
    from astrid.packs.h3_av.shared.timing import plan_continuation

    snapshot = SimpleNamespace(as_dict=lambda: {"node_requirements": [], "model_requirements": []})
    monkeypatch.setattr(contributions, "snapshot_from_job", lambda job: snapshot)
    monkeypatch.setattr(contributions, "selected_provider_metadata", lambda snapshot: [])
    timing = plan_continuation(source_end=Fraction(57, 24), output_duration=4).to_dict()
    job = {
        "canvas": {"width": 1024, "height": 576, "frames": 96},
        "placed": [], "conditioning": [], "prompt": "continue",
        "contribution_snapshot": {"digest": "a" * 64},
        # Projection-only witness, not a claim that continuation edits are admitted.
        "grants": [{"id": "edit", "stream": "video", "interval": [58, 62],
                    "action": "generate"}],
    }
    preparation = {"job": job, "job_digest": "b" * 64, "intent_digest": "c" * 64,
                   "mask_schedule": {}}
    compilation = {"compilation_digest": "d" * 64, "continuation_timing": timing,
                   "workflow_inputs": {"prompt": "continue"}, "capabilities": {}}
    view = _resolved_job_view(preparation, compilation)
    assert timing["context_frames"] == 39
    assert timing["source_frames"] == 57
    assert view["raw_sampled_frame_count"] == 90
    assert view["delivered_frame_count"] == 96
    # Raw chunk boundaries 39, 43, 47 map to output 57, 61, 65.
    assert view["effective_video_latent_spans"] == [{
        "grant": "edit", "requested_frames": [58, 62],
        "effective_latent_spans": [[57, 61], [61, 65]],
    }]
    assert view["requested_grants"][0]["interval"] == [58, 62]


def test_character_swap_sealed_view_uses_compilation_level_timing(tmp_path, monkeypatch):
    import subprocess
    from astrid.packs.h3_av.shared import generation
    from astrid.packs.h3_av.shared.compile import compile_preparation
    from astrid.packs.h3_av.shared.prepare import PreparationError, prepare_request
    from astrid.packs.h3_av.shared.request import normalize_request
    from astrid.packs.h3_av.shared.stages import _sealed_plan

    monkeypatch.setattr(generation, "character_swap_asset_sha256", lambda: "a1" * 32)
    video, image = tmp_path / "performance.mp4", tmp_path / "replacement.png"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=c=green:s=64x64:r=24:d=4",
                    "-an", "-c:v", "mpeg4", "-y", str(video)], check=True, capture_output=True)
    Image.new("RGB", (32, 32), color="red").save(image)
    request = normalize_request({"version": 2, "duration": 1,
        "prompt": "Replace the person in <Video 1> with <Picture 1>.",
        "media": [{"id": "performance", "asset": "performance", "role": "reference",
                   "modality": "video", "range": [1, 3], "audio": False},
                  {"id": "replacement", "asset": "replacement", "role": "reference", "modality": "image"}],
        "settings": {"adapter": {"id": "character_swap_v1"}}})
    preparation = prepare_request(request, asset_map={"performance": str(video), "replacement": str(image)})
    compilation = compile_preparation(preparation, out_dir=tmp_path / "character-swap")
    assert "generation_timing" not in compilation["capabilities"]
    assert _sealed_plan(compilation, preparation=preparation)["reference_view"]["target_frame_cap"] == \
        compilation["generation_timing"]["raw_frames"]



def test_settled_reference_count_redecodes_pinned_vhs_path_and_keeps_failures_unqualified(tmp_path):
    import hashlib
    import shutil
    import subprocess
    from astrid.packs.h3_av.shared.stages import _settled_reference_view

    ffmpeg = shutil.which("ffmpeg")
    assert ffmpeg
    video = tmp_path / "managed/assets/clip.mp4"
    video.parent.mkdir(parents=True)
    subprocess.run([ffmpeg, "-v", "error", "-f", "lavfi", "-i",
                    "testsrc=size=64x48:rate=12:duration=6", "-t", "6", "-an",
                    "-c:v", "mpeg4", "-y", str(video)], check=True, capture_output=True)
    digest = hashlib.sha256(video.read_bytes()).hexdigest()
    view = {"target_frame_cap": 120, "references": [{
        "occurrence": "performance", "modality": "video", "tag": "<Video 1>",
        "input_binding": {"binding": "video_reference_0", "start_time": 1.0, "frame_load_cap": 65},
        "retained_picture_frames_estimate": {"value": 56, "kind": "metadata_upper_bound", "observed": False},
    }]}
    assets = {"video_reference_0": {"member": "assets/clip.mp4", "sha256": digest}}

    settled = _settled_reference_view(view, reference_assets=assets, workdir=tmp_path)
    derived = settled["references"][0]["retained_picture_frames_derived"]
    assert derived["input_frame_count"] == 65
    assert derived["value"] == 56  # min(65, 120), then the greatest 5+17k value
    assert derived["kind"] == "derived_pinned_node_rule"
    assert derived["conformance"] == "not_conformed"
    assert derived["input_sha256"] == digest
    assert "/managed/" not in str(settled)
    assert settled["references"][0]["retained_picture_frames_estimate"] == view["references"][0]["retained_picture_frames_estimate"]

    mutated = _settled_reference_view(view, reference_assets={
        "video_reference_0": {"member": "assets/clip.mp4", "sha256": "0" * 64},
    }, workdir=tmp_path)
    assert mutated["references"][0]["retained_picture_frames_derived"]["status"] == "unqualified"
    assert mutated["references"][0]["retained_picture_frames_derived"]["reason"] == "bound_reference_redecode_unavailable"
    assert "/managed/" not in str(mutated)

    unavailable = _settled_reference_view(view, reference_assets=assets, workdir=tmp_path,
                                          ffmpeg="/missing/ffmpeg")
    assert unavailable["references"][0]["retained_picture_frames_derived"]["status"] == "unqualified"
    assert "ffmpeg" in unavailable["references"][0]["retained_picture_frames_derived"]["reason"]

    missing = _settled_reference_view(view, reference_assets={
        "video_reference_0": {"member": "assets/missing.mp4", "sha256": digest},
    }, workdir=tmp_path)
    assert missing["references"][0]["retained_picture_frames_derived"]["reason"] == "managed_reference_asset_missing"

    no_vhs_bindings = {**view, "references": [{**view["references"][0], "input_binding": {"binding": "video_reference_0"}}]}
    unbound = _settled_reference_view(no_vhs_bindings, reference_assets=assets, workdir=tmp_path)
    assert unbound["references"][0]["retained_picture_frames_derived"]["reason"] == "vhs_binding_parameters_unavailable"

    outside = tmp_path.parent / (tmp_path.name + "-managed")
    outside.mkdir()
    (tmp_path / "managed").rename(tmp_path / "managed-original")
    (tmp_path / "managed").symlink_to(outside, target_is_directory=True)
    escaped = _settled_reference_view(view, reference_assets=assets, workdir=tmp_path)
    assert escaped["references"][0]["retained_picture_frames_derived"]["reason"] == "managed_reference_asset_root_symlink"


def test_pinned_vhs_vp9_decoder_override_is_used_for_probe_and_redecode(monkeypatch, tmp_path):
    import subprocess
    from types import SimpleNamespace
    from astrid.packs.h3_av.shared import stages

    calls = []
    def fake_run(command, **kwargs):
        calls.append(command)
        if "null" in command:
            return SimpleNamespace(stderr=b"Stream #0:0: Video: vp9 , 64x48")
        return SimpleNamespace(stdout="# framehash\n0, 0, 1, 1, 0, 0, 0, 0, 0, 0, 0\n", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    assert stages._vhs_frame_count(tmp_path / "bound.webm", start_time=0, frame_load_cap=0,
                                   ffmpeg="/bin/ffmpeg") == 1
    assert len(calls) == 3
    assert all(any(command[index:index + 2] == ["-c:v", "libvpx-vp9"]
                   for index in range(len(command) - 1)) for command in calls[1:])


def test_settled_reference_count_is_unqualified_for_multiple_video_streams(monkeypatch, tmp_path):
    import hashlib
    from types import SimpleNamespace
    from astrid.packs.h3_av.shared import stages

    video = tmp_path / "managed/assets/multi.mkv"
    video.parent.mkdir(parents=True)
    video.write_bytes(b"multi-stream bytes")
    digest = hashlib.sha256(video.read_bytes()).hexdigest()
    view = {"target_frame_cap": 120, "references": [{
        "occurrence": "performance", "modality": "video",
        "input_binding": {"binding": "video_reference_0", "start_time": 0, "frame_load_cap": 0},
    }]}
    monkeypatch.setattr(stages.subprocess, "run", lambda *a, **k: SimpleNamespace(stderr=(
        b"Stream #0:0: Video: h264, 64x48\nStream #0:1: Video: h264, 128x72\n")))
    settled = stages._settled_reference_view(
        view, reference_assets={"video_reference_0": {"member": "assets/multi.mkv", "sha256": digest}},
        workdir=tmp_path, ffmpeg="/fake/ffmpeg",
    )
    derived = settled["references"][0]["retained_picture_frames_derived"]
    assert derived["status"] == "unqualified"
    assert derived["reason"] == "multiple_video_streams_unqualified"


def test_fractional_reference_trim_survives_compilation_manifest(tmp_path):
    from astrid.packs.h3_av.shared.request_v2 import normalize_v2

    video = tmp_path / "video.mp4"
    _reference_media(video, "video")
    request = normalize_v2({"version": 2, "prompt": "<Video 1>", "duration": 6, "media": [
        {"asset": "video", "role": "reference", "modality": "video", "range": ["1/24", "49/24"], "audio": False},
    ]})
    compilation = _compile_admitted_request(request, {"video": video}, tmp_path / "out")
    manifest = json.loads(Path(compilation["manifest_path"]).read_text())
    assert manifest["capabilities"]["conditioning"][0]["trim"] == ["1/24", "49/24"]


@pytest.mark.parametrize("with_typed", [False, True])
def test_public_hook_refuses_untyped_image_occurrence_before_claim(tmp_path, with_typed):
    import importlib.util
    from astrid.core.generation.engine_facts import comfyui_facts

    hook_path = Path(__file__).parents[3] / "astrid/packs/h3_av/extensions/vibecomfy.workflows/hooks.py"
    spec = importlib.util.spec_from_file_location("h3_untyped_test_hooks", hook_path)
    hooks = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(hooks)
    image = tmp_path / "image.png"
    Image.new("RGB", (32, 32)).save(image)
    media = [{"asset": "untyped", "role": "reference"}]
    asset_map = {"untyped": str(image)}
    if with_typed:
        media.append({"asset": "typed", "role": "reference", "modality": "image"})
        asset_map["typed"] = str(image)
    request_file = tmp_path / "request.json"
    request_file.write_text(json.dumps({"version": 2, "prompt": "A scene", "duration": 6, "media": media}))
    with pytest.raises(ValueError, match=r"occurrence-1.*unresolved modality.*declare image, video, or audio"):
        hooks.build({"request": str(request_file), "asset_map": asset_map}, {}, tmp_path / "out", engine=comfyui_facts())
    assert not (tmp_path / "out/h3/plan/compile/compilation.json").exists()


def test_sealed_plan_exposes_preparation_diagnostics_and_occurrence_resources(tmp_path):
    from astrid.packs.h3_av.shared.stages import _sealed_plan
    from astrid.packs.h3_av.shared.request_v2 import normalize_v2

    request = normalize_v2({"version": 2, "prompt": "A scene", "duration": 16, "media": []})
    preparation = prepare_request(request)
    compilation = _compile_admitted_request(request, {}, tmp_path / "compiled")
    view = _sealed_plan(compilation, preparation=preparation)
    assert {row["limit"] for row in view["warnings"]} >= {"job_duration_seconds", "text_only_documented_use"}
    assert view["resource_estimate"] == preparation["resource_estimate"]

    request = normalize_v2({"version": 2, "prompt": "<Video 1> <Audio 1> <Audio 2>", "duration": 6,
        "media": [{"asset": "v", "role": "reference", "modality": "video", "audio": True},
                  {"asset": "a", "role": "reference", "modality": "audio"}]})
    assets = {name: tmp_path / name for name in ("v", "a")}
    for path in assets.values():
        _reference_media(path, "video" if path.name == "v" else "audio")
    compilation = _compile_admitted_request(request, assets, tmp_path / "refs")
    rows = compilation["capabilities"]["conditioning"]
    measurements = [{"occurrence": row["occurrence"], "audio_duration_seconds": 2.0,
                     "resource_estimate": {"raw_bytes": 123}, "bound_file": "/scratch/secret"} for row in rows]
    view = _sealed_plan(compilation, preparation={"conditioning_measurements": measurements,
                        "warnings": [{"limit": "clip_seconds", "message": "near limit"}]})
    assert view["warnings"][0]["limit"] == "clip_seconds"
    assert all(row["audio_duration_seconds"] == 2.0 and row["resource_estimate"] == {"raw_bytes": 123}
               for row in view["reference_view"]["references"])
    assert "/scratch" not in str(view)


def test_text_only_warnings_reach_public_plan_and_build(tmp_path, capsys):
    import importlib.util
    from astrid.core.generation.engine_facts import comfyui_facts
    from astrid.packs.h3_av import cli

    request = tmp_path / "text.json"
    request.write_text(json.dumps({"version": 2, "prompt": "A scene", "duration": 16, "media": []}))
    assert cli.main(["plan", "--spec", str(request), "--out", str(tmp_path / "plan")]) == 0
    public_plan = json.loads(capsys.readouterr().out)
    path = Path(__file__).parents[3] / "astrid/packs/h3_av/extensions/vibecomfy.workflows/hooks.py"
    spec = importlib.util.spec_from_file_location("h3_warning_test_hooks", path)
    hooks = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(hooks)
    built = hooks.build({"request": str(request)}, {}, tmp_path / "build", engine=comfyui_facts())
    for plan in (public_plan, built["plan"]):
        assert {row.get("limit") for row in plan["warnings"]} >= {"job_duration_seconds", "text_only_documented_use"}
    assert built["assets"] == {}
@pytest.mark.parametrize("size", [(1024, 576), (512, 288), (768, 448)])
def test_source_free_canvas_is_emitted(tmp_path, size):
    from vibecomfy.cli_loader import load_workflow_any
    image = tmp_path / "image.png"
    Image.new("RGB", (32, 32)).save(image)
    request = normalize_request({"version": 2, "prompt": "A scene", "duration": 1,
        "output": {"size": list(size)}, "media": [{"asset": "image", "role": "reference", "modality": "image"}]})
    compiled = compile_preparation(prepare_request(request, asset_map={"image": str(image)}), out_dir=tmp_path / "out")
    api = load_workflow_any(compiled["workflow"]["workflow.py"]["path"]).compile("api", run_inputs=compiled["workflow_inputs"])
    sized = [(row["class_type"], key, value) for row in api.values() for key, value in row["inputs"].items() if key in ("width", "height")]
    assert sorted(sized) == sorted([("MiniMaxH3ReferenceToVideo", "width", size[0]), ("MiniMaxH3ReferenceToVideo", "height", size[1])])
    assert compiled["size"] == {"width": size[0], "height": size[1]}

@pytest.mark.parametrize("size", [(1024, 576), (512, 288), (768, 448)])
def test_video_mask_tail_canvas_is_emitted(tmp_path, size):
    from vibecomfy.workflow_bundle import emit_bundle
    from vibecomfy.cli_loader import load_workflow_any
    from astrid.packs.h3_av.shared.generation import build_generation_workflow
    from vibecomfy.security.provenance import Provenance
    inputs = generation_inputs_from_bindings(references=[], prompt="A scene", frames=25,
        model="minimax_h3_ref2va_pruned_int8_convrot.safetensors", steps=8, seed=1, canvas_size=size,
        masked_edit={"source_binding": "source", "mask_binding": "mask", "mask_channel": "red",
                     "mask_kind": "video", "frame_load_cap": 24, "start_time": 0, "strength": 1})
    path = tmp_path / "workflow.py"
    emit_bundle(build_generation_workflow(inputs), path, provenance=Provenance.AGENT_AUTHORED)
    api = load_workflow_any(path).compile("api", run_inputs={"source": "source.mp4", "mask": "mask.mp4"})
    sized = [(row["class_type"], key, value) for row in api.values() for key, value in row["inputs"].items() if key in ("width", "height")]
    assert sorted(sized) == sorted([(kind, key, value) for kind in ("MiniMaxH3ReferenceToVideo", "EmptyImage") for key, value in (("width", size[0]), ("height", size[1]))])


def test_large_canvas_resource_estimate_does_not_claim_target_qualification():
    request = normalize_request({"version": 2, "prompt": "A scene", "duration": 5,
                                 "output": {"size": [16384, 16384]}, "media": []})
    estimate = prepare_request(request)["resource_estimate"]
    assert estimate["schema_valid"] is True
    assert estimate["conditioning_qualified"] is True
    assert estimate["qualified"] is False
    assert estimate["target_qualified"] is None
    assert estimate["observed"] is False
    assert estimate["target_raw_rgb_bytes"] == estimate["target_rows"] * 16384 * 16384 * 3
    assert estimate["target_raw_float32_rgb_bytes"] == estimate["target_raw_rgb_bytes"] * 4
    assert estimate["unit"] == "bytes"


def test_canvas_is_visible_in_dry_run_and_retained_hook_plan(tmp_path):
    import importlib.util
    from astrid.core.generation.engine_facts import comfyui_facts
    from astrid.packs.h3_av.shared.planner import plan_request
    raw = {"version": 2, "prompt": "A scene", "duration": 6, "media": [], "output": {"size": [512, 288]}}
    expected = {"width": 512, "height": 288}
    plan = plan_request(normalize_request(raw), out_dir=tmp_path / "dry")
    assert plan["compilation"]["size"] == expected
    path = Path(__file__).parents[3] / "astrid/packs/h3_av/extensions/vibecomfy.workflows/hooks.py"
    spec = importlib.util.spec_from_file_location("h3_canvas_test_hooks", path)
    hooks = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(hooks)
    request_file = tmp_path / "request.json"
    request_file.write_text(json.dumps(raw))
    result = hooks.build({"request": str(request_file)}, {}, tmp_path / "work", engine=comfyui_facts())
    assert result["plan"]["size"] == expected
    state = tmp_path / "work/h3/build-state.json"
    retained = tmp_path / "retained.json"
    shutil.copyfile(state, retained)
    shutil.rmtree(tmp_path / "work")
    assert json.loads(retained.read_text())["plan"]["size"] == expected


def test_first_frame_branch_compiles_native_inputs_and_preserves_omni():
    from astrid.packs.h3_av.shared.generation import build_generation_workflow

    inputs = generation_inputs_from_bindings(
        references=["portrait.png"], prompt="A scene.", frames=24,
        model="minimax_h3_ref2va_pruned_int8_convrot.safetensors", steps=8, seed=1,
    )
    legacy = build_generation_workflow(inputs).compile("api", run_inputs={"reference_0": "portrait.png"})
    omni = build_generation_workflow(replace(inputs, branches=({"id": "omni", "encoder": "Omni"},))).compile(
        "api", run_inputs={"reference_0": "portrait.png"})
    assert json.dumps(legacy, separators=(",", ":")) == json.dumps(omni, separators=(",", ":"))

    graph = build_generation_workflow(replace(inputs, branches=({"id": "first", "encoder": "FirstFrame"},)))
    api = graph.compile("api", run_inputs={"reference_0": "portrait.png"})
    target = next(row for row in api.values() if row["class_type"] == "MiniMaxH3ImageToVideo")
    values = target["inputs"]
    assert {key: values[key] for key in ("prompt", "width", "height", "length")} == {
        "prompt": "A scene.", "width": 1024, "height": 576, "length": 24,
    }
    assert api[values["first_frame"][0]]["class_type"] == "LoadImage"
    assert api[values["clip"][0]]["class_type"] == "CLIPLoader"
    assert api[values["vae"][0]]["class_type"] == "VAELoader"
    assert "last_frame" not in values


def test_first_frame_branch_rejects_incompatible_references():
    from astrid.packs.h3_av.shared.generation import build_generation_workflow

    inputs = generation_inputs_from_bindings(
        references=[], prompt="A scene.", frames=24,
        model="minimax_h3_ref2va_pruned_int8_convrot.safetensors", steps=8, seed=1,
    )
    with pytest.raises(ValueError, match="exactly one image"):
        build_generation_workflow(replace(inputs, branches=({"encoder": "FirstFrame"},)))


def test_generation_refuses_phased_adapter_before_model_asset_selection(monkeypatch):
    from astrid.packs.h3_av.shared import generation

    inputs = generation_inputs_from_bindings(
        references=["reference.png"], prompt="A scene.", frames=24,
        model=generation.REF2VA_MODEL, steps=8, seed=1, adapter_strength=0.7,
    )
    adapter = {**inputs.model["adapter"], "phase": [0.6, 1]}
    phased = replace(inputs, model={**inputs.model, "adapter": adapter})
    row = generation.LIMITS["LoRA"]["shared_fields"]["phase"]
    reason = "The scheduled LoRA conditioning hook route is absent."
    monkeypatch.setitem(row, "status", "unavailable")
    monkeypatch.setitem(row, "reason", reason)
    monkeypatch.setitem(row, "fix", "Remove settings.adapter.phase. " + reason)
    monkeypatch.setattr(
        generation, "_h3_locked_urls",
        lambda: pytest.fail("unavailable adapter phase reached model asset selection"),
    )
    with pytest.raises(ValueError, match=r"settings\.adapter\.phase is unavailable") as exc:
        generation.build_generation_workflow(phased)
    assert row["reason"] in str(exc.value)
    assert row["fix"] in str(exc.value)


@pytest.mark.parametrize("route", ["conditioning", "clip"])
def test_h3_scheduled_adapter_cpu_graph_probe(route, monkeypatch):
    """Diagnostic only: replace static adapter lowering inside the real H3 builder.

    No native execution, model loading, public phase admission or live scheduling
    is claimed. Use the actual pinned node wrappers and compiler, not fake ports.
    """
    import vibecomfy
    from types import SimpleNamespace
    from vibecomfy.nodes import core
    from astrid.packs.h3_av.shared import generation
    from astrid.packs.h3_av.shared.engine_facts import facts

    cache = Path(vibecomfy.__file__).parent / "porting/cache/object_info/comfy_core@cpu-runtime.json"
    classes = json.loads(cache.read_text())
    kinds = ("CreateHookLoraModelOnly", "CreateHookKeyframe", "SetHookKeyframes",
             "ConditioningSetProperties", "SetClipHooks", "BasicGuider",
             "MiniMaxH3ReferenceToVideo", "MiniMaxH3SigmaShift")
    assert all(classes[kind]["git_commit"] == facts().comfy_commit() for kind in kinds)
    assert classes["CreateHookLoraModelOnly"]["outputs"][0]["type"] == "HOOKS"
    assert classes["CreateHookKeyframe"]["outputs"][0]["type"] == "HOOK_KEYFRAMES"
    assert classes["SetHookKeyframes"]["outputs"][0]["type"] == "HOOKS"
    assert classes["ConditioningSetProperties"]["inputs"]["optional"]["hooks"][0] == "HOOKS"
    assert classes["SetClipHooks"]["inputs"]["optional"]["hooks"][0] == "HOOKS"

    original_lora = core.LoraLoaderModelOnly
    original_clip = core.CLIPLoader
    original_guider = core.BasicGuider
    static_calls = []

    def schedule():
        hook = core.CreateHookLoraModelOnly(
            lora_name=generation.CHARACTER_SWAP_FILENAME, strength_model=0.7,
            _id="probe_hook",
        )
        off = core.CreateHookKeyframe(start_percent=0.0, strength_mult=0.0, _id="probe_off")
        on = core.CreateHookKeyframe(start_percent=0.6, strength_mult=1.0,
                                    prev_hook_kf=off.out("HOOK_KF"), _id="probe_on")
        return core.SetHookKeyframes(hooks=hook.out("HOOKS"),
                                     hook_kf=on.out("HOOK_KF"), _id="probe_schedule")

    def skip_static_adapter(*args, **kwargs):
        if kwargs.get("_id") != "character_swap":
            return original_lora(*args, **kwargs)
        assert kwargs["lora_name"] == generation.CHARACTER_SWAP_FILENAME
        assert kwargs["strength_model"] == 0.7
        static_calls.append(kwargs["lora_name"])
        # Test-only identity substitution removes the static patch, retaining the
        # actual pinned adapter asset selection and the upstream MODEL handle.
        return SimpleNamespace(out=lambda name: kwargs["model"])

    def hook_clip(*args, **kwargs):
        clip = original_clip(*args, **kwargs)
        return core.SetClipHooks(clip=clip.out("CLIP"), hooks=schedule().out("HOOKS"),
                                 apply_to_conds=True, schedule_clip=False, _id="probe_attach")

    def hook_conditioning(*args, **kwargs):
        conditioned = core.ConditioningSetProperties(
            cond_NEW=kwargs["conditioning"], hooks=schedule().out("HOOKS"),
            strength=1.0, set_cond_area="default", _id="probe_attach",
        )
        return original_guider(*args, **{**kwargs, "conditioning": conditioned.out("CONDITIONING")})

    monkeypatch.setattr(core, "LoraLoaderModelOnly", skip_static_adapter)
    if route == "clip":
        monkeypatch.setattr(core, "CLIPLoader", hook_clip)
    else:
        monkeypatch.setattr(core, "BasicGuider", hook_conditioning)

    inputs = generation_inputs_from_bindings(
        references=["portrait.png"], prompt="A scene.", frames=24,
        model=generation.REF2VA_MODEL, steps=8, seed=1, adapter_strength=0.7,
    )
    graph = generation.build_generation_workflow(inputs)
    api = graph.compile("api", run_inputs={"reference_0": "portrait.png"})
    assert static_calls == [generation.CHARACTER_SWAP_FILENAME]
    assert any(asset["name"] == generation.CHARACTER_SWAP_FILENAME
               for asset in graph.metadata["model_assets"])

    def one(kind):
        matches = [(ident, row) for ident, row in api.items() if row["class_type"] == kind]
        assert len(matches) == 1, (kind, matches)
        return matches[0]

    hook_id, hook = one("CreateHookLoraModelOnly")
    assert hook["inputs"]["lora_name"] == generation.CHARACTER_SWAP_FILENAME
    assert hook["inputs"]["strength_model"] == 0.7
    schedule_id, scheduled = one("SetHookKeyframes")
    assert scheduled["inputs"]["hooks"] == [hook_id, 0]
    on_id, on = scheduled["inputs"]["hook_kf"]
    assert on == 0
    assert api[on_id]["class_type"] == "CreateHookKeyframe"
    on_inputs = api[on_id]["inputs"]
    assert on_inputs["start_percent"] == 0.6 and on_inputs["strength_mult"] == 1.0
    off_id, off = on_inputs["prev_hook_kf"]
    assert off == 0
    assert api[off_id]["class_type"] == "CreateHookKeyframe"
    assert api[off_id]["inputs"]["start_percent"] == 0.0
    assert api[off_id]["inputs"]["strength_mult"] == 0.0

    target_id, target = one("MiniMaxH3ReferenceToVideo")
    guider_id, guider = one("BasicGuider")
    _, sampler = one("SamplerCustomAdvanced")
    shifted_id, shifted = one("MiniMaxH3SigmaShift")
    assert guider["inputs"]["model"] == [shifted_id, 0]
    assert api[shifted["inputs"]["model"][0]]["class_type"] == "LoraLoaderModelOnly"
    assert sampler["inputs"]["guider"] == [guider_id, 0]
    assert sampler["inputs"]["latent_image"] == [target_id, 1]
    assert not any(row["class_type"] == "LoraLoaderModelOnly"
                   and row["inputs"]["lora_name"] == generation.CHARACTER_SWAP_FILENAME
                   for row in api.values())

    if route == "conditioning":
        attach_id, attach = one("ConditioningSetProperties")
        assert attach["inputs"]["cond_NEW"] == [target_id, 0]
        assert attach["inputs"]["hooks"] == [schedule_id, 0]
        assert attach["inputs"]["strength"] == 1.0
        assert attach["inputs"]["set_cond_area"] == "default"
        assert guider["inputs"]["conditioning"] == [attach_id, 0]
    else:
        attach_id, attach = one("SetClipHooks")
        assert api[attach["inputs"]["clip"][0]]["class_type"] == "CLIPLoader"
        assert attach["inputs"]["hooks"] == [schedule_id, 0]
        assert attach["inputs"]["apply_to_conds"] is True
        assert attach["inputs"]["schedule_clip"] is False
        assert target["inputs"]["clip"] == [attach_id, 0]
        assert guider["inputs"]["conditioning"] == [target_id, 0]


def test_generation_refuses_missing_hook_route_before_model_asset_selection(monkeypatch):
    from vibecomfy.nodes import core
    from astrid.packs.h3_av.shared import generation

    inputs = generation_inputs_from_bindings(
        references=["reference.png"], prompt="A scene.", frames=24,
        model=generation.REF2VA_MODEL, steps=8, seed=1, adapter_strength=0.7,
    )
    adapter = {**inputs.model["adapter"], "phase": [0.6, 1]}
    phased = replace(inputs, model={**inputs.model, "adapter": adapter})
    monkeypatch.setattr(core, "CreateHookLoraModelOnly", None)
    monkeypatch.setattr(generation, "_h3_locked_urls",
                        lambda: pytest.fail("absent hook route reached model asset selection"))
    with pytest.raises(ValueError, match=r"settings\.adapter\.phase is unavailable; pinned hook route is absent"):
        generation.build_generation_workflow(phased)


@pytest.mark.parametrize("phase", [[0.6, 1], [0.2, 0.8], [0, 0.6], None],
                         ids=["late", "bounded", "from_zero", "static"])
def test_character_swap_adapter_phase_sealed_graph(tmp_path, phase):
    """Public v2 admission, sealed preparation and emitted CPU graph, not execution."""
    import subprocess
    from vibecomfy.cli_loader import load_workflow_any
    from vibecomfy.model_assets import resolve_referenced_assets
    from astrid.packs.h3_av.shared import generation

    video, image = tmp_path / "performance.mp4", tmp_path / "replacement.png"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=c=green:s=64x64:r=24:d=4",
                    "-an", "-c:v", "mpeg4", "-y", str(video)], check=True, capture_output=True)
    Image.new("RGB", (32, 32), color="red").save(image)
    adapter = {"id": generation.CHARACTER_SWAP_ID, "strength": 0.7}
    if phase is not None:
        adapter["phase"] = phase
    request = normalize_request({"version": 2, "duration": 1,
        "prompt": "Replace the person in <Video 1> with <Picture 1>.",
        "media": [{"id": "performance", "asset": "performance", "role": "reference",
                   "modality": "video", "range": [1, 3], "audio": False},
                  {"id": "replacement", "asset": "replacement", "role": "reference", "modality": "image"}],
        "settings": {"adapter": adapter}})
    assert request.value["settings"]["adapter"] == adapter
    preparation = prepare_request(request, asset_map={"performance": str(video), "replacement": str(image)})
    assert preparation["job"]["model"]["adapters"] == [adapter]
    compilation = compile_preparation(preparation, out_dir=tmp_path / "compiled")
    assert compilation["status"] == "compiled"
    workflow = load_workflow_any(compilation["workflow"]["workflow.py"]["path"])
    api = workflow.compile("api", run_inputs=compilation["workflow_inputs"])
    active, unresolved = resolve_referenced_assets(workflow)
    assert not unresolved
    asset_by_name = {row["name"]: row for row in active}
    expected = next(row["fields"]["models"] for row in
                    preparation["job"]["contribution_snapshot"]["document"]["providers"]
                    if row["id"] == "h3_av.settings")
    assert set(asset_by_name) == {row["name"] for row in expected} == {
        row["name"] for row in workflow.requirements.models
    } == {row["name"] for row in workflow.metadata["model_assets"]}
    connected = compilation["effective_configuration"]["connected_model_assets"]
    assert {row["name"]: row for row in connected} == asset_by_name
    identity_fields = ("name", "subdir", "url", "sha256", "size_bytes", "hf_revision")
    assert {tuple(row.get(key) for key in identity_fields) for row in active} == {
        tuple(row.get(key) for key in identity_fields) for row in expected
    }
    character = asset_by_name[generation.CHARACTER_SWAP_FILENAME]
    assert character["sha256"] == generation.CHARACTER_SWAP_SHA256
    assert character["size_bytes"] == generation.CHARACTER_SWAP_SIZE_BYTES
    assert character["hf_revision"] == generation.CHARACTER_SWAP_REVISION
    assert character["url"] == (
        f"https://huggingface.co/{generation.CHARACTER_SWAP_REPOSITORY}/resolve/"
        f"{generation.CHARACTER_SWAP_REVISION}/{generation.CHARACTER_SWAP_FILENAME}"
    )
    assert generation.PIKA_REF2VA_FILENAME in asset_by_name

    def one(kind):
        matches = [(ident, row) for ident, row in api.items() if row["class_type"] == kind]
        assert len(matches) == 1, (kind, matches)
        return matches[0]

    target_id, _ = one("MiniMaxH3ReferenceToVideo")
    guider_id, guider = one("BasicGuider")
    _, sampler = one("SamplerCustomAdvanced")
    shifted_id, shifted = one("MiniMaxH3SigmaShift")
    _, scheduler = one("BasicScheduler")
    assert guider["inputs"]["model"] == scheduler["inputs"]["model"] == [shifted_id, 0]
    assert sampler["inputs"]["guider"] == [guider_id, 0]
    assert sampler["inputs"]["latent_image"] == [target_id, 1]
    turbo = api[shifted["inputs"]["model"][0]]
    assert turbo["class_type"] == "LoraLoaderModelOnly"
    assert turbo["inputs"]["lora_name"] == generation.PIKA_REF2VA_FILENAME
    static = [row for row in api.values() if row["class_type"] == "LoraLoaderModelOnly"
              and row["inputs"]["lora_name"] == generation.CHARACTER_SWAP_FILENAME]
    hook_kinds = {"CreateHookLoraModelOnly", "CreateHookKeyframe", "SetHookKeyframes",
                  "ConditioningSetProperties", "SetClipHooks"}
    if phase is None:
        assert len(static) == 1
        assert static[0]["inputs"]["strength_model"] == 0.7
        assert api[turbo["inputs"]["model"][0]] == static[0]
        assert guider["inputs"]["conditioning"] == [target_id, 0]
        assert not any(row["class_type"] in hook_kinds for row in api.values())
        return

    assert not static
    assert api[turbo["inputs"]["model"][0]]["class_type"] == "ModelAttentionBackend"
    hook_id, hook = one("CreateHookLoraModelOnly")
    assert hook["inputs"]["lora_name"] == generation.CHARACTER_SWAP_FILENAME
    assert hook["inputs"]["strength_model"] == 0.7
    schedule_id, scheduled = one("SetHookKeyframes")
    assert scheduled["inputs"]["hooks"] == [hook_id, 0]
    key_id, port = scheduled["inputs"]["hook_kf"]
    keyframes = []
    while True:
        assert port == 0
        key = api[key_id]
        assert key["class_type"] == "CreateHookKeyframe"
        fields = key["inputs"]
        keyframes.append((fields["start_percent"], fields["strength_mult"]))
        if fields.get("prev_hook_kf") is None:
            break
        key_id, port = fields["prev_hook_kf"]
    start, end = phase
    assert list(reversed(keyframes)) == ([(0.0, 0.0)] if start > 0 else []) + [
        (start, 1.0), (end, 0.0),
    ]
    assert sum(row["class_type"] == "CreateHookKeyframe" for row in api.values()) == len(keyframes)
    attach_id, attach = one("ConditioningSetProperties")
    assert attach["inputs"]["cond_NEW"] == [target_id, 0]
    assert attach["inputs"]["hooks"] == [schedule_id, 0]
    assert attach["inputs"]["strength"] == 1.0
    assert attach["inputs"]["set_cond_area"] == "default"
    assert guider["inputs"]["conditioning"] == [attach_id, 0]
    assert not any(row["class_type"] == "SetClipHooks" for row in api.values())


@pytest.mark.parametrize("adapter_mode", ["none", "static", "scheduled"])
@pytest.mark.parametrize("turbo_enabled", [False, True])
def test_unavailable_control_adds_no_assets_or_nodes(adapter_mode, turbo_enabled):
    from astrid.packs.h3_av.shared import generation
    from vibecomfy.model_assets import resolve_referenced_assets

    inputs = generation_inputs_from_bindings(
        references=["portrait.png"], prompt="A scene.", frames=24,
        model=generation.REF2VA_MODEL, steps=8, seed=1,
        adapter_strength=0.7 if adapter_mode != "none" else None,
        turbo_enabled=turbo_enabled,
    )
    if adapter_mode == "scheduled":
        inputs = replace(inputs, model={**inputs.model,
            "adapter": {**inputs.model["adapter"], "phase": [0.6, 1]}})
    workflow = generation.build_generation_workflow(inputs)
    api = workflow.compile("api", run_inputs={"reference_0": "portrait.png"})
    expected = {
        "diffusion_models/minimax_h3_ref2va_pruned_int8_convrot.safetensors",
        "text_encoders/qwen3vl_32b_minimax_h3_int8_convrot.safetensors",
        "vae/minimax_h3_video_vae_int8_convrot.safetensors",
        "vae/minimax_h3_audio_vae_fp32.safetensors",
    }
    if turbo_enabled:
        expected.add("loras/" + generation.PIKA_REF2VA_FILENAME)
    if adapter_mode != "none":
        expected.add("loras/" + generation.CHARACTER_SWAP_FILENAME)
    assets = workflow.metadata["model_assets"]
    assert {f"{row['subdir']}/{row['name']}" for row in assets} == expected
    connected, unresolved = resolve_referenced_assets(workflow)
    assert not unresolved
    assert {row["name"] for row in assets} == {row["name"] for row in connected}
    assert not any(row["class_type"] in {"ModelPatchLoader", "MiniMaxH3FunControlNetApply"}
                   for row in api.values())
    assert not any(row["class_type"] == "MiniMaxH3SetAVNoiseMask" for row in api.values())


def test_timed_guide_crop_lattice_and_delivered_clock():
    from astrid.packs.h3_av.shared.generation import guide_crop

    for count, retained in ((1, 1), (4, 1), (5, 5), (21, 5), (22, 22), (38, 22), (39, 39)):
        assert guide_crop("video", 0, [0, count], 40, label="clip")["retained_image_frames"] == retained
    assert guide_crop("image", 39, [0, 1], 40, label="last")["retained_image_frames"] == 1
    with pytest.raises(ValueError, match="overrun"):
        guide_crop("video", 38, [0, 5], 40, label="clip")
    crop = guide_crop("audio", 38, [48000, 96000], 40, label="sound")["audio_crop"]
    assert crop == {"source_samples": 48000, "retained_samples": 3600, "remaining_ticks": 3,
                    "max_retained_ticks": 3, "cropped": True}
    with pytest.raises(ValueError, match="audio track"):
        guide_crop("audio", 40, [0, 48000], 40, label="sound")


@pytest.mark.parametrize("at, frame", [(-1, 23), ({"frame": 3}, 3), ({"seconds": "1/4"}, 6)])
def test_timed_image_guide_binds_positive_delivered_index(tmp_path, at, frame):
    from vibecomfy.cli_loader import load_workflow_any
    from astrid.packs.h3_av.shared.stages import _resolved_job_view

    image = tmp_path / "image.png"
    Image.new("RGB", (32, 32)).save(image)
    request = normalize_request({"version": 2, "prompt": "A scene.", "duration": 1, "media": [
        {"id": "end", "asset": "image", "role": "guide", "modality": "image", "at": at}
    ]})
    prepared = prepare_request(request, asset_map={"image": str(image)})
    job = prepared["job"]
    assert job["placed"] == [] and job["conditioning"] == []
    assert job["guides"][0]["status"] == "soft"
    assert job["guides"][0]["requested_at"] == at
    assert job["guides"][0]["resolved_frame"] == frame
    assert prepared["resource_estimate"]["guide_rows"] == 1
    compiled = compile_preparation(prepared, out_dir=tmp_path / "compiled")
    assert compiled["capabilities"]["generation_timing"]["raw_frames"] == 39
    assert "no source-free masks" in compiled["limitations"]
    assert "timed guides are soft conditioning; live adherence is untested" in compiled["limitations"]
    assert not any("no timed keyframes" in row for row in compiled["limitations"])
    view = _resolved_job_view(prepared, compiled)
    assert view["guides"] == job["guides"]
    assert view["contribution_receipt_labels"] == compiled["socket_assembly"]["receipt_labels"]
    assert view["contribution_receipt_labels"]["combination_status"] == "untested"
    assert view["resource_estimate"]["guide_rows"] == 1
    assert view["delivered_frame_count"] == 24
    assert view["references"] == []
    workflow = load_workflow_any(compiled["workflow"]["workflow.py"]["path"])
    api = workflow.compile("api", run_inputs=compiled["workflow_inputs"])
    target_id = next(k for k, row in api.items() if row["class_type"] == "MiniMaxH3ReferenceToVideo")
    guide_id, guide = next((k, row) for k, row in api.items() if row["class_type"] == "MiniMaxH3AddGuide")
    assert guide["inputs"]["frame_idx"] == frame
    assert guide["inputs"]["positive"] == [target_id, 0]
    assert guide["inputs"]["latent"] == [target_id, 1]
    assert api[guide["inputs"]["image"][0]]["class_type"] == "LoadImage"
    assert "vae" in guide["inputs"] and "audio_vae" not in guide["inputs"]
    guider = next(row for row in api.values() if row["class_type"] == "BasicGuider")
    assert guider["inputs"]["conditioning"] == [guide_id, 0]


def test_timed_guides_image_and_audio_chain_at_same_frame(tmp_path):
    from vibecomfy.cli_loader import load_workflow_any
    image = tmp_path / "image.png"
    sound = tmp_path / "sound.wav"
    Image.new("RGB", (32, 32)).save(image)
    _reference_media(sound, "audio")
    request = normalize_request({"version": 2, "prompt": "A scene.", "duration": 1, "media": [
        {"asset": "image", "role": "guide", "modality": "image", "at": 20},
        {"asset": "sound", "role": "guide", "modality": "audio", "at": 20},
    ]})
    prepared = prepare_request(request, asset_map={"image": str(image), "sound": str(sound)})
    rows = prepared["job"]["guides"]
    assert prepared["resource_estimate"]["guide_rows"] == 2
    assert [row["modality"] for row in rows] == ["image", "audio"]
    assert rows[1]["audio_crop"]["cropped"] is True
    assert rows[1]["audio_crop"]["remaining_ticks"] == 6
    assert rows[1]["audio_crop"]["retained_samples"] == 7200
    compiled = compile_preparation(prepared, out_dir=tmp_path / "compiled")
    workflow = load_workflow_any(compiled["workflow"]["workflow.py"]["path"])
    api = workflow.compile("api", run_inputs=compiled["workflow_inputs"])
    picture_id, picture = next((k, row) for k, row in api.items() if row["class_type"] == "MiniMaxH3AddGuide" and "image" in row["inputs"])
    sound_id, audio = next((k, row) for k, row in api.items() if row["class_type"] == "MiniMaxH3AddGuide" and "audio" in row["inputs"])
    assert picture["inputs"]["frame_idx"] == audio["inputs"]["frame_idx"] == 20
    assert picture["inputs"]["latent"] == audio["inputs"]["latent"]
    assert audio["inputs"]["positive"] == [picture_id, 0]
    assert "audio_vae" in audio["inputs"] and "vae" not in audio["inputs"]
    trim = api[audio["inputs"]["audio"][0]]
    assert trim["class_type"] == "TrimAudioDuration"
    assert trim["inputs"]["duration"] == pytest.approx(0.15)
    guider = next(row for row in api.values() if row["class_type"] == "BasicGuider")
    assert guider["inputs"]["conditioning"] == [sound_id, 0]


def test_timed_clip_guide_uses_bounded_loader_without_reference_slot(tmp_path):
    from vibecomfy.cli_loader import load_workflow_any
    video = tmp_path / "guide.mkv"
    _reference_media(video, "video")
    request = normalize_request({"version": 2, "prompt": "A scene.", "duration": 2, "media": [
        {"asset": "clip", "role": "guide", "modality": "video", "at": 12, "range": [0, "1/1"]},
    ]})
    prepared = prepare_request(request, asset_map={"clip": str(video)})
    assert prepared["job"]["guides"][0]["retained_image_frames"] == 22
    assert prepared["job"]["conditioning"] == []
    compiled = compile_preparation(prepared, out_dir=tmp_path / "compiled")
    workflow = load_workflow_any(compiled["workflow"]["workflow.py"]["path"])
    api = workflow.compile("api", run_inputs=compiled["workflow_inputs"])
    guide = next(row for row in api.values() if row["class_type"] == "MiniMaxH3AddGuide")
    loader = api[guide["inputs"]["image"][0]]
    assert guide["inputs"]["frame_idx"] == 12
    assert loader["class_type"] == "VHS_LoadVideoFFmpeg"
    assert loader["inputs"]["frame_load_cap"] == 22
    assert loader["inputs"]["force_rate"] == 24
    assert compiled["capabilities"]["conditioning"] == []


def test_timed_guide_boundary_refusals_precede_graph_assembly(tmp_path):
    video, audio = tmp_path / "guide.mkv", tmp_path / "guide.wav"
    _reference_media(video, "video")
    _reference_media(audio, "audio")
    for modality, path, at, match in (
        ("video", video, 23, "overrun the delivered canvas"),
        ("audio", audio, 24, "past the delivered audio track"),
    ):
        request = normalize_request({"version": 2, "prompt": "A scene.", "duration": 1, "media": [
            {"id": "late", "asset": "guide", "role": "guide", "modality": modality, "at": at},
        ]})
        with pytest.raises(PreparationError, match=match):
            prepare_request(request, asset_map={"guide": str(path)})


def test_timed_guide_snapshot_selects_only_its_native_capability_and_loader(tmp_path):
    from astrid.packs.h3_av.shared.contributions import snapshot_from_job
    video, image = tmp_path / "guide.mkv", tmp_path / "guide.png"
    _reference_media(video, "video")
    Image.new("RGB", (32, 32)).save(image)
    for modality, path in (("image", image), ("video", video)):
        request = normalize_request({"version": 2, "prompt": "A scene.", "duration": 5, "media": [
            {"asset": "guide", "role": "guide", "modality": modality, "at": 0},
        ]})
        prepared = prepare_request(request, asset_map={"guide": str(path)})
        job = prepared["job"]
        assert not job["placed"] and not job["conditioning"] and not job["grants"]
        snapshot = snapshot_from_job(job).as_dict()
        assert "guide" in snapshot["used_kinds"]
        assert "reference" not in snapshot["used_kinds"]
        assert "video_reference" not in snapshot["requirement_conditions"]
        assert ("video_guide" in snapshot["requirement_conditions"]) == (modality == "video")
        classes = {cls for row in snapshot["node_requirements"] for cls in row["classes"]}
        assert ("VHS_LoadVideoFFmpeg" in classes) == (modality == "video")
        assert "VHS_VideoCombine" in classes



def test_guide_rows_counts_timed_occurrences_and_legacy_edit_references(tmp_path):
    source, image = tmp_path / "source.mkv", tmp_path / "look.png"
    _reference_media(source, "video", timeline=True)
    Image.new("RGB", (32, 32)).save(image)
    reference = {"id": "look", "asset": "image", "role": "reference", "modality": "image"}
    timeline = {"asset": "source", "role": "timeline", "modality": "video", "at": {"frame": 0},
                "range": [0, 6], "edit": [{"stream": "video", "during": [0, 6],
                                          "mask": {"full_frame": True}, "guides": ["look"]}]}
    assets = {"source": str(source), "image": str(image)}
    for timed_count in (0, 2):
        timed = [{"asset": "image", "role": "guide", "modality": "image", "at": frame}
                 for frame in range(1, 1 + timed_count)]
        request = normalize_request({"version": 2, "prompt": "A scene.", "duration": 6,
                                     "media": [reference, timeline, *timed]})
        prepared = prepare_request(request, asset_map=assets)
        assert prepared["resource_estimate"]["guide_rows"] == 1 + timed_count
        assert len(prepared["job"].get("guides", [])) == timed_count
        assert len(prepared["job"]["conditioning"]) == 1
        assert prepared["job"]["grants"][0]["references"] == [{"id": "look", "occurrence": "occurrence-1"}]


@pytest.mark.parametrize("socket", ["conditioning", "guider"])
def test_timed_guide_preserves_joined_socket_conditioning(tmp_path, monkeypatch, socket):
    from astrid.packs.h3_av.shared.compile import compile_job
    from tests.packs.h3_av.test_socket_assembly import (
        _admit_fixture, _api, _class_id, _socket_inputs, _socket_provider,
    )

    image = tmp_path / "guide.png"
    Image.new("RGB", (64, 64)).save(image)
    prepared = prepare_request(normalize_request({
        "version": 2, "prompt": "A scene.", "duration": 1,
        "output": {"size": [64, 64]}, "settings": {"turbo": {"enabled": False}},
        "media": [{"asset": "guide", "role": "guide", "modality": "image", "at": -1}],
    }), asset_map={"guide": str(image)})
    prepared["job"]["branches"] = [
        {"id": "left", "encoder": "Omni"}, {"id": "right", "encoder": "Omni"},
    ]
    job, bindings = _admit_fixture(prepared, _socket_inputs(monkeypatch, _socket_provider(socket)))
    compiled = compile_job(job, bindings, tmp_path / "compiled")
    api = _api(compiled)
    guide_id = _class_id(api, "MiniMaxH3AddGuide")
    guider_id = _class_id(api, "BasicGuider")
    sampler_id = _class_id(api, "SamplerCustomAdvanced")
    socket_id = f"socket_fixture_{socket}_apply"
    guide = api[guide_id]["inputs"]
    assert guide["frame_idx"] == 23
    assert guide["latent"] == ["target", 1]
    assert api["branch_join_1"]["inputs"] == {
        "conditioning_1": ["target", 0], "conditioning_2": ["target_1", 0],
    }
    assert api[guider_id]["inputs"]["conditioning"] == [guide_id, 0]
    if socket == "conditioning":
        assert api[socket_id]["inputs"]["conditioning_in"] == ["branch_join_1", 0]
        assert guide["positive"] == [socket_id, 0]
        assert api[sampler_id]["inputs"]["guider"] == [guider_id, 0]
    else:
        assert guide["positive"] == ["branch_join_1", 0]
        assert api[socket_id]["inputs"]["conditioning_in"] == [guide_id, 0]
        assert api[sampler_id]["inputs"]["guider"] == [socket_id, 0]
    assert compiled["socket_assembly"]["calls"][0]["inputs"] == api[socket_id]["inputs"]
    assert compiled["socket_assembly"]["receipt_labels"]["combination_status"] == "untested"
    assert compiled["contribution_snapshot_digest"] == job["contribution_snapshot"]["digest"]


def test_timed_guide_with_timed_prompt_and_phased_adapter(tmp_path):
    """CPU graph and sealed-view control for the Plan 68/116 merge, not inference."""
    import subprocess
    import jsonschema
    from vibecomfy.cli_loader import load_workflow_any
    from astrid.packs.h3_av.shared.generation import CHARACTER_SWAP_ID
    from astrid.packs.h3_av.shared.stages import _resolved_job_view

    video = tmp_path / "performance.mp4"
    replacement, guide = tmp_path / "replacement.png", tmp_path / "guide.png"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=c=green:s=64x64:r=24:d=4",
                    "-an", "-c:v", "mpeg4", "-y", str(video)], check=True, capture_output=True)
    Image.new("RGB", (32, 32), "red").save(replacement)
    Image.new("RGB", (32, 32), "blue").save(guide)
    raw = {"version": 2, "duration": 1,
           "prompt": [{"during": [0, {"frame": 12}], "text": "Replace <Video 1> with <Picture 1>."},
                      {"during": [{"frame": 12}, "end"], "text": "Turn."}],
           "media": [{"id": "performance", "asset": "performance", "role": "reference",
                      "modality": "video", "range": [1, 3], "audio": False, "for": "actor"},
                     {"id": "replacement", "asset": "replacement", "role": "reference",
                      "modality": "image", "for": "actor"},
                     {"id": "end-guide", "asset": "guide", "role": "guide", "modality": "image", "at": -1}],
           "settings": {"adapter": {"id": CHARACTER_SWAP_ID, "strength": 0.7, "phase": [0.2, 0.8]}}}
    schema = Path(__file__).resolve().parents[3] / "astrid/packs/h3_av/schemas/request.v2.json"
    jsonschema.validate(raw, json.loads(schema.read_text()))
    request = normalize_request(raw)
    prepared = prepare_request(request, asset_map={
        "performance": str(video), "replacement": str(replacement), "guide": str(guide)})
    compiled = compile_preparation(prepared, out_dir=tmp_path / "compiled")
    workflow = load_workflow_any(compiled["workflow"]["workflow.py"]["path"])
    api = workflow.compile("api", run_inputs=compiled["workflow_inputs"])

    def one(kind):
        matches = [(ident, row) for ident, row in api.items() if row["class_type"] == kind]
        assert len(matches) == 1, (kind, matches)
        return matches[0]

    target_id, target = one("MiniMaxH3ReferenceToVideo")
    guide_id, guide_node = one("MiniMaxH3AddGuide")
    attach_id, attach = one("ConditioningSetProperties")
    guider_id, guider = one("BasicGuider")
    _, sampler = one("SamplerCustomAdvanced")
    assert guide_node["inputs"]["frame_idx"] == 23
    assert guide_node["inputs"]["positive"] == [target_id, 0]
    assert guide_node["inputs"]["latent"] == [target_id, 1]
    assert attach["inputs"]["cond_NEW"] == [guide_id, 0]
    assert guider["inputs"]["conditioning"] == [attach_id, 0]
    assert sampler["inputs"]["guider"] == [guider_id, 0]
    assert sampler["inputs"]["latent_image"] == [target_id, 1]
    expected_prompt = "[Shot 1] Replace <Video 1> with <Picture 1>.\n[Shot 2] At 00:00.500, Turn."
    assert target["inputs"]["prompt"] == compiled["workflow_inputs"]["prompt"] == expected_prompt
    view = _resolved_job_view(prepared, compiled)
    assert view["guides"] == prepared["job"]["guides"]
    assert view["guides"][0]["status"] == "soft"
    assert view["prompt_timing"]["status"] == "soft"
    assert [row["interval"] for row in view["prompt_timing"]["segments"]] == [[0, 12], [12, 24]]
    assert {row["tag"] for row in view["tag_bindings"]} == {"<Video 1>", "<Picture 1>"}
    assert all(row["for"] == "actor" for row in view["tag_bindings"])
    assert view["contribution_receipt_labels"] == compiled["socket_assembly"]["receipt_labels"]
    assert view["contribution_receipt_labels"]["combination_status"] == "untested"
    assert view["request_digest"] == request.digest

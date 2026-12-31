"""HP-2: a pass's SIGMAS come from `denoise.start` or bounded knots on the model's shift."""
from __future__ import annotations

import json
import math
import re

import pytest

from astrid.packs.h3_av.shared.compile import CompilationError, compile_job
from astrid.packs.h3_av.shared.generation import (
    build_generation_workflow, generation_inputs_from_bindings, resolve_denoise,
)
from astrid.packs.h3_av.shared.prepare import prepare_request
from astrid.packs.h3_av.shared.request import normalize_request
from tests.packs.h3_av.test_hp_1 import _prepared_job
from tests.packs.h3_av.test_socket_assembly import _admit_fixture

MODEL = "minimax_h3_ref2va_pruned_int8_convrot.safetensors"


def _api(*, steps=8, video_shift=12.0, denoise=None):
    inputs = generation_inputs_from_bindings(
        references=["portrait.png"], prompt="A scene.", frames=24, model=MODEL,
        steps=steps, seed=1, video_shift=video_shift, denoise=denoise)
    return build_generation_workflow(inputs).compile("api", run_inputs={"reference_0": "portrait.png"})


def _one(api, class_type):
    rows = [row for row in api.values() if row["class_type"] == class_type]
    assert len(rows) == 1, class_type
    return rows[0]


# Reviewed oracle: ComfyUI's BasicScheduler + simple_scheduler over the H3
# model sampling (ModelSamplingDiscreteFlow, 1000 timesteps, video shift only),
# transcribed from comfy_extras/nodes_custom_sampler.py and comfy/samplers.py.
def _flow_sigma(shift, t):
    return shift * t / (1 + (shift - 1) * t)


def _oracle_basic_scheduler(shift, steps, denoise):
    table = [_flow_sigma(shift, (i + 1) / 1000) for i in range(1000)]
    total = steps if denoise >= 1.0 else int(steps / denoise)
    stride = len(table) / total
    sigmas = [table[-(1 + int(x * stride))] for x in range(total)] + [0.0]
    return sigmas[-(steps + 1):]


def test_start_055_yields_the_truncated_schedule_the_oracle_predicts():
    api = _api(denoise={"start": 0.55})
    schedule = _one(api, "BasicScheduler")
    assert (schedule["inputs"]["steps"], schedule["inputs"]["scheduler"],
            schedule["inputs"]["denoise"]) == (8, "simple", 0.55)
    shifted = api[schedule["inputs"]["model"][0]]
    assert shifted["class_type"] == "MiniMaxH3SigmaShift"
    assert shifted["inputs"]["shift_video"] == 12.0
    assert api[_one(api, "SamplerCustomAdvanced")["inputs"]["sigmas"][0]] is schedule

    oracle = _oracle_basic_scheduler(shifted["inputs"]["shift_video"], 8, 0.55)
    full = _oracle_basic_scheduler(12.0, 8, 1.0)
    assert len(oracle) == len(full) == 9  # same step count, truncated start
    assert oracle[-1] == 0.0 and all(a > b for a, b in zip(oracle, oracle[1:]))
    # int(8 / 0.55) = 14 points: sampling starts at t = 8 / 14 on the shifted clock.
    assert oracle[0] == pytest.approx(_flow_sigma(12.0, 8 / 14), abs=2e-3)
    assert oracle[0] < full[0] == pytest.approx(1.0)


def test_start_one_matches_today():
    today = _api()
    assert _one(today, "BasicScheduler")["inputs"]["denoise"] == 1.0
    explicit = _api(denoise={"start": 1.0})
    assert json.dumps(explicit, sort_keys=True) == json.dumps(today, sort_keys=True)
    assert resolve_denoise(None, steps=8) is None


@pytest.mark.parametrize("denoise", [
    {"start": 0}, {"start": -0.1}, {"start": 1.01}, {"start": math.nan}, {"start": math.inf},
    {"start": "0.5"}, {"start": True}, {"start": None},
    {"start": 0.005},  # int(8 / 0.005) = 1600 points exceeds the 1000-point sigma table
    {}, {"start": 0.5, "knots": [0.8, 0.6, 0.4, 0.3, 0.2, 0.15, 0.1, 0.05]},
    {"stop": 0.5}, 0.5, "0.5", [0.5],
])
def test_out_of_range_start_is_refused(denoise):
    with pytest.raises(ValueError, match="settings.denoise"):
        _api(denoise=denoise)


@pytest.mark.parametrize("knots", [
    [0.8, 0.6, 0.4],  # one knot per step
    [0.8] * 8,  # not strictly descending
    [0.5, 0.6, 0.4, 0.3, 0.2, 0.15, 0.1, 0.05],
    [1.1, 0.6, 0.4, 0.3, 0.2, 0.15, 0.1, 0.05],
    [0.8, 0.6, 0.4, 0.3, 0.2, 0.15, 0.1, 0.0],
    [0.8, 0.6, 0.4, 0.3, 0.2, 0.15, 0.1, -0.1],
    [0.8, 0.6, 0.4, 0.3, 0.2, 0.15, 0.1, "0.05"],
    [0.8, 0.6, 0.4, 0.3, 0.2, 0.15, 0.1, math.nan],
    "0.8, 0.6", 0.8,
])
def test_bad_knots_are_refused(knots):
    with pytest.raises(ValueError, match="settings.denoise"):
        _api(denoise={"knots": knots})


KNOTS = [0.9, 0.7, 0.5, 0.35, 0.2, 0.1, 0.05, 0.01]


@pytest.mark.parametrize("shift", [12.0, 3.0])
def test_manual_knots_land_on_the_models_video_shift(shift):
    api = _api(video_shift=shift, denoise={"knots": KNOTS})
    assert not [row for row in api.values() if row["class_type"] == "BasicScheduler"]
    manual = _one(api, "ManualSigmas")
    assert api[_one(api, "SamplerCustomAdvanced")["inputs"]["sigmas"][0]] is manual
    # ManualSigmas parses with this regex: exponent notation would split a value.
    parsed = [float(token) for token in re.findall(r"[-+]?(?:\d*\.*\d+)", manual["inputs"]["sigmas"])]
    expected = [_flow_sigma(shift, t) for t in KNOTS] + [0.0]
    assert parsed == pytest.approx(expected, abs=1e-9)
    assert len(parsed) == 9 and parsed[-1] == 0.0
    assert all(a > b for a, b in zip(parsed, parsed[1:]))


def test_knot_shift_is_the_video_shift_not_identity():
    sigmas = {shift: _api(video_shift=shift, denoise={"knots": KNOTS}) for shift in (12.0, 3.0)}
    text = {shift: _one(api, "ManualSigmas")["inputs"]["sigmas"] for shift, api in sigmas.items()}
    assert text[12.0] != text[3.0]
    assert _flow_sigma(12.0, 0.9) > 0.9  # shift raises every interior sigma



# --- R1.17: a truncated schedule needs content to start from ------------------

def _declared(tmp_path, passes):
    """A source-free job's declared passes, admitted for compilation."""
    return _prepared_job(tmp_path, passes=passes)


def test_a_source_free_first_pass_may_not_start_below_full(tmp_path):
    job, bindings = _declared(tmp_path, [
        {"id": "pass-1", "denoise": {"start": 0.55}},
        {"id": "pass-2", "init": {"pass": "pass-1", "output": "latent"}},
    ])
    with pytest.raises(CompilationError, match="pass 'pass-1' has no init"):
        compile_job(job, bindings, tmp_path / "compiled")
    assert not (tmp_path / "compiled").exists()


def test_a_source_free_first_pass_may_not_start_from_a_knot_below_full(tmp_path):
    job, bindings = _declared(tmp_path, [
        {"id": "pass-1", "denoise": {"knots": KNOTS}},
        {"id": "pass-2", "init": {"pass": "pass-1", "output": "latent"}},
    ])
    with pytest.raises(CompilationError, match="pass 'pass-1' has no init"):
        compile_job(job, bindings, tmp_path / "compiled")


def test_a_later_pass_with_no_init_may_not_start_below_full(tmp_path):
    job, bindings = _declared(tmp_path, [
        {"id": "pass-1"},
        {"id": "pass-2", "denoise": {"start": 0.55}},
    ])
    with pytest.raises(CompilationError, match="pass 'pass-2' has no init"):
        compile_job(job, bindings, tmp_path / "compiled")


def test_a_source_free_first_pass_starting_at_full_is_allowed(tmp_path):
    job, bindings = _declared(tmp_path, [
        {"id": "pass-1", "denoise": {"start": 1.0}},
        {"id": "pass-2", "init": {"pass": "pass-1", "output": "latent"}},
    ])
    result = compile_job(job, bindings, tmp_path / "compiled")
    assert result["capabilities"]["pass_count"] == 2


def test_a_pass_that_reads_an_earlier_pass_may_start_below_full(tmp_path):
    job, bindings = _declared(tmp_path, [
        {"id": "pass-1"},
        {"id": "pass-2", "init": {"pass": "pass-1", "output": "latent"}, "denoise": {"start": 0.55}},
    ])
    result = compile_job(job, bindings, tmp_path / "compiled")
    assert result["capabilities"]["passes"][1]["denoise"] == {"start": 0.55}


def _masked_edit_job(tmp_path, passes):
    """A job whose target latent already holds the source, so no pass starts empty."""
    import subprocess

    from PIL import Image

    source = tmp_path / "source.mp4"
    subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi",
         "-i", "color=c=blue:s=1024x576:r=24", "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo",
         "-t", "1", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", str(source)],
        check=True)
    mask = tmp_path / "mask.png"
    Image.new("L", (1024, 576), 255).save(mask)
    prepared = prepare_request(normalize_request({
        "version": 2, "duration": 1, "prompt": "Edit the source.",
        "media": [{"id": "source", "asset": "source", "role": "timeline", "modality": "video",
                   "at": {"frame": 0}, "range": [0, 1],
                   "edit": [{"stream": "video", "during": [0, 1], "mask": {"asset": "mask"}}]}]}),
        asset_map={"source": str(source), "mask": str(mask)})
    prepared["job"]["passes"] = passes
    return _admit_fixture(prepared, None)


@pytest.mark.ffmpeg
def test_a_masked_edits_first_pass_may_start_below_full(tmp_path):
    job, bindings = _masked_edit_job(tmp_path, [
        {"id": "pass-1", "denoise": {"start": 0.55}},
        {"id": "pass-2", "init": {"pass": "pass-1", "output": "decoded"}, "edit": "carry"},
    ])
    result = compile_job(job, bindings, tmp_path / "compiled")
    assert result["capabilities"]["pass_count"] == 2
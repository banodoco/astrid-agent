from __future__ import annotations

import hashlib
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from astrid.packs.h3_av.shared.compose import (
    CompositionError,
    _sample_digest,
    compose_candidate,
)
from astrid.packs.h3_av.shared.compile import compile_preparation
from astrid.packs.h3_av.shared.prepare import prepare_request
from astrid.packs.h3_av.shared.request import normalize_request
from astrid.packs.h3_av.shared.timing import ContinuationTimingError, plan_continuation
from astrid.packs.h3_av.shared.verify import verify_candidate


def _request():
    return normalize_request({
        "version": 2, "duration": 6, "prompt": "Continue the speaker into the requested end state.", "continuation": True,
        "media": [{"id": "source", "asset": "source", "role": "timeline", "modality": "video",
                   "at": {"frame": 0}, "range": [0, 5]}],
        "settings": {},
    })


def _run(command: list[str]) -> None:
    subprocess.run(command, check=True, capture_output=True, text=True)


def _av(path: Path, *, frames: int, color: str, frequency: int) -> None:
    duration = frames / 24
    _run(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            f"color=c={color}:s=1024x576:r=24",
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency={frequency}:sample_rate=48000",
            "-frames:v",
            str(frames),
            "-t",
            str(duration),
            "-c:v",
            "ffv1",
            "-c:a",
            "pcm_s16le",
            str(path),
        ]
    )


def _video(path: Path, *, frames: int, color: str) -> None:
    _run(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            f"color=c={color}:s=1024x576:r=24",
            "-frames:v",
            str(frames),
            "-c:v",
            "ffv1",
            str(path),
        ]
    )


def _audio(path: Path, *, frames: int, frequency: int) -> None:
    _run(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency={frequency}:sample_rate=48000",
            "-t",
            str(frames / 24),
            "-c:a",
            "flac",
            str(path),
        ]
    )


def test_timing_separates_preserved_context_from_net_new_frames() -> None:
    timing = plan_continuation(source_end=5, output_duration=6)

    assert timing.source_frames == 120
    assert timing.requested_new_frames == 24
    assert timing.context_frames == 39
    assert timing.raw_extension_frames == 73
    assert timing.generated_capacity_frames == 34
    assert timing.trim_tail_frames == 10
    assert timing.expected_graph_output_frames == 154
    assert timing.workflow_duration == 73 / 24


def test_timing_rejects_zero_or_subframe_suffix_before_execution() -> None:
    with pytest.raises(ContinuationTimingError, match="at least one net new frame"):
        plan_continuation(source_end=5, output_duration=5)
    with pytest.raises(ContinuationTimingError, match="24 fps frame grid"):
        plan_continuation(source_end=5, output_duration=5.01)


def test_compiler_exports_raw_h3_duration_not_requested_suffix_duration(tmp_path: Path) -> None:
    from vibecomfy.security.provenance import Provenance
    from vibecomfy.workflow_bundle import load_bundle

    source = tmp_path / "source.mp4"
    source.write_bytes(b"synthetic-source")
    preparation = prepare_request(_request(), asset_map={"source": str(source)})

    compilation = compile_preparation(preparation, out_dir=tmp_path / "compiled")

    assert compilation["workflow_inputs"]["duration"] == 73 / 24
    assert compilation["workflow_inputs"]["duration"] != 1.0
    assert compilation["workflow_inputs"]["source_frames"] == 120
    assert compilation["continuation_timing"]["expected_graph_output_frames"] == 154
    assert compilation["continuation_timing"]["requested_output_frames"] == 144
    workflow_source = Path(compilation["workflow"]["workflow.py"]["path"]).read_text(
        encoding="utf-8"
    )
    assert "max(5, round(a * 24)) + (5 - (max(5, round(a * 24)) % 17)) % 17" in workflow_source
    graph = load_bundle(compilation["workflow"]["workflow.py"]["path"], trust=Provenance.USER_CONFIRMED).workflow
    api = graph.compile("api", run_inputs=compilation["workflow_inputs"])
    assert api["102"]["class_type"] == "ComfyMathExpression"
    assert api["102"]["inputs"]["values.a"] == 73 / 24
    changed = graph.compile("api", run_inputs={**compilation["workflow_inputs"], "duration": 1.0})
    assert changed["102"]["inputs"]["values.a"] == 1.0


@pytest.mark.ffmpeg
def test_muxed_continuation_composes_real_suffix_and_rejects_prior_noop(tmp_path: Path) -> None:
    source = tmp_path / "source.mkv"
    generated = tmp_path / "generated-full-timeline.mkv"
    _av(source, frames=120, color="blue", frequency=440)
    _av(generated, frames=154, color="red", frequency=880)
    preparation = prepare_request(_request(), asset_map={"source": str(source)})

    with pytest.raises(CompositionError, match="no net new frames"):
        compose_candidate(
            preparation=preparation,
            generated=source,
            source=source,
            out_dir=tmp_path / "noop",
        )

    composition = compose_candidate(
        preparation=preparation,
        generated=generated,
        source=source,
        out_dir=tmp_path / "composed",
    )
    report = verify_candidate(
        preparation=preparation,
        composition=composition,
        source=source,
    )

    candidate = Path(composition["candidate"]["path"])
    assert composition["composition"]["output_roles"] == ["muxed_av"]
    assert composition["coverage"]["generated"]["video"]["frames"] == 154
    assert composition["coverage"]["candidate"]["video"]["frames"] == 144
    assert composition["coverage"]["candidate"]["requested_duration"] == 6
    assert report["coverage"]["video"]["frames"] == 144
    assert report["preservation"]["status"] == "protected_sample_evidence"
    source_blue, _ = _sample_digest(source, "video", 0, 1)
    suffix_red, _ = _sample_digest(candidate, "video", 5, 1)
    assert suffix_red != source_blue


def test_native_prefix_minimum_usable_source_is_39_frames():
    from fractions import Fraction

    with pytest.raises(ContinuationTimingError, match="at least 39 source frames; received 38"):
        plan_continuation(source_end=Fraction(38, 24), output_duration=Fraction(62, 24))
    plan = plan_continuation(source_end=Fraction(39, 24), output_duration=Fraction(63, 24))
    assert (plan.context_frames, plan.raw_extension_frames, plan.requested_new_frames) == (39, 73, 24)


def test_full_canvas_sr5_audio_weights_do_not_establish_context_equivalence():
    """A hand-built canvas tests actual SR5 reduction against native row weights.

    This cannot certify VAE parity: the source comparison separately records
    all-sample V2V replacement versus context-window replacement, and the
    unproved independent-tail/full-canvas temporal encoding phase.
    """
    import json
    from astrid.packs.h3_av.shared.compile import _resample_audio_mask

    fixture = json.loads((Path(__file__).parent / "fixtures/prefix_context_comparison.json").read_text())
    full_canvas = _resample_audio_mask(fixture["full_canvas_frame_mask"], fixture["target_audio_ticks"])
    native = fixture["native_audio_weights"]
    assert len(full_canvas) == len(native) == 122
    differing = [index for index, (first, second) in enumerate(zip(full_canvas, native, strict=True))
                 if abs(first - second) > 1e-8]
    assert differing == fixture["differing_audio_ticks"] == list(range(57, 66))
    assert native[57:65] == pytest.approx([
        0.0380602337, 0.1464466094, 0.3086582838, 0.5,
        0.6913417162, 0.8535533906, 0.9619397663, 1.0])
    assert full_canvas[57:64] == [0] * 7
    assert full_canvas[64:66] == pytest.approx([0.0942622951, 0.6926229508])





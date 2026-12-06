from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from astrid.packs.vibecomfy import invocation_preflight
from astrid.packs.vibecomfy.actions.run import run as worker_run


pytestmark = pytest.mark.ffmpeg


def _ffmpeg(*arguments: str) -> None:
    subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *arguments],
        check=True,
        capture_output=True,
    )


def _write_cfr(path: Path, *, rate: str = "24", duration: str = "1") -> None:
    _ffmpeg(
        "-f", "lavfi",
        "-i", f"color=c=blue:s=16x16:r={rate}",
        "-f", "lavfi",
        "-i", "sine=frequency=440:sample_rate=32000",
        "-t", duration,
        "-map", "0:v",
        "-map", "1:a",
        "-c:v", "libx264",
        "-pix_fmt", "yuv420p",
        "-c:a", "aac",
        str(path),
    )


def _write_vfr(path: Path) -> None:
    first = path.with_name("vfr-first.mp4")
    second = path.with_name("vfr-second.mp4")
    _ffmpeg(
        "-f", "lavfi", "-i", "color=c=blue:s=16x16:r=24", "-t", "0.5",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", str(first),
    )
    _ffmpeg(
        "-f", "lavfi", "-i", "color=c=red:s=16x16:r=12", "-t", "0.5",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", str(second),
    )
    concat = path.with_name("vfr-input.txt")
    concat.write_text(f"file '{first}'\nfile '{second}'\n", encoding="utf-8")
    _ffmpeg("-f", "concat", "-safe", "0", "-i", str(concat), "-c", "copy", str(path))


def _write_short_audio(path: Path) -> None:
    _ffmpeg(
        "-f", "lavfi",
        "-i", "color=c=blue:s=16x16:r=24",
        "-f", "lavfi",
        "-i", "sine=frequency=440:sample_rate=32000",
        "-filter_complex", "[1:a]atrim=duration=0.7[a]",
        "-map", "0:v",
        "-map", "[a]",
        "-t", "1",
        "-c:v", "libx264",
        "-pix_fmt", "yuv420p",
        "-c:a", "aac",
        str(path),
    )


def _loaded_h3_workflow() -> SimpleNamespace:
    class Workflow:
        inputs = {
            "source_video": SimpleNamespace(
                node_id="7", field="video", media_semantics="video"
            )
        }
        outputs = [SimpleNamespace(node_id="3")]
        edges = [SimpleNamespace(from_node="7", to_node="3")]

        def compile(self, _kind: str, *, run_inputs: dict[str, object]) -> dict[str, object]:
            return {
                "7": {
                    "class_type": "H3LoadVideo",
                    "inputs": {"video": run_inputs["source_video"]},
                },
                "3": {"class_type": "H3Output", "inputs": {}},
            }

    return SimpleNamespace(
        resolved=SimpleNamespace(
            workflow=Workflow(),
            workflow_identity="h3-media-fixture",
            revision_id="rev-1",
            semantic_digest="sha256:" + "1" * 64,
        ),
        workflow_content_digest="sha256:" + "2" * 64,
    )


def _assert_worker_rejects_before_production(
    media: Path,
    workflow_path: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    match: str,
) -> None:
    monkeypatch.setattr(
        "astrid.packs.vibecomfy.production_engine.load_workflow_path",
        lambda *_args, **_kwargs: _loaded_h3_workflow(),
    )
    production = Mock(side_effect=AssertionError("production execution was reached"))
    monkeypatch.setattr(
        "astrid.packs.vibecomfy.production_engine.run_workflow_result_path",
        production,
    )

    with pytest.raises(invocation_preflight.InvocationPreflightError, match=match):
        worker_run._run_and_settle(
            workflow_path,
            tmp_path / "run",
            task_identity="task-1",
            source_video=str(media),
            source_video_node="7",
        )

    production.assert_not_called()


def test_worker_rejects_real_23_98_cfr_source_before_production(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    media = tmp_path / "cfr-2398.mp4"
    _write_cfr(media, rate="24000/1001")
    workflow = tmp_path / "workflow.py"
    workflow.write_text("workflow = 'fixture'", encoding="utf-8")

    _assert_worker_rejects_before_production(
        media, workflow, tmp_path, monkeypatch, match="H3_SOURCE_AV_RATE"
    )


def test_worker_rejects_real_vfr_source_before_production(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    media = tmp_path / "vfr.mp4"
    _write_vfr(media)
    workflow = tmp_path / "workflow.py"
    workflow.write_text("workflow = 'fixture'", encoding="utf-8")

    _assert_worker_rejects_before_production(
        media, workflow, tmp_path, monkeypatch, match="H3_SOURCE_AV_RATE"
    )


def test_worker_rejects_real_audio_duration_mismatch_before_production(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    media = tmp_path / "short-audio.mp4"
    _write_short_audio(media)
    workflow = tmp_path / "workflow.py"
    workflow.write_text("workflow = 'fixture'", encoding="utf-8")

    _assert_worker_rejects_before_production(
        media, workflow, tmp_path, monkeypatch, match="H3_SOURCE_AV_MISMATCH"
    )


@pytest.mark.parametrize("rate,layout", [(44100, "stereo"), (48000, "5.1")])
def test_source_owned_pcm_is_validated_before_submission(tmp_path, rate, layout):
    from astrid.packs.h3_av.shared.prepare import PreparationError, prepare_request
    from astrid.packs.h3_av.shared.request import normalize_request

    source = tmp_path / "source.mkv"
    _ffmpeg("-f", "lavfi", "-i", "color=s=1024x576:r=24:d=1",
            "-f", "lavfi", "-i", f"anullsrc=r={rate}:cl={layout}",
            "-t", "1", "-c:v", "ffv1", "-c:a", "pcm_s16le", str(source))
    raw = {"version": 2, "duration": 1, "prompt": "Edit", "media": [{
        "asset": "source", "role": "timeline", "modality": "video", "at": {"frame": 0},
        "range": [0, 1], "edit": [
            {"stream": "video", "during": [0, 1], "mask": {"rectangle": [0, 0, 128, 128]}},
            {"stream": "audio", "during": [0, 0.5], "strength": 0.5}]}]}
    with pytest.raises(PreparationError, match="source-owned audio rejected before submission"):
        prepare_request(normalize_request(raw), asset_map={"source": str(source)})
    raw["media"][0]["edit"][1]["during"] = [0, 1]
    prepared = prepare_request(normalize_request(raw), asset_map={"source": str(source)})
    assert prepared["mask_schedule"]["audio"]["protected_intervals"] == []


def test_44100hz_continuation_and_preserve_only_keep_existing_admission(tmp_path):
    from astrid.packs.h3_av.shared.prepare import prepare_request
    from astrid.packs.h3_av.shared.request import normalize_request

    source = tmp_path / "source.mkv"
    _ffmpeg("-f", "lavfi", "-i", "color=s=1024x576:r=24:d=1", "-f", "lavfi", "-i",
            "anullsrc=r=44100:cl=stereo", "-t", "1", "-c:v", "ffv1", "-c:a", "pcm_s16le", str(source))
    timeline = {"asset": "source", "role": "timeline", "modality": "video", "at": {"frame": 0}, "range": [0, 1]}
    continuation = {"version": 2, "duration": 2, "prompt": "Continue", "continuation": True, "media": [timeline]}
    prep = prepare_request(normalize_request(continuation), asset_map={"source": str(source)})
    assert prep["request"]["continuation"] is True
    timeline["edit"] = [{"stream": "audio", "during": [0, 1], "action": "preserve"}]
    preserve = {"version": 2, "duration": 1, "prompt": "Keep", "media": [timeline]}
    prep = prepare_request(normalize_request(preserve), asset_map={"source": str(source)})
    assert prep["mask_schedule"]["audio"]["protected_intervals"] == [[0.0, 1.0]]


def test_cc7d1_48000hz_audio_bearing_offset_zero_stays_native(tmp_path):
    from astrid.packs.h3_av.shared.prepare import prepare_request
    from astrid.packs.h3_av.shared.request import normalize_request

    source = tmp_path / "source.mkv"
    _ffmpeg("-f", "lavfi", "-i", "color=s=1024x576:r=24:d=2", "-f", "lavfi", "-i",
            "sine=frequency=440:sample_rate=48000", "-t", "2",
            "-c:v", "ffv1", "-c:a", "pcm_s16le", "-ac", "2", str(source))
    request = {"version": 2, "duration": 3, "prompt": "Continue", "continuation": True,
               "media": [{"asset": "source", "role": "timeline", "modality": "video",
                          "at": {"frame": 0}, "range": [0, 2]}]}
    prepared = prepare_request(normalize_request(request), asset_map={"source": str(source)})
    assert prepared["job"]["passes"] == [{"id": "pass-1"}]


@pytest.mark.parametrize("rate", [None, "N/A", "0"], ids=["missing", "unknown", "zero"])
def test_cc7d1_missing_or_unknown_audio_rate_stays_native(rate):
    from astrid.packs.h3_av.shared.prepare import _select_captured_continuation

    digest = "a" * 64
    source = {"asset": "source", "role": "timeline", "modality": "video",
              "resolved_at": {"value": 0}, "resolved_range": [0, 48],
              "resolved_streams": {"video": {"track": 0, "clock": 24, "range": [0, 48]},
                                   "audio": {"track": 1, "clock": 48000, "range": [0, 96000]}}}
    value = {"continuation": True, "duration": 3, "media": [source]}
    assets = [{"asset": "source", "status": "resolved", "sha256": digest}]
    audio_stream = {"codec_type": "audio", "index": 1}
    if rate is not None:
        audio_stream["sample_rate"] = rate
    # Match _measure_originals' fallback clocks; neither is evidence of a rate.
    fallback_clock = 24 if rate == "0" else 48000
    measured = {digest: {"sha256": digest, "tracks": [
        {"stream": "video", "index": 0, "clock": 24, "count": 48, "duration": 2},
        {"stream": "audio", "index": 1, "clock": fallback_clock,
         "count": 96000, "duration": 2},
    ], "_probe": {"streams": [{"codec_type": "video", "index": 0}, audio_stream]}}}
    assert _select_captured_continuation(value, assets, measured, None) is False
    frozen = {digest: {key: val for key, val in measured[digest].items() if key != "_probe"}}
    assert _select_captured_continuation(value, assets, frozen, None) is False
    # Prove this fixture reaches the classifier and still obeys the prior offset rule.
    source["resolved_range"] = [1, 48]
    source["resolved_streams"]["video"]["range"] = [1, 48]
    assert _select_captured_continuation(value, assets, measured, None) is True


@pytest.mark.parametrize("rate,expected_pass", [(44100, "captured-continuation"), (48000, "pass-1")])
def test_cc7d1_original_rate_agrees_at_preflight_and_sealed_pass(tmp_path, monkeypatch, rate, expected_pass):
    """Observe both classifier calls on the original and the frozen-source replay."""
    import hashlib
    import json
    from fractions import Fraction

    from astrid.packs.h3_av.shared import prepare
    from astrid.packs.h3_av.shared.request import normalize_request

    source = tmp_path / "source.mkv"
    _ffmpeg("-f", "lavfi", "-i", "color=s=1024x576:r=24:d=2", "-f", "lavfi", "-i",
            f"sine=frequency=440:sample_rate={rate}", "-t", "2",
            "-c:v", "ffv1", "-c:a", "pcm_s16le", "-ac", "2", str(source))
    original_digest = hashlib.sha256(source.read_bytes()).hexdigest()
    request = normalize_request({
        "version": 2, "duration": 3, "prompt": "Continue", "continuation": True,
        "media": [{"asset": "source", "role": "timeline", "modality": "video",
                   "at": {"frame": 0}, "range": [0, 2]}],
    })
    classify = prepare._select_captured_continuation
    observed = []

    def observe(value, assets, measurements, source_conform):
        digest = next(row["sha256"] for row in assets if row["asset"] == "source")
        measured = measurements[digest]
        timeline = next(row for row in value["media"] if row["role"] == "timeline")
        track = next(row for row in measured["tracks"] if row["stream"] == "audio"
                     and row["index"] == timeline["resolved_streams"]["audio"]["track"])
        answer = classify(value, assets, measurements, source_conform)
        observed.append((digest, Fraction(track["clock"]), "_probe" in measured, answer))
        return answer

    monkeypatch.setattr(prepare, "_select_captured_continuation", observe)
    controller_dir = tmp_path / "controller"
    prepared = prepare.prepare_request(request, asset_map={"source": str(source)}, out_dir=controller_dir)
    conform = prepared["source_conform"]
    assert conform["source"]["sha256"] == original_digest
    assert "_probe" not in conform["source"]["original_measurement"]
    assert conform["audio"]["sample_rate"] == 48000
    derivative = controller_dir / "conformed-source" / "source.mp4"
    derivative_digest = hashlib.sha256(derivative.read_bytes()).hexdigest()
    assert derivative_digest == conform["output"]["sha256"] != original_digest
    frozen = json.loads(json.dumps({
        "version": 2, "request_digest": request.digest, "asset": "source",
        "managed_source": {"digest": "sha256:" + derivative_digest, "sha256": derivative_digest,
                           "bytes": derivative.stat().st_size, "filename": derivative.name},
        "conform": conform, "contribution_snapshot": prepared["job"]["contribution_snapshot"],
    }))
    replayed = prepare.prepare_request(request, asset_map={"source": str(derivative)},
                                       out_dir=tmp_path / "worker", frozen_source=frozen)
    captured = expected_pass == "captured-continuation"
    assert observed == [(original_digest, rate, True, captured)] * 2 + [
        (original_digest, rate, False, captured)] * 2
    assert prepared["job"]["passes"] == replayed["job"]["passes"] == [{"id": expected_pass}]



def test_readable_source_rejects_missing_audio_ownership_schedule(tmp_path, monkeypatch):
    from astrid.packs.h3_av.shared import prepare
    from astrid.packs.h3_av.shared.request import normalize_request

    source = tmp_path / "source.mkv"
    _ffmpeg("-f", "lavfi", "-i", "color=s=1024x576:r=24:d=1", "-f", "lavfi", "-i",
            "anullsrc=r=48000:cl=stereo", "-t", "1", "-c:v", "ffv1", "-c:a", "pcm_s16le", str(source))
    raw = {"version": 2, "duration": 1, "prompt": "Edit", "media": [{
        "asset": "source", "role": "timeline", "modality": "video", "at": {"frame": 0}, "range": [0, 1]}]}
    monkeypatch.setattr(prepare, "_v2_mask_schedule", lambda *_args, **_kwargs: {"status": "ready"})
    with pytest.raises(prepare.PreparationError, match="audio ownership schedule is missing or malformed"):
        prepare.prepare_request(normalize_request(raw), asset_map={"source": str(source)})

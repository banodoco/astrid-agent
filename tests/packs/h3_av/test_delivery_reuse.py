"""CT-11d: one delivery comparison per finalize, with content-bound reuse."""
from __future__ import annotations

import copy
import hashlib
import importlib
import json
import os
import shutil
from pathlib import Path

import pytest

from astrid.packs.h3_av.shared import compose
from astrid.packs.h3_av.shared.prepare import prepare_request
from astrid.packs.h3_av.shared.request import normalize_request
from astrid.packs.h3_av.shared.verify import VerificationError, verify_candidate
from tests.packs.h3_av.test_handle_build_compose import _bridge_media_fixture

pytestmark = pytest.mark.ffmpeg


def _count_delivery(monkeypatch, module):
    calls = []
    real_clock = module._exact_delivery_audio_clock

    def clock(preparation, owners=None, **kwargs):
        # Preparation also checks its clock; only the delivery oracle supplies
        # the resolved owners and decodes the final RGB/PCM file.
        if owners is not None and not kwargs.get("defer_unmeasured", False):
            calls.append(preparation["request_digest"])
        return real_clock(preparation, owners, **kwargs)

    monkeypatch.setattr(module, "_exact_delivery_audio_clock", clock)
    return calls


@pytest.fixture
def delivery_count(monkeypatch):
    return _count_delivery(monkeypatch, compose)


@pytest.fixture
def preserved(tmp_path):
    source = tmp_path / "source.mkv"
    rgb, pcm = _bridge_media_fixture(source, 6, 11)
    request = normalize_request({
        "version": 2, "prompt": "Keep the complete source.", "duration": "6/24",
        "output": {"size": [64, 32]},
        "media": [{"id": "source", "asset": "source", "role": "timeline",
                   "modality": "video", "at": {"frame": 0},
                   "range": [{"frame": 0}, {"frame": 6}]}],
    })
    preparation = prepare_request(request, asset_map={"source": str(source)})
    return preparation, source, rgb, pcm


def _compose(preserved, tmp_path):
    preparation, source, _rgb, _pcm = preserved
    return compose.compose_candidate(preparation=preparation, generated=source,
                                     source=source, out_dir=tmp_path / "composition")


def test_finalize_compares_delivery_once_and_keeps_delivered_bytes(
    preserved, tmp_path, delivery_count,
):
    preparation, source, rgb, pcm = preserved
    composition = _compose(preserved, tmp_path)
    result = verify_candidate(preparation=preparation, composition=composition, source=source)
    assert len(delivery_count) == 1
    candidate = Path(composition["candidate"]["path"])
    assert candidate.read_bytes() == source.read_bytes()
    expected_digest = hashlib.sha256(source.read_bytes()).hexdigest()
    assert composition["candidate"] == {
        "path": str(candidate), "sha256": expected_digest, "size": source.stat().st_size,
    }
    assert result["candidate_sha256"] == expected_digest
    assert result["preservation"]["exact_delivery"] == composition["preservation_evidence"]["exact_delivery"]
    assert result["preservation"]["exact_delivery"]["owner_bytes_compared"] is True
    assert b"".join(compose._decoded_rgb(candidate, first=0, count=6, width=64, height=32)) == rgb
    assert compose._decode_exact_pcm(candidate) == (pcm, 2)
    print(f"delivery_comparisons={len(delivery_count)}; candidate_sha256={expected_digest}")


def test_real_h3_finish_compares_delivery_once(tmp_path, monkeypatch):
    import astrid.packs.vibecomfy.extensions  # noqa: F401
    from astrid.core.generation import entries
    from astrid.core.generation.local_job import _admit_local_build

    source, generated = tmp_path / "source.mkv", tmp_path / "generated.mkv"
    source_rgb, source_pcm = _bridge_media_fixture(source, 120, 23)
    generated_rgb, generated_pcm = _bridge_media_fixture(generated, 141, 149)
    request = tmp_path / "request.json"
    request.write_text(json.dumps({
        "version": 2, "prompt": "Keep this occurrence between generated time.",
        "duration": "141/24", "output": {"size": [64, 32]},
        "media": [{"id": "insert", "asset": "source", "role": "timeline", "modality": "video",
                   "at": {"frame": 51}, "range": [{"frame": 7}, {"frame": 46}]}],
    }))
    inputs = {"request": str(request), "asset_map": {"source": str(source)}}
    job_dir = tmp_path / "job"
    entry = entries.find_entry("h3")
    hooks = entries.entry_hooks(entry)
    job = {**entries.entry_job(entry, inputs, job_dir, hooks=hooks),
           "manifest": {"models": [], "extra": {"nodes": []}}}
    built = entries.build_entry(entry, inputs, job_dir)
    job["execution_context"] = _admit_local_build(
        built["transport"].build_commitment, task="ct8-task", attempt="ct8-attempt",
    )
    # Workflow hooks load the installed pack through its own private package.
    delivery_count = _count_delivery(monkeypatch, importlib.import_module("_h3_av_pack.shared.compose"))
    finished = entries.engine_table()["comfyui"].finish(job, [str(generated)])
    assert len(delivery_count) == 1
    assert len(finished) == 1
    candidate = Path(finished[0])
    composition = json.loads((job_dir / "h3/compose/composition-manifest.json").read_text())
    verification = json.loads((job_dir / "h3/verify.json").read_text())
    digest = hashlib.sha256(candidate.read_bytes()).hexdigest()
    assert composition["candidate"]["sha256"] == verification["candidate_sha256"] == digest
    assert composition["candidate"]["size"] == candidate.stat().st_size
    frame_bytes, audio_bytes = 64 * 32 * 3, 2000 * 2 * 2
    assert b"".join(compose._decoded_rgb(candidate, first=0, count=141, width=64, height=32)) == (
        generated_rgb[:51 * frame_bytes] + source_rgb[7 * frame_bytes:46 * frame_bytes]
        + generated_rgb[90 * frame_bytes:]
    )
    assert compose._decode_exact_pcm(candidate) == (
        generated_pcm[:51 * audio_bytes] + source_pcm[7 * audio_bytes:46 * audio_bytes]
        + generated_pcm[90 * audio_bytes:], 2,
    )
    print(f"real_finalize_delivery_comparisons={len(delivery_count)}; candidate_sha256={digest}")


@pytest.mark.parametrize("mutation", ["container", "pixels"])
def test_changed_candidate_is_compared_again(preserved, tmp_path, delivery_count, mutation):
    preparation, source, _rgb, _pcm = preserved
    composition = _compose(preserved, tmp_path)
    candidate = Path(composition["candidate"]["path"])
    if mutation == "container":
        # Alter only the muxer's tag. Size and mtime stay equal: neither is
        # allowed to stand in for the candidate's actual content digest.
        stat = candidate.stat()
        original = candidate.read_bytes()
        assert b"Lavf" in original
        candidate.write_bytes(original.replace(b"Lavf", b"CT08", 1))
        os.utime(candidate, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        assert candidate.stat().st_size == stat.st_size
        assert candidate.stat().st_mtime_ns == stat.st_mtime_ns
    else:
        changed = tmp_path / "changed.mkv"
        _bridge_media_fixture(changed, 6, 29)
        shutil.copyfile(changed, candidate)
    changed = copy.deepcopy(composition)
    changed["candidate"].update(sha256=hashlib.sha256(candidate.read_bytes()).hexdigest(),
                                size=candidate.stat().st_size)
    changed["coverage"]["candidate"] = compose._validate_candidate_coverage(
        preparation=preparation, candidate=candidate,
    )
    if mutation == "container":
        assert verify_candidate(preparation=preparation, composition=changed, source=source)["status"] == "verified"
    else:
        with pytest.raises(VerificationError, match="published (RGB|PCM) differs"):
            verify_candidate(preparation=preparation, composition=changed, source=source)
    assert len(delivery_count) == 2
    print(f"changed_candidate_delivery_comparisons={len(delivery_count)}")


def test_delivery_receipt_is_one_use_and_not_shared_between_jobs(preserved, tmp_path, delivery_count):
    preparation, source, _rgb, _pcm = preserved
    composition = _compose(preserved, tmp_path)
    verify_candidate(preparation=preparation, composition=composition, source=source)
    assert len(delivery_count) == 1
    verify_candidate(preparation=preparation, composition=composition, source=source)
    assert len(delivery_count) == 2
    next_composition = _compose(preserved, tmp_path)
    verify_candidate(preparation=preparation, composition=next_composition, source=source)
    assert len(delivery_count) == 3


def test_mutated_evidence_cannot_change_private_delivery_receipt(preserved, tmp_path, delivery_count):
    preparation, source, _rgb, _pcm = preserved
    composition = _compose(preserved, tmp_path)
    composition["preservation_evidence"]["exact_delivery"]["audio"]["samples"] -= 1
    with pytest.raises(VerificationError, match="exact delivery does not match"):
        verify_candidate(preparation=preparation, composition=composition, source=source)
    assert len(delivery_count) == 1


def test_changed_prepared_owner_is_still_refused(preserved, tmp_path):
    preparation, source, _rgb, _pcm = preserved
    composition = _compose(preserved, tmp_path)
    binding = preparation["occurrence_bindings"][0]
    asset = next(row for row in preparation["assets"]
                 if row["asset"] == binding.get("prepared_asset", binding["asset"]))
    with Path(asset["path"]).open("ab") as stream:
        stream.write(b"changed prepared owner")
    with pytest.raises(VerificationError, match="source does not match|prepared occurrence digest mismatch"):
        verify_candidate(preparation=preparation, composition=composition, source=source)


def test_generated_only_delivery_is_reused_once(tmp_path, delivery_count):
    from astrid.packs.h3_av.shared.generation import generation_timing

    preparation = prepare_request(normalize_request({
        "version": 2, "prompt": "Generate a small clip.", "duration": "6/24",
        "output": {"size": [64, 32]}, "media": [],
    }))
    generated = tmp_path / "generated.mkv"
    _bridge_media_fixture(generated, generation_timing(6 / 24)["raw_frames"], 11)
    composition = compose.compose_candidate(preparation=preparation, generated=generated,
                                             out_dir=tmp_path / "out")
    verification = verify_candidate(preparation=preparation, composition=composition)
    assert len(delivery_count) == 1
    evidence = verification["preservation"]["exact_delivery"]
    assert evidence["status"] == "decoded_delivery_claims_match"
    assert evidence["owner_bytes_compared"] is False
    assert evidence["video"]["decoded_rgb_bytes"] == 6 * 64 * 32 * 3
    assert evidence["audio"]["samples"] == 6 * 2000


def test_changed_permissions_are_compared_again(preserved, tmp_path, delivery_count):
    preparation, _source, _rgb, _pcm = preserved
    composition = _compose(preserved, tmp_path)
    changed = copy.deepcopy(preparation)
    changed["occurrence_bindings"][0].setdefault("prepared_offsets", {})["video"] = 1
    with pytest.raises(compose.CompositionError, match="published RGB differs"):
        compose._verify_occurrence_delivery(changed, Path(composition["candidate"]["path"]))
    assert len(delivery_count) == 2


def test_serialized_evidence_has_no_reuse_authority(preserved, tmp_path, delivery_count):
    from contextvars import Context

    preparation, source, _rgb, _pcm = preserved
    composition = json.loads(json.dumps(_compose(preserved, tmp_path)))
    result = Context().run(verify_candidate, preparation=preparation, composition=composition, source=source)
    assert result["status"] == "verified"
    assert len(delivery_count) == 2

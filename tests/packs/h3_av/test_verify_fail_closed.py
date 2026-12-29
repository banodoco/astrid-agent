from __future__ import annotations

import copy
import json
import subprocess
from pathlib import Path

import pytest

from astrid.packs.h3_av.shared.prepare import prepare_request
from astrid.packs.h3_av.shared import verify as verify_module
from astrid.packs.h3_av.shared.verify import VerificationError, verify_candidate
from astrid.packs.h3_av.shared.compose import _frames_digest, build_pass_receipt, compose_candidate, pass_receipt_rows

from astrid.packs.h3_av.shared.request import normalize_request
from astrid.packs.h3_av.shared.request_v2 import json_times

pytestmark = pytest.mark.ffmpeg


def _request(*, protected_all: bool = False):
    return normalize_request({
        "version": 2, "duration": 2, "prompt": "preserve the protected source",
        "media": [{"id": "source", "asset": "source", "role": "timeline", "modality": "video",
                   "at": {"frame": 0}, "range": [0, 2 if protected_all else 1],
                   "edit": [] if protected_all else [
                       {"stream": "video", "during": [1, 2], "mask": {"full_frame": True}},
                       {"stream": "audio", "during": [1, 2]}]}],
    })



def _av(path: Path, *, color: str, freq: int, seconds: int) -> None:
    subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i", f"color=c={color}:s=1024x576:r=24",
         "-f", "lavfi", "-i", f"sine=frequency={freq}:sample_rate=48000", "-t", str(seconds),
         "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", str(path)],
        check=True,
    )


def media_ownership(source: Path, candidate: Path) -> dict:
    """The ownership record of a candidate whose first second is the source's, computed from the media itself."""
    import hashlib
    frames = verify_module._decode_frames(source)
    delivered = verify_module._decode_frames(candidate)
    samples = verify_module._decode_samples(source, 2)
    rate = 48000
    return {"first_frame": 0, "frames": len(delivered),
            "video": [{"frames": [0, len(frames)], "owner": "source", "sha256": _frames_digest(frames)}],
            "audio": [{"samples": [0, rate], "owner": "source", "channels": 2,
                       "sha256": hashlib.sha256(samples[:rate * 4]).hexdigest()}]}


@pytest.fixture()
def partial(tmp_path: Path):
    source = tmp_path / "source.mp4"
    generated = tmp_path / "generated.mp4"
    _av(source, color="blue", freq=440, seconds=1)
    _av(generated, color="red", freq=880, seconds=2)
    preparation = prepare_request(_request(), asset_map={"source": str(source)})
    composition = compose_candidate(
        preparation=preparation, generated=generated, source=source, out_dir=tmp_path / "composition"
    )
    # Sanity: untampered evidence verifies.
    assert verify_candidate(preparation=preparation, composition=composition, source=source)["status"] == "verified"
    return preparation, composition, source


def _fail_probe(monkeypatch, mode: str, only: Path | None = None) -> None:
    real_run = subprocess.run

    def run(cmd, *args, **kwargs):
        if only is not None and str(only) not in [str(part) for part in cmd]:
            return real_run(cmd, *args, **kwargs)
        if mode == "exit":
            raise subprocess.CalledProcessError(1, cmd)
        if mode == "missing":
            raise FileNotFoundError("ffprobe")
        out = {
            "empty": "", "garbled": "{not json", "no_streams": '{"streams": []}',
            "no_media": '{"format": {}}', "bad_streams": '{"streams": [null]}',
            "empty_stream": '{"streams": [{}]}',
            "unknown_stream": '{"streams": [{"codec_type": "data", "codec_name": "bin_data"}]}',
            "missing_codec": '{"streams": [{"codec_type": "video"}]}',
        }[mode]
        return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="")

    monkeypatch.setattr(verify_module.subprocess, "run", run)


@pytest.mark.parametrize("mode", [
    "exit", "missing", "empty", "garbled", "no_streams", "no_media", "bad_streams",
    "empty_stream", "unknown_stream", "missing_codec",
])
def test_candidate_route_fails_closed_when_ffprobe_fails(partial, monkeypatch, mode: str) -> None:
    preparation, composition, source = partial
    _fail_probe(monkeypatch, mode)
    with pytest.raises(VerificationError, match="ffprobe"):
        verify_candidate(preparation=preparation, composition=composition, source=source)


def test_ffprobe_not_installed_fails_closed(partial, monkeypatch) -> None:
    preparation, composition, source = partial
    monkeypatch.setattr(verify_module.shutil, "which", lambda name: None)
    with pytest.raises(VerificationError, match="ffprobe"):
        verify_candidate(preparation=preparation, composition=composition, source=source)


def test_partial_preservation_route_fails_closed_when_source_probe_fails(partial, monkeypatch) -> None:
    preparation, composition, source = partial
    # Candidate probe succeeds, only the source probe breaks.
    _fail_probe(monkeypatch, "exit", only=source.resolve())
    with pytest.raises(VerificationError) as caught:
        verify_candidate(preparation=preparation, composition=composition, source=source)
    assert str(caught.value) == "source.mp4: exactly one audio stream is required"


def test_wholly_protected_route_fails_closed_when_ffprobe_fails(tmp_path: Path, monkeypatch) -> None:
    source = tmp_path / "source.mkv"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "color=c=blue:s=1024x576:r=24:d=2",
         "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=2",
         "-c:v", "ffv1", "-c:a", "pcm_s16le", str(source)], check=True, capture_output=True,
    )
    preparation = prepare_request(_request(protected_all=True), asset_map={"source": str(source)})
    composition = compose_candidate(
        preparation=preparation, generated=source, source=source, out_dir=tmp_path / "composition"
    )
    _fail_probe(monkeypatch, "exit")
    with pytest.raises(VerificationError, match="ffprobe"):
        verify_candidate(preparation=preparation, composition=composition, source=source)


@pytest.mark.parametrize("stream", ["video", "audio"])
def test_self_declared_witness_digest_is_rejected(partial, stream: str) -> None:
    preparation, composition, source = partial
    tampered = copy.deepcopy(composition)
    entry = tampered["preservation_evidence"]["protected_samples"][stream][0]
    entry["method"] = "custom-self-attested-v1"
    entry["witness_digest"] = "deadbeef"
    with pytest.raises(VerificationError, match="cannot be recomputed"):
        verify_candidate(preparation=preparation, composition=tampered, source=source)


def test_tampered_recomputable_witness_digest_is_rejected(partial) -> None:
    preparation, composition, source = partial
    tampered = copy.deepcopy(composition)
    entry = tampered["preservation_evidence"]["protected_samples"]["video"][0]
    entry["source_sha256"] = entry["candidate_sha256"] = "0" * 64
    entry["witness_digest"] = "0" * 64
    with pytest.raises(VerificationError, match="does not match candidate"):
        verify_candidate(preparation=preparation, composition=tampered, source=source)


@pytest.mark.parametrize("field", ["source_sha256", "candidate_sha256", "sample_count", "source_sample_count", "candidate_sample_count", "similarity"])
def test_forged_audio_witness_is_rejected(partial, field: str) -> None:
    preparation, composition, source = partial
    tampered = copy.deepcopy(composition)
    entry = tampered["preservation_evidence"]["protected_samples"]["audio"][0]
    if field.endswith("sha256"):
        entry[field] = "0" * 64
    elif field == "similarity":
        entry[field] = float(entry[field]) / 2
    else:
        entry[field] += 1
    with pytest.raises(VerificationError, match="witness does not match candidate"):
        verify_candidate(preparation=preparation, composition=tampered, source=source)


def test_forged_decoded_video_sample_count_is_rejected(partial) -> None:
    preparation, composition, source = partial
    tampered = copy.deepcopy(composition)
    tampered["preservation_evidence"]["protected_samples"]["video"][0]["sample_count"] += 1
    with pytest.raises(VerificationError, match="sample digest does not match candidate"):
        verify_candidate(preparation=preparation, composition=tampered, source=source)


@pytest.mark.parametrize("stream", ["video", "audio"])
def test_changed_mask_schedule_cannot_reuse_old_digest(partial, stream: str) -> None:
    preparation, composition, source = partial
    tampered = copy.deepcopy(preparation)
    tampered["mask_schedule"][stream]["protected_intervals"] = []
    tampered["mask_schedule"][stream]["generated_intervals"] = [[0, 2]]
    # The derived projection is reconstructed from the authenticated job.
    original = verify_candidate(preparation=preparation, composition=composition, source=source)
    reconstructed = verify_candidate(preparation=tampered, composition=composition, source=source)
    assert json.dumps(json_times(reconstructed), sort_keys=True).encode() == json.dumps(json_times(original), sort_keys=True).encode()

    # Both generation permissions and exact source ownership must remain sealed.
    for field in ("grants", "placed"):
        sealed_tamper = copy.deepcopy(preparation)
        row = next(row for row in sealed_tamper["job"][field] if row["stream"] == stream)
        row["interval"][1] -= 1
        with pytest.raises(VerificationError) as caught:
            verify_candidate(preparation=sealed_tamper, composition=composition, source=source)
        assert str(caught.value) == "resolved job or occurrence bindings digest mismatch"


def test_changed_nested_schedule_provenance_is_rejected(partial) -> None:
    preparation, composition, source = partial
    tampered = copy.deepcopy(composition)
    tampered["provenance"] = {
        "request_digest": preparation["request_digest"],
        "schedule_digest": "0" * 64,
    }
    with pytest.raises(VerificationError, match="mask schedule provenance"):
        verify_candidate(preparation=preparation, composition=tampered, source=source)


@pytest.mark.parametrize("field", ["sha256", "size", "coverage"])
def test_changed_candidate_evidence_is_rejected(partial, field: str) -> None:
    preparation, composition, source = partial
    tampered = copy.deepcopy(composition)
    if field == "coverage":
        tampered["coverage"]["candidate"]["video"]["frames"] += 1
    elif field == "size":
        tampered["candidate"][field] += 1
    else:
        tampered["candidate"][field] = "0" * 64
    with pytest.raises(VerificationError, match="candidate .*does not match"):
        verify_candidate(preparation=preparation, composition=tampered, source=source)


def test_changed_candidate_bytes_are_rejected(partial) -> None:
    preparation, composition, source = partial
    Path(composition["candidate"]["path"]).write_bytes(b"changed candidate")
    with pytest.raises(VerificationError, match="candidate digest"):
        verify_candidate(preparation=preparation, composition=composition, source=source)


@pytest.fixture()
def regional(tmp_path: Path):
    from PIL import Image

    source = tmp_path / "source.mp4"
    generated = tmp_path / "generated.mp4"
    mask = tmp_path / "region.png"
    _av(source, color="blue", freq=440, seconds=2)
    _av(generated, color="red", freq=880, seconds=2)
    image = Image.new("L", (1024, 576), 0)
    image.paste(255, (0, 0, 512, 576))
    image.save(mask)
    raw = {
        "version": 2, "duration": 2, "prompt": "preserve the protected source",
        "media": [{"id": "source", "asset": "source", "role": "timeline", "modality": "video",
                   "at": {"frame": 0}, "range": [0, 2],
                   "edit": [{"stream": "video", "during": [0, 2], "mask": {"asset": "region.png"}}]}],
    }
    preparation = prepare_request(normalize_request(raw), asset_map={"source": str(source), "region.png": str(mask)})
    composition = compose_candidate(
        preparation=preparation, generated=generated, source=source, out_dir=tmp_path / "composition"
    )
    assert verify_candidate(preparation=preparation, composition=composition, source=source)["status"] == "verified"
    return preparation, composition, source, mask


@pytest.mark.parametrize("field", ["during", "mask_asset", "mask_sha256", "mask_kind", "mask_frames", "video_segments"])
@pytest.mark.parametrize("mutation", ["missing", "changed"])
def test_missing_or_changed_mask_segment_provenance_is_rejected(regional, field: str, mutation: str) -> None:
    preparation, composition, source, _mask = regional
    tampered = copy.deepcopy(composition)
    if field == "video_segments":
        tampered["composition"][field] = [] if mutation == "missing" else [
            *tampered["composition"][field], *copy.deepcopy(tampered["composition"][field])
        ]
    elif mutation == "changed":
        segment = tampered["composition"]["video_segments"][0]
        segment[field] = {
            "during": [0, 1], "mask_asset": "another-mask.png", "mask_sha256": "0" * 64,
            "mask_kind": "video", "mask_frames": 2,
        }[field]
    else:
        del tampered["composition"]["video_segments"][0][field]
    with pytest.raises(VerificationError, match="mask provenance"):
        verify_candidate(preparation=preparation, composition=tampered, source=source)


def test_changed_mask_bytes_cannot_be_attested_by_changed_segment(regional) -> None:
    import hashlib
    from PIL import Image

    preparation, composition, source, mask = regional
    # Making the mask all white would otherwise vacuously protect no pixels.
    Image.new("L", (1024, 576), 255).save(mask)
    composition["composition"]["video_segments"][0]["mask_sha256"] = hashlib.sha256(mask.read_bytes()).hexdigest()
    with pytest.raises(VerificationError) as caught:
        verify_candidate(preparation=preparation, composition=composition, source=source)
    assert str(caught.value) == "grant source.edit[0] mask asset 'region.png' differs from its sealed digest"


def test_mask_size_must_match_preparation_asset_evidence(regional) -> None:
    preparation, composition, source, mask = regional
    tampered = copy.deepcopy(preparation)
    record = next(row for row in tampered["assets"] if row["asset"] == mask.name)
    record["size"] += 1
    with pytest.raises(VerificationError, match="mask provenance.*preparation asset"):
        verify_candidate(preparation=tampered, composition=composition, source=source)


@pytest.fixture()
def receipted(partial):
    preparation, composition, source = partial
    rows = pass_receipt_rows(
        [{"id": "pass-1", "init": None, "sampling": {"seed": 1, "steps": 4}}],
        source_sha256=composition["source"]["sha256"])
    ownership = media_ownership(source, Path(composition["candidate"]["path"]))
    composition = {**composition, "pass_receipt": build_pass_receipt(rows, ownership)}
    assert verify_candidate(preparation=preparation, composition=composition, source=source)["status"] == "verified"
    return preparation, composition, source


@pytest.mark.parametrize("mutation, message", [
    (lambda o: o.update(frames=o["frames"] - 1), "frame range the receipt declares"),
    (lambda o: o.update(frames=o["frames"] + 1), "frame range the receipt declares"),
    (lambda o: o["video"][0].update(sha256="0" * 64), "do not match the source digest"),
    (lambda o: o["video"][0].update(frames=[0, 23]), "do not match the source digest"),
    (lambda o: o["video"][0].update(frames=[0, 25]), "kept frame range is outside the final clip|not byte-identical"),
    (lambda o: o["audio"][0].update(sha256="0" * 64), "do not match the source digest"),
    (lambda o: o["audio"][0].update(samples=[0, 100000]), "outside the final clip|do not match the source digest"),
])
def test_ownership_not_reproduced_from_the_source_and_delivered_media_is_rejected(receipted, mutation, message) -> None:
    preparation, composition, source = receipted
    tampered = copy.deepcopy(composition)
    mutation(tampered["pass_receipt"]["ownership"])
    with pytest.raises(VerificationError, match=message):
        verify_candidate(preparation=preparation, composition=tampered, source=source)


def test_a_pass_receipt_needs_the_authoritative_source(receipted) -> None:
    preparation, composition, _source = receipted
    with pytest.raises(VerificationError, match="needs the authoritative source|source is required"):
        verify_candidate(preparation=preparation, composition=composition)

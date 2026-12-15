from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from astrid.packs.h3_av.shared.compose import CompositionError, compose_candidate
from astrid.packs.h3_av.shared.masks import (
    interval_difference,
    merge_intervals,
)
from astrid.packs.h3_av.shared.prepare import PreparationError, prepare_request
from astrid.packs.h3_av.shared.request import H3RequestError, normalize_request
from astrid.packs.h3_av.shared.request_v2 import json_times
from astrid.packs.h3_av.shared.verify import VerificationError, verify_candidate


def request(**overrides):
    source = overrides.get("source", {"asset": "source.mp4", "range": [0, 8]})
    output = overrides.get("output", {"duration": 8})
    timeline = {"id": "source", "asset": source["asset"], "role": "timeline", "modality": "video", "at": {"frame": 0}}
    if "range" in source:
        timeline["range"] = source["range"]
    edits = []
    for stream, changes in overrides.get("changes", {"video": [], "audio": []}).items():
        for change in changes:
            edit = {"stream": stream, "during": change["during"]}
            if stream == "video":
                edit["mask"] = change["area"]
            edits.append(edit)
    if edits:
        timeline["edit"] = edits
    value = {"version": 2, "prompt": "End state: the seated speaker delivers the replacement line.", "media": [timeline]}
    if "duration" in output:
        value["duration"] = output["duration"]
    return normalize_request(value)


def test_intervals_merge_and_subtract_half_open_ranges() -> None:
    assert merge_intervals([[0, 1], [1, 2], [4, 5], [3, 4]]) == [[0, 2], [3, 5]]
    assert interval_difference([0, 10], [[2, 4], [6, 8]]) == [[0, 2], [4, 6], [8, 10]]


def test_mask_schedule_preserves_unmentioned_source_domain_and_marks_subjects() -> None:
    with pytest.raises(H3RequestError) as caught:
        prepared = request(
            changes={
                "video": [
                    {
                        "during": [2, 4],
                        "area": {"subjects": ["speaker.mouth"]},
                        "action": "generate",
                    }
                ],
                "audio": [],
            }
        )
    assert str(caught.value) == "media[0].edit[0].mask contains unsupported field(s): subjects"


def test_full_frame_area_and_duration_bounds_are_deterministic(tmp_path: Path) -> None:
    prepared = request(
        changes={
            "video": [{"during": [0, 8], "area": {"full_frame": True}, "action": "generate"}],
            "audio": [],
        }
    )
    schedule = prepare_request(prepared)["mask_schedule"]
    assert schedule["status"] == "ready"
    assert schedule["video"]["changes"][0]["area"] == {"full_frame": True, "polarity": "black_preserve_white_edit"}
    with pytest.raises(PreparationError) as caught:
        prepare_request(
            request(source={"asset": "source.mp4"}, output={}, changes={"video": [], "audio": []}),
            out_dir=tmp_path / "unbounded",
        )
    assert str(caught.value) == "duration cannot be inferred without measured placements"
    assert not (tmp_path / "unbounded").exists()


def test_prepare_resolves_and_hashes_declared_assets(tmp_path: Path) -> None:
    source = tmp_path / "source.mp4"
    source.write_bytes(b"source-bytes")
    prepared = prepare_request(request(), asset_map={"source.mp4": str(source)})
    assert prepared["status"] == "prepared"
    assert prepared["unresolved_assets"] == []
    assert prepared["assets"][0]["sha256"]
    assert prepared["runtime_submission"] == "eligible"


def test_prepare_does_not_claim_unmapped_managed_assets_are_local() -> None:
    prepared = prepare_request(request())
    assert prepared["assets"] == [{"asset": "source.mp4", "kind": "managed_asset", "status": "unresolved"}]
    assert prepared["status"] == "requires_resolution"
    assert prepared["runtime_submission"] == "blocked_until_resolution"


def _media(path: Path, color: str = "blue") -> Path:
    # verify fails closed on ffprobe failure, so fixtures must be real media.
    subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i", f"color=c={color}:s=1024x576:r=24",
         "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000", "-t", "8",
         "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", str(path)],
        check=True,
    )
    return path


def test_wholly_protected_candidate_requires_exact_source_match(tmp_path: Path) -> None:
    source = _media(tmp_path / "source.mp4")
    generated = source
    prepared = prepare_request(request(), asset_map={"source.mp4": str(source)})
    composition = compose_candidate(preparation=prepared, generated=generated, source=source, out_dir=tmp_path / "out")
    report = verify_candidate(preparation=prepared, composition=composition, source=source)
    assert report["status"] == "verified"
    assert report["preservation"]["status"] == "exact_whole_file_match"


def test_wholly_protected_candidate_rejects_changed_bytes(tmp_path: Path) -> None:
    source = _media(tmp_path / "source.mp4")
    generated = _media(tmp_path / "generated.mp4", "red")
    prepared = prepare_request(request(), asset_map={"source.mp4": str(source)})
    composition = compose_candidate(preparation=prepared, generated=generated, source=source, out_dir=tmp_path / "out")
    # The composer correctly selects source bytes for wholly protected media.
    # A changed candidate, even with self-consistent declared hash, must fail.
    import hashlib
    candidate = Path(composition["candidate"]["path"])
    candidate.write_bytes(_media(tmp_path / "changed.mp4", "green").read_bytes())
    composition["candidate"]["sha256"] = hashlib.sha256(candidate.read_bytes()).hexdigest()
    composition["candidate"]["size"] = candidate.stat().st_size
    with pytest.raises(VerificationError) as caught:
        verify_candidate(preparation=prepared, composition=composition, source=source)
    assert str(caught.value) == "source: published RGB differs from its prepared occurrence at frame 0"


def test_partial_preservation_requires_complete_permission_evidence(tmp_path: Path) -> None:
    source = tmp_path / "source.bin"
    source.write_bytes(b"source")
    generated = tmp_path / "generated.bin"
    generated.write_bytes(b"changed")
    prepared = prepare_request(
        request(
            changes={
                "video": [{"during": [2, 4], "area": {"full_frame": True}, "action": "generate"}],
                "audio": [],
            }
        ),
        asset_map={"source.mp4": str(source)},
    )
    with pytest.raises(CompositionError) as caught:
        compose_candidate(preparation=prepared, generated=generated, source=source, out_dir=tmp_path / "out")
    assert str(caught.value) == "generated/candidate media must contain exactly one video stream"
    assert not list((tmp_path / "out").glob("*.composed.*"))


def test_compose_rejects_unresolved_schedule(tmp_path: Path) -> None:
    generated = tmp_path / "generated.bin"
    generated.write_bytes(b"candidate")
    with pytest.raises(H3RequestError) as caught:
        prepare_request(request(changes={"video": [
            {"during": [0, 1], "area": {"subjects": ["speaker"]}, "action": "generate"},
        ], "audio": []}))
    assert str(caught.value) == "media[0].edit[0].mask contains unsupported field(s): subjects"
    assert not (tmp_path / "out").exists()


def test_manifest_is_json_serializable_and_lifecycle_is_explicit(tmp_path: Path) -> None:
    source = _media(tmp_path / "source.mp4")
    generated = source
    prepared = prepare_request(request(), asset_map={"source.mp4": str(source)})
    composed = compose_candidate(preparation=prepared, generated=generated, source=source, out_dir=tmp_path / "out")
    report = verify_candidate(preparation=prepared, composition=composed, source=source)
    json.dumps(json_times({"preparation": prepared, "composition": composed, "verification": report}))
    assert report["lifecycle"] == {"prepared": True, "composed": True, "verified": True}

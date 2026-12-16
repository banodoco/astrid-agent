"""SIZE-1: 1024x576 is the default prefix canvas, not the supported size range.

Pins the published rows, the request identity and the refusals as they stand,
and the wording that tells the two apart. Nothing here moves a limit or digest.
"""
from __future__ import annotations

import copy
import hashlib
import json
import sys
from pathlib import Path

import pytest

from astrid.packs.h3_av.shared import prepare
from astrid.packs.h3_av.shared.contributions import assemble_snapshot
from astrid.packs.h3_av.shared.generation import DEFAULT_SIZE, LIMITS, describe_capabilities
from astrid.packs.h3_av.shared.request import H3RequestError, normalize_request

PACK = Path(__file__).resolve().parents[3] / "astrid/packs/h3_av"
SIZE_MESSAGE = "output.size width and height must each be 32–16384 inclusive and divisible by 32"


def _source_free(output=None):
    request = {"version": 2, "prompt": "A scene", "duration": 5, "media": [], "settings": {}}
    if output is not None:
        request["output"] = output
    return request


def _prefix(output=None):
    request = _source_free(output)
    request["media"] = [{"asset": "prefix.mkv", "role": "timeline", "modality": "video",
                         "at": {"frame": 0}, "range": [0, 2]}]
    return request


def test_published_rows_and_snapshot_digest_are_unchanged(monkeypatch, capsys):
    from astrid.core.generation import cli, entries

    public = entries.describe_entry("h3")["capabilities"]
    hook_generation = sys.modules["_h3_av_pack.shared.generation"]
    original = hook_generation.describe_capabilities
    seen = []

    def recording(snapshot=None):
        seen.append(snapshot.digest)
        return original(snapshot)

    monkeypatch.setattr(hook_generation, "describe_capabilities", recording)
    assert cli.main(["describe", "--entry", "h3", "--json"]) == 0
    published = json.loads(capsys.readouterr().out)["capabilities"]
    assert entries.describe_entry("h3")["capabilities"] == public
    assert published == public

    canvas = published["place"]["limits"]["continuation_canvas"]
    assert canvas == {"value": [1024, 576], "source_kind": "astrid_rule", "source_ref": "Plan 64 SR-3"}
    assert canvas["value"] == list(DEFAULT_SIZE)
    dimension = published["settings"]["limits"]["canvas_dimension"]
    assert set(dimension) == {"value", "source_kind", "source_ref"}
    assert dimension["value"] == {"min": 32, "max": 16384, "multiple": 32}
    assert dimension["source_kind"] == "node_schema"

    snapshot = assemble_snapshot(LIMITS)
    assert seen and set(seen) == {snapshot.digest}
    encoded = json.dumps(snapshot.as_dict(), sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    assert hashlib.sha256(encoded).hexdigest() == snapshot.digest
    assert assemble_snapshot(copy.deepcopy(LIMITS)).digest == snapshot.digest
    assert snapshot.as_dict()["capabilities"]["place"]["limits"]["continuation_canvas"] == canvas
    assert snapshot.as_dict()["capabilities"]["settings"]["limits"]["canvas_dimension"] == dimension
    assert describe_capabilities(snapshot) == published


def test_prefix_canvas_default_and_nondefault_identity():
    from astrid.packs.h3_av.shared.request_v2 import has_preserved_video_prefix

    implicit = normalize_request(_prefix())
    explicit = normalize_request(_prefix({"size": list(DEFAULT_SIZE)}))
    wider = normalize_request(_prefix({"size": [1056, 576]}))
    smaller = normalize_request(_prefix({"size": [512, 288]}))
    for request in (implicit, explicit, wider, smaller):
        assert has_preserved_video_prefix(request.value["media"], request.value["duration"])
    assert implicit.value["canvas"] == {"width": 1024, "height": 576}
    assert implicit.value == explicit.value
    assert implicit.digest == explicit.digest
    assert wider.value["canvas"] == {"width": 1056, "height": 576}
    assert smaller.value["canvas"] == {"width": 512, "height": 288}
    assert len({implicit.digest, wider.digest, smaller.digest}) == 3


def test_legacy_persisted_request_still_refuses_nondefault_override():
    from astrid.packs.h3_av.shared.request_v2 import read_prepared_request

    normalized = normalize_request(_source_free())
    legacy = dict(normalized.value)
    del legacy["canvas"]
    restored = read_prepared_request(legacy, normalized.digest, require_normalized_v2=True)
    for width, height in ((1056, 576), (512, 288)):
        with pytest.raises(prepare.PreparationError) as exc:
            prepare.prepare_request(restored, width=width, height=height)
        assert str(exc.value) == "width and height compatibility inputs cannot override the normalized request canvas"
    prepared = prepare.prepare_request(restored, width=DEFAULT_SIZE[0], height=DEFAULT_SIZE[1])
    assert prepared["request_digest"] == normalized.digest
    assert (prepared["media"]["width"], prepared["media"]["height"]) == DEFAULT_SIZE


@pytest.mark.parametrize("width", [0, 16416, 1057])
def test_size_refusal_strings_are_unchanged(width):
    for build in (_source_free, _prefix):
        with pytest.raises(H3RequestError) as exc:
            normalize_request(build({"size": [width, 576]}))
        assert str(exc.value) == SIZE_MESSAGE
    with pytest.raises(prepare.PreparationError) as exc:
        prepare.prepare_request(normalize_request(_source_free()), width=width, height=576)
    assert str(exc.value) == f"width and height 32–16384, multiples of 32: received {width}x576"


def test_timeline_image_frame_boundaries_are_unchanged():
    from astrid.packs.h3_av.shared.request_v2 import timeline_image_limit_error

    row = LIMITS["place"]["limits"]["timeline_image_frame"]
    assert row["value"] == {"min": 0, "max_exclusive": "delivered_frame_count"}
    request = _source_free()
    frames = int(request["duration"] * 24)
    request["media"] = [{"asset": "still.png", "role": "timeline", "modality": "image", "at": {"frame": 0}}]
    for frame in (0, 1, frames - 1):
        request["media"][0]["at"]["frame"] = frame
        assert timeline_image_limit_error(normalize_request(request).value) is None
    for frame in (frames, frames + 1, -frames - 1):
        request["media"][0]["at"]["frame"] = frame
        assert timeline_image_limit_error(normalize_request(request).value)


def test_wording_separates_default_canvas_from_range():
    import yaml

    manifest = yaml.safe_load((PACK / "extensions/vibecomfy.workflows/h3.yaml").read_text(encoding="utf-8"))
    inputs = {port["name"]: port.get("description", "") for port in manifest["entries"][0]["inputs"]}
    request = inputs["request"]
    assert "default 1024x576" in request and "prefix continuation" in request
    assert "32–16384 in multiples of 32" in request and "not a hard limit" in request
    assert "Continuation uses 1024x576" not in request
    assert "default 1024x576" in inputs["video_ref"] and "plain inputs cannot set output.size" in inputs["video_ref"]

    profile_text = (PACK / "profiles/native-v2.yaml").read_text(encoding="utf-8")
    assert yaml.safe_load(profile_text)["resolution"] == "1024x576"
    profile = " ".join(line.lstrip("# ") for line in profile_text.splitlines() if line.startswith("#"))
    assert "not a hard limit" in profile and "32–16384" in profile and "multiple of 32" in profile
    assert "Continuation uses the default." not in profile

    def prose(relative):
        return " ".join((PACK / relative).read_text(encoding="utf-8").split())

    reference = prose("docs/reference.md")
    assert "the canvas is the default 1024×576; it is a default, not a hard limit" in reference
    assert "multiples of 32 from 32 through 16384 (32–16384)" in reference
    assert "do not establish inference quality" in reference
    shots = prose("docs/retake/shots/shot-types.md")
    assert "| Default canvas | 1024×576 when `output.size` is omitted" in shots
    assert "not a hard limit (each side 32–16384 in multiples of 32)" in shots
    assert "| Continuation size | 1024×576 |" not in shots
    voice = prose("docs/retake/voice/SKILL.md")
    assert "(each side 32–16384 in multiples of 32)" in voice
    assert "the default 1024×576 (a default, not a hard limit)" in voice
    assert "limited to 1024×576" not in voice and "any multiples of 32 work" not in voice

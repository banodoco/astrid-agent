"""Dials' independent metadata and refusal tests (no runtime, GPU or downloads)."""
import hashlib
import json
from pathlib import Path

import pytest

from astrid.core.extensions.model import parse_contribution, parse_point
from astrid.packs.dials.admission import (
    admit_make,
    admit_rack,
    class_collisions,
    rack_owner_refusal,
    rack_rule_refusal,
    read_dial_info,
)
from astrid.packs.h3_av.shared.contributions import ProviderContribution, assemble_snapshot
from astrid.packs.h3_av.shared.generation import describe_intent_index

ROOT = Path(__file__).resolve().parents[3]
PACK = ROOT / "astrid/packs/dials"


def _metadata(name):
    return json.loads((PACK / "data" / name).read_text())


def _provider(name, admit=None):
    point = parse_point(ROOT / "astrid/packs/h3_av/extensions/points/provider.yaml", owner="h3_av")
    path = PACK / "extensions/h3_av.provider" / f"{name}.yaml"
    record = parse_contribution(path, pack="dials", pack_root=PACK, scope="installed",
                                point=point, text=path.read_text())
    return ProviderContribution(record.id, record.api,
                                {"pack": record.pack, "version": record.version, "digest": record.digest},
                                record.fields, admit)


def test_pinned_library_and_manifest_intent():
    library = _metadata("library.json")
    source = _metadata("source-contract.json")
    assert library["commit"] == source["commit"] == "a0a8a8f6ebe3f2b78904a6a106501f1bfdcb3a0c"
    assert len(library["assets"]) == 10
    provider = _provider("library")
    declared = {p["asset"]: (p["sha256"], p["license"]) for p in provider.fields["data_points"]}
    assert declared == {a["asset"]: (a["sha256"], a["license"]) for a in library["assets"].values()}
    for asset in library["assets"].values():
        assert library["commit"] in asset["asset"]
        assert asset["dial_info_present"] is False
        for side in ("neg", "pos"):
            assert asset["dial_info"][side] == {"useful": None, "overcook": None}
    base = assemble_snapshot({})
    snapshot = assemble_snapshot({}, [provider])
    assert snapshot.document["selected"] == base.document["selected"]
    assert snapshot.document["node_requirements"] == base.document["node_requirements"]
    assert snapshot.document["cost"] == base.document["cost"]
    assert snapshot.capabilities == base.capabilities
    index = describe_intent_index(snapshot)
    assert index[0]["contributions"][0]["id"] == "dials.library"
    assert "useful and overcook strengths" in index[0]["contributions"][0]["gives_up"]


def _asset(info=None):
    header = {"diffusion_model.token_refiner.dials_shift": {
        "dtype": "BF16", "shape": [5376], "data_offsets": [0, 10752]}}
    if info is not None:
        header["__metadata__"] = {"dial_info": json.dumps(info)}
    encoded = json.dumps(header).encode()
    return len(encoded).to_bytes(8, "little") + encoded + bytes(10752)


def test_metadata_reader_keeps_real_strengths_and_unknowns():
    legacy = _asset()
    assert read_dial_info(legacy, hashlib.sha256(legacy).hexdigest())["pos"]["useful"] is None
    explicit = _asset({"version": 2, "description": "Fixture", "negative": "still", "positive": "moving",
                       "pos": {"useful": 1.25, "overcook": 2.5}, "neg": {"useful": 0.75},
                       "evidence": "creator", "kind": "motion"})
    info = read_dial_info(explicit, hashlib.sha256(explicit).hexdigest())
    assert info["pos"] == {"useful": 1.25, "overcook": 2.5}
    assert info["neg"] == {"useful": 0.75, "overcook": None}
    assert (info["negative"], info["positive"], info["evidence"], info["kind"]) == (
        "still", "moving", "creator", "motion")
    with pytest.raises(ValueError, match="SHA256"):
        read_dial_info(explicit, "0" * 64)
    invalid = _asset({"version": 2, "pos": {"useful": 2, "overcook": 1}})
    with pytest.raises(ValueError, match="overcook"):
        read_dial_info(invalid, hashlib.sha256(invalid).hexdigest())


@pytest.mark.parametrize("mode", ["prompts", "pictures", "videos"])
def test_make_refuses_before_claim(mode):
    provider = _provider("make_dial", admit_make)
    with pytest.raises(ValueError, match="managed asset action"):
        assemble_snapshot({}, [provider], selected=[provider.id],
                          job_facts={"parameters": {provider.id: {"mode": mode}}})


def _row(**extra):
    return {"dial": "dials.motion", "strength": 1, **extra}


def test_rack_refuses_without_managed_binding():
    provider = _provider("rack", admit_rack)
    with pytest.raises(ValueError, match="data-point-to-worker binding"):
        assemble_snapshot({}, [provider], selected=[provider.id],
                          job_facts={"parameters": {provider.id: {"rows": [_row()]}}})
    with pytest.raises(ValueError, match="per-branch"):
        assemble_snapshot({}, [provider], selected=[provider.id], job_facts={
            "parameters": {provider.id: {"scope": "left", "rows": [_row()]}}})
    with pytest.raises(ValueError, match="job parameters"):
        assemble_snapshot({}, [provider], selected=[provider.id], job_facts={
            "parameters": {provider.id: {"rows": [_row(dial="dials/motion.safetensors")]}}})


def test_clock_and_mode_source_refusals():
    time = {"type": "keys", "points": [[0, 0], [1, 1]]}
    assert "self-arranging loops" in rack_rule_refusal([_row(time=time)], loop_owns_arrangement=True)
    assert "Hold rows and time" in rack_rule_refusal([_row(time=time), _row(hold=True)])
    assert "Hold rows and step" in rack_rule_refusal([_row(envelope="early"), _row(hold=True)])
    assert "cannot also" in rack_rule_refusal([_row(time=time, blocks=[1])])
    assert "pre-refiner" in rack_rule_refusal([_row(envelope="early")], modes={"dials.motion": "pre"})
    assert "block count" in rack_rule_refusal([_row(blocks=[1])], block_count=2)
    assert "curve_audio" in rack_rule_refusal([_row(time={"type": "audio"})])
    assert rack_rule_refusal([_row(time=time, on=False), _row(hold=True)]) is None


def test_node_class_collision_ownership_is_not_standalone_receipt():
    source = _metadata("source-contract.json")
    rack_classes = source["rack_classes"]
    other = {"ComfyUI-MAINodes": ["MAIDialRack", "OtherNode"], "unrelated": ["Nothing"]}
    assert class_collisions(source["classes"], other) == {"ComfyUI-MAINodes": ["MAIDialRack"]}
    assert "MAINodes" in rack_owner_refusal(rack_classes, other, ["ComfyUI-Dials"])
    assert rack_owner_refusal(rack_classes, other, ["ComfyUI-MAINodes"]) is None
    assert "other" in rack_owner_refusal(rack_classes, {"other": ["MAIDialRack"]}, ["other"])
    assert source["measurement"].startswith("unmeasured")
    assert source["routes"]["served_on_worker"] is False

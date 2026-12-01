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
    dial_intent,
    rack_owner_refusal,
    rack_rule_refusal,
    read_dial_info,
)
from astrid.packs.h3_av.shared.contributions import ProviderContribution, assemble_snapshot
from astrid.packs.h3_av.shared.generation import describe_intent_index
from tests.core.extensions.test_installed_provider_host import installed_provider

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


@pytest.mark.parametrize("row,reason", [
    (_row(envelope={"type": "manual", "points": [[0.5, 1], [0.2, 0]]}), "increasing progress"),
    (_row(envelope={"type": "manual", "points": [[-0.1, 1], [1, 0]]}), "progress keys"),
    (_row(envelope={"type": "early", "smooth": 1.5}), "smoothing"),
    (_row(time={"type": "keys", "points": [[0, 1], [0, 2]]}), "increasing keys"),
    (_row(time={"type": "keys", "points": [[0, 1]], "steps": 0}), "positive integer"),
    (_row(time={"type": "keys", "points": [[0, 1]], "unit": "blocks"}), "normalized units"),
    (_row(time={"type": "audio", "feature": "unknown"}), "unknown audio curve"),
    (_row(time={"type": "audio", "threshold": 1}), "invalid audio curve threshold"),
])
def test_malformed_clock_rows_have_pinned_source_refusals(row, reason):
    assert reason in rack_rule_refusal([row], audio_bound=True)


def test_dial_intent_uses_only_exact_header_values():
    legacy = _asset()
    unknown = dial_intent(legacy, hashlib.sha256(legacy).hexdigest())
    assert "useful=unknown; overcook=unknown" in unknown["choose_when"]
    assert "Evidence: unknown" in unknown["gives_up"]
    with pytest.raises(ValueError, match="SHA256"):
        dial_intent(legacy, "0" * 64)


def _content_pack(candidate):
    """Author a synthetic content-only witness, never an upstream Dials asset."""
    import yaml

    # Valid safetensors-shaped test-only bytes with an invented ZERO tensor,
    # whose metadata values are solely a fixture, not real dial calibration.
    info = {"version": 2, "description": "Synthetic motion fixture",
            "negative": "still", "positive": "moving", "kind": "motion",
            "evidence": "creator", "neg": {"useful": 0.75, "overcook": 1.5},
            "pos": {"useful": 1.25, "overcook": 2.5}}
    blob = _asset(info)
    size = int.from_bytes(blob[:8], "little")
    padded = ((size + 7) // 8) * 8
    blob = padded.to_bytes(8, "little") + blob[8:8 + size].ljust(padded, b" ") + blob[8 + size:]
    digest = hashlib.sha256(blob).hexdigest()
    asset = "data/fixture.safetensors"
    path = candidate / asset
    path.parent.mkdir(parents=True)
    path.write_bytes(blob)
    extension = "extensions/h3_av.provider/dial.yaml"
    manifest = yaml.safe_load((PACK / "extensions/h3_av.provider/library.yaml").read_text())
    manifest.update(
        summary="Synthetic dial-only data point, test metadata only.",
        data_points=[{"asset": asset, "sha256": digest, "license": "CC0-1.0 (synthetic test fixture)"}],
        intent=dial_intent(blob, digest), templates=["dials_content_fixture.example"],
        skill_section="docs/SKILL.md#fixture",
    )
    extension_path = candidate / extension
    extension_path.parent.mkdir(parents=True)
    extension_path.write_text(json.dumps(manifest, indent=2))
    (candidate / "docs").mkdir()
    (candidate / "docs/SKILL.md").write_text("# Synthetic content witness\n\n## Fixture\nTest-only metadata.\n")
    (candidate / "templates").mkdir()
    (candidate / "templates/example.json").write_text(json.dumps({"dial": "dials_content_fixture.dial"}))
    from astrid.pack_api import VERSION
    (candidate / "pack.yaml").write_text(json.dumps({
        "schema_version": 3, "id": "dials_content_fixture", "name": "Synthetic dial-only witness",
        "version": "0.1.0", "pack_api": f"{VERSION[0]}.{VERSION[1]}",
        "description": "Local CPU fixture; no node, action or upstream asset.",
        "dependencies": {"packs": ["h3_av"]},
        "documentation": {"kind": "skill", "path": "docs/SKILL.md"},
        "resources": [
            {"kind": "asset", "path": asset},
            {"kind": "extension", "path": extension},
            {"kind": "template", "path": "templates/example.json"},
        ],
    }))
    return manifest, asset, blob


def _intent_items(description):
    return {item["id"]: item for group in description["intent_index"] for item in group["contributions"]}


def test_group_installed_content_point_reaches_real_public_intent_and_removes(
        installed_provider, tmp_path, monkeypatch):
    """P1-B joined-tree witness: no injected EngineFacts, no runtime or nodes."""
    from astrid.core.extensions.registry import ExtensionRegistry
    from astrid.core.generation.engine_facts import comfyui_facts
    from astrid.core.generation.entries import describe_entry
    from astrid.core.pack.identity import pack_digest, read_pin
    from astrid.core.pack.transaction import install_group, read_group
    from astrid.packs.h3_av.shared.contributions import host_provider_inputs, thaw
    from astrid.packs.h3_av.shared.generation import LIMITS
    from tests.core.pack.test_transaction import Repository, accepted_refresh, install

    monkeypatch.delenv("ASTRID_PACKS_PATH", raising=False)
    identifier = "dials_content_fixture.dial"
    retained_id = "fixture.palette"
    collection = installed_provider.collection
    before = describe_entry("h3", mode="i2v", intent=True)
    before_facts = comfyui_facts(ExtensionRegistry().load())
    assert retained_id in before_facts.extension_metadata
    assert identifier not in _intent_items(before)
    assert "dials.library" not in before_facts.extension_metadata  # built-in draft is not admitted
    before_inputs = host_provider_inputs(before_facts)
    baseline = assemble_snapshot(LIMITS, before_inputs.contributions,
                                 admitted_actions=before_inputs.admitted_actions)
    repo = Repository(tmp_path / "dial-content-repository")
    candidate = repo.work / "packs/dials_content_fixture"
    manifest, relative_asset, blob = _content_pack(candidate)
    repo.publish()
    expected = pack_digest(candidate)
    consent = []
    result = install(
        repo, collection, packs={"dials_content_fixture": "packs/dials_content_fixture"},
        expected_digests={"dials_content_fixture": expected}, refresh=accepted_refresh,
        consent=lambda preview: consent.append(preview) or True,
    )
    assert consent
    root = result.paths["dials_content_fixture"]
    assert read_pin(root / "PIN")["commit"] == repo.commit
    assert pack_digest(root) == expected
    assert (root / relative_asset).read_bytes() == blob
    group = read_group(collection)
    assert group.paths["dials_content_fixture"] == root
    registry = ExtensionRegistry().load()
    record = registry.resolve("h3_av.provider", identifier)
    assert record.path == root / "extensions/h3_av.provider/dial.yaml"
    after_facts = comfyui_facts(registry)
    paired = after_facts.extension_metadata[identifier]
    assert paired["digest"] == record.digest
    assert paired["point"] == "h3_av.provider"
    assert thaw(paired["fields"]["data_points"]) == manifest["data_points"]
    assert after_facts.extension_facts[identifier]["action_ids"] == ()
    assert after_facts.extension_facts[identifier]["group_identity"]["sourceDigest"] == expected
    with pytest.raises(TypeError):
        paired["fields"]["data_points"][0]["sha256"] = "0" * 64
    inputs = host_provider_inputs(after_facts)
    assert inputs.selected == inputs.used_kinds == inputs.available_requirements == ()
    assert inputs.parameters == {}
    installed_snapshot = assemble_snapshot(LIMITS, inputs.contributions, admitted_actions=inputs.admitted_actions)
    assert installed_snapshot.document["selected"] == baseline.document["selected"]
    assert installed_snapshot.document["node_requirements"] == baseline.document["node_requirements"]
    assert installed_snapshot.document["cost"] == baseline.document["cost"]

    projected = describe_entry("h3", mode="i2v", intent=True)
    item = _intent_items(projected)[identifier]
    assert item["choose_when"] == manifest["intent"]["choose_when"]
    assert item["gives_up"] == manifest["intent"]["gives_up"]
    assert "useful=0.75; overcook=1.5" in item["choose_when"]
    assert "useful=1.25; overcook=2.5" in item["choose_when"]
    assert item["provenance"]["digest"] == record.digest
    assert projected["capabilities"] == before["capabilities"]
    assert _intent_items(projected)[retained_id] == _intent_items(before)[retained_id]

    # Tampering with the committed asset must invalidate paired host facts,
    # even when the YAML contribution itself has not changed.
    (root / relative_asset).write_bytes(blob + b"changed")
    damaged = comfyui_facts(registry)
    assert identifier not in damaged.extension_facts
    assert identifier not in damaged.extension_metadata
    assert paired["digest"] == record.digest  # immutable previous observation
    (root / relative_asset).write_bytes(blob)
    assert pack_digest(root) == expected
    assert identifier in comfyui_facts(ExtensionRegistry().load()).extension_metadata

    install_group(source="", packs={}, packs_root=collection, python_packages={},
                  remove=("dials_content_fixture",), refresh=accepted_refresh)
    remaining = read_group(collection)
    assert "dials_content_fixture" not in remaining.paths
    assert remaining.paths["fixture"] == installed_provider.root
    assert pack_digest(installed_provider.root) == installed_provider.digest
    assert describe_entry("h3", mode="i2v", intent=True) == before
    removed = comfyui_facts(ExtensionRegistry().load())
    assert identifier not in removed.extension_facts
    assert identifier not in removed.extension_metadata
    assert retained_id in removed.extension_facts

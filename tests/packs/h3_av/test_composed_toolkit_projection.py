"""CS-9: actual installed toolkit metadata crosses the accepted P1-B host seam.

These are ordinary group/registry/public-description/native-build calls. They
do not select an external lowering, invent an NKD action, or seed worker state.
The original pre-P1-B diagnostic remains historical evidence, not an oracle.
"""
from __future__ import annotations

import hashlib
import json

import pytest

from astrid.core.extensions import registry as registry_module
from astrid.core.generation import entries
from astrid.core.generation.engine_facts import comfyui_facts
from astrid.core.pack.identity import pack_digest, read_pin
from astrid.core.pack.transaction import read_group
from astrid.packs.h3_av.shared.contributions import host_provider_inputs, thaw
from tests.core.pack.test_transaction import tree_snapshot
from tests.packs.h3_av import test_composed_toolkits as toolkits
from tests.packs.h3_av.test_composed_toolkit_workers import _compile_recipe
from tests.packs.h3_av.test_provider_snapshot_integration import _image

toolkit_case = toolkits.toolkit_case
PROVIDER_IDS = {f"{toolkits.NKD}.nkd", *(f"{pack}.recipe" for pack in toolkits.TOOLKITS)}


def _projection_receipt(case, registry=None):
    """Capture real identities and paired host values without replacing either."""
    group = read_group(case.root)
    facts = comfyui_facts(registry)
    inputs = host_provider_inputs(facts)
    return {
        "group": {
            "transaction_id": group.transaction_id,
            "revision": group.revision,
            "packs": {
                pack: {
                    "pin": read_pin(path / "PIN"),
                    "pack_digest": pack_digest(path),
                    "definitions_sha256": hashlib.sha256(
                        (path / ".build/definitions.json").read_bytes()).hexdigest(),
                    "admission": group.admissions[pack],
                }
                for pack, path in sorted(group.paths.items())
            },
        },
        "extension_facts": thaw(facts.extension_facts),
        "extension_metadata": thaw(facts.extension_metadata),
        "host_provider_inputs": {
            "contributions": [
                {"id": row.id, "api": row.api, "provenance": thaw(row.provenance),
                 "fields": thaw(row.fields), "has_admit_callable": row.admit is not None}
                for row in inputs.contributions
            ],
            "selected": list(inputs.selected),
            "used_kinds": list(inputs.used_kinds),
            "available_requirements": list(inputs.available_requirements),
            "admitted_actions": list(inputs.admitted_actions),
        },
    }


def _public_intent():
    description = entries.describe_entry("h3", mode="i2v", intent=True)
    return [row for group in description["intent_index"] for row in group["contributions"]]


def test_installed_toolkits_reach_real_host_projection(toolkit_case, monkeypatch):
    case = toolkit_case
    toolkits._install(case)
    before = tree_snapshot(case.root)
    registry = toolkits._registry()
    with monkeypatch.context() as guarded:
        guarded.setattr(registry_module, "_import_ref", toolkits._no_import)
        receipt = _projection_receipt(case)
    assert set(receipt["group"]["packs"]) == {toolkits.NKD, *toolkits.TOOLKITS}
    assert set(receipt["extension_facts"]) == set(receipt["extension_metadata"]) == PROVIDER_IDS
    host = receipt["host_provider_inputs"]
    assert {row["id"] for row in host["contributions"]} == PROVIDER_IDS
    assert len(host["contributions"]) == len(PROVIDER_IDS)
    assert host["selected"] == host["used_kinds"] == host["available_requirements"] == host["admitted_actions"] == []
    for row in host["contributions"]:
        contribution = registry.resolve(toolkits.POINT, row["id"])
        admission = receipt["group"]["packs"][contribution.pack]["admission"]
        assert receipt["extension_facts"][row["id"]] == {
            "pack_id": contribution.pack,
            "group_identity": {key: admission[key] for key in (
                "sourceDigest", "definitionsDigest", "committedRevision")},
            "action_ids": [],
        }
        assert receipt["extension_metadata"][row["id"]] == {
            "point": toolkits.POINT, "api": contribution.api,
            "version": contribution.version, "digest": contribution.digest,
            "fields": thaw(contribution.fields),
        }
        assert row["provenance"] == {
            "pack": contribution.pack, "version": contribution.version,
            "digest": contribution.digest,
        }
        assert row["api"] == contribution.api and row["fields"] == thaw(contribution.fields)
        assert row["has_admit_callable"] is False

    public = [row for row in _public_intent() if row["id"] in PROVIDER_IDS]
    assert {row["id"] for row in public} == PROVIDER_IDS and len(public) == len(PROVIDER_IDS)
    for row in public:
        metadata = receipt["extension_metadata"][row["id"]]
        fields = metadata["fields"]
        assert row["provenance"] == next(
            provider["provenance"] for provider in host["contributions"] if provider["id"] == row["id"])
        assert row["templates"] == fields["templates"]
        assert row["skill_section"] == fields["skill_section"]
        assert row["choose_when"] == fields["intent"]["choose_when"]
        assert row["gives_up"] == fields["intent"]["gives_up"]
        assert row["capabilities"] == row["actions"] == []
    assert tree_snapshot(case.root) == before
    assert toolkits._installed_identity(case.root, toolkits.NKD) == case.nkd_receipt


def test_real_projection_tracks_disable_and_reenable(toolkit_case):
    case = toolkit_case
    toolkits._install(case)
    registry = toolkits._registry()
    original = comfyui_facts(registry)
    before = tree_snapshot(case.root)
    disabled = f"{toolkits.TOOLKITS[0]}.recipe"
    config = case.project / ".astrid/config.toml"
    config.parent.mkdir()
    config.write_text(f'[extensions]\ndisable = ["{disabled}"]\n')
    current = comfyui_facts(registry)
    assert set(current.extension_facts) == set(current.extension_metadata) == PROVIDER_IDS - {disabled}
    assert {row.id for row in host_provider_inputs(current).contributions} == PROVIDER_IDS - {disabled}
    assert disabled not in {row["id"] for row in _public_intent()}
    assert set(original.extension_facts) == set(original.extension_metadata) == PROVIDER_IDS
    for identifier in PROVIDER_IDS - {disabled}:
        assert current.extension_facts[identifier] == original.extension_facts[identifier]
        assert current.extension_metadata[identifier] == original.extension_metadata[identifier]
    config.write_text('[extensions]\ndisable = []\n')
    restored = comfyui_facts(registry)
    assert restored.extension_facts == original.extension_facts
    assert restored.extension_metadata == original.extension_metadata
    assert PROVIDER_IDS <= {row["id"] for row in _public_intent()}
    assert tree_snapshot(case.root) == before


@pytest.mark.parametrize("damage", ["source", "definitions"])
def test_real_projection_refuses_unadmitted_toolkit_bytes(toolkit_case, damage):
    case = toolkit_case
    toolkits._install(case)
    registry = toolkits._registry()
    original = comfyui_facts(registry)
    damaged = f"{toolkits.TOOLKITS[0]}.recipe"
    path = case.root / toolkits.TOOLKITS[0]
    if damage == "source":
        (path / "uncommitted.txt").write_text("unadmitted source bytes")
    else:
        (path / ".build/definitions.json").write_text("{}")
    before_projection = tree_snapshot(case.root)
    current = comfyui_facts(registry)
    assert set(current.extension_facts) == set(current.extension_metadata) == PROVIDER_IDS - {damaged}
    assert {row.id for row in host_provider_inputs(current).contributions} == PROVIDER_IDS - {damaged}
    assert set(original.extension_facts) == set(original.extension_metadata) == PROVIDER_IDS
    for identifier in PROVIDER_IDS - {damaged}:
        assert current.extension_facts[identifier] == original.extension_facts[identifier]
    assert tree_snapshot(case.root) == before_projection
    assert toolkits._installed_identity(case.root, toolkits.NKD) == case.nkd_receipt


def test_chained_toolkit_points_keep_distinct_projection(toolkit_case):
    case = toolkit_case
    toolkits._chained_source(case)
    toolkits._install(case)
    registry = toolkits._registry()
    preset_id = f"{toolkits.TOOLKITS[1]}.quiet"
    preset = registry.resolve(f"{toolkits.TOOLKITS[0]}.preset", preset_id)
    facts = comfyui_facts()
    assert set(facts.extension_facts) == set(facts.extension_metadata) == PROVIDER_IDS | {preset_id}
    assert facts.extension_metadata[preset_id]["point"] == preset.point
    assert thaw(facts.extension_metadata[preset_id]["fields"]) == thaw(preset.fields)
    assert facts.extension_facts[preset_id] == facts.extension_facts[f"{preset.pack}.recipe"]
    assert {row.id for row in host_provider_inputs(facts).contributions} == PROVIDER_IDS
    assert preset_id not in {row["id"] for row in _public_intent()}
    assert toolkits._installed_identity(case.root, toolkits.NKD) == case.nkd_receipt


def test_installed_provider_inventory_reaches_native_build(toolkit_case, tmp_path):
    case = toolkit_case
    toolkits._install(case)
    before = tree_snapshot(case.root)
    registry = toolkits._registry()
    recipe_row = registry.resolve(toolkits.POINT, f"{toolkits.TOOLKITS[0]}.recipe")
    recipe = json.loads((case.root / recipe_row.pack / recipe_row.fields["templates"][0]).read_text())
    _, compilation, state, _ = _compile_recipe(
        case, recipe, {"palette.png": str(_image(tmp_path / "palette.png"))}, tmp_path / "build")
    snapshot = state["preparation"]["job"]["contribution_snapshot"]
    providers = {row["id"]: row for row in snapshot["document"]["providers"]}
    assert PROVIDER_IDS <= providers.keys()
    for identifier in PROVIDER_IDS:
        contribution = registry.resolve(toolkits.POINT, identifier)
        assert providers[identifier]["provenance"] == {
            "pack": contribution.pack, "version": contribution.version,
            "digest": contribution.digest,
        }
        assert providers[identifier]["fields"] == thaw(contribution.fields)
    assert not PROVIDER_IDS.intersection(snapshot["document"]["selected"])
    assert compilation["contribution_snapshot_digest"] == snapshot["digest"]
    assert state["plan"]["resolved_job_view"]["contribution_snapshot_digest"] == snapshot["digest"]
    assert not any("NKD" in name for row in compilation["provider_requirements"]["nodes"] for name in row["classes"])
    assert tree_snapshot(case.root) == before

"""CS-16: a real admitted content-only group projects library data into public intent."""
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from astrid.core.extensions.registry import ExtensionRegistry
from astrid.core.generation import cli, entries
from astrid.core.generation.engine_facts import comfyui_facts
from astrid.core.pack.identity import pack_digest
from astrid.core.pack.transaction import read_group
from tests.core.pack.test_transaction import Repository, accepted_refresh, install
from tests.helpers.steerable_motion import HOST, host_dependency, import_module

ID = "toy_library.sample"
POINT = f"{HOST}.library"
INTENT = {
    "line": "Choose a prepared sample",
    "choose_when": "A pinned sample is useful.",
    "gives_up": "No graph changes or executable provider.",
}


def _fields(sha256):
    return {
        "intent": dict(INTENT),
        "skill_section": "docs/skill.md#samples",
        "templates": ["toy_library.sample"],
        "entries": {"sample": {
            "asset": "payload.txt", "sha256": sha256, "license": "CC0-1.0",
            "metadata": {"description": "A toy sample", "bounds": [0.2, 0.9],
                         "evidence": {"kind": "fixture", "observations": [1, 2]}},
        }},
    }


def _row(document):
    rows = [item for group in document["intent_index"] for item in group["contributions"]
            if item["id"] == ID]
    assert len(rows) == 1
    return rows[0]


# Seven discovery passes, each of which now import-scans the external host: about four minutes
# on a hosted-speed machine, measured 21 Dec 2026.
@pytest.mark.timeout(600)
def test_real_group_library_reaches_describe_and_removal_restores_baseline(tmp_path, monkeypatch, capsys, steerable_motion_host):
    contributions = import_module(steerable_motion_host, "providers.contributions")
    monkeypatch.setattr(cli, "_open_client", lambda: pytest.fail("intent opened a Runtime client"))
    baseline = entries.describe_entry("h3", intent=True)
    normal = entries.describe_entry("h3")
    repo = Repository(tmp_path / "library-repository")
    repo.write_pack("toy_library", "toy sample bytes\n", dependencies=(HOST,))
    pack = repo.work / "packs/toy_library"
    fields = _fields(hashlib.sha256((pack / "payload.txt").read_bytes()).hexdigest())
    path = pack / "extensions" / POINT / "sample.yaml"
    path.parent.mkdir(parents=True)
    path.write_text(yaml.safe_dump({"api": 1, "summary": "A pinned toy library.",
        "example": "Choose a sample.", "version": "1.0.0", "status": "experimental",
        "effects": "none", **fields}, sort_keys=False))
    (pack / "docs").mkdir()
    (pack / "docs/skill.md").write_text("# Samples\nChoose a pinned sample.\n")
    (pack / "templates").mkdir()
    (pack / "templates/sample.json").write_text('{"sample":"sample"}\n')
    manifest_path = pack / "pack.yaml"
    manifest = yaml.safe_load(manifest_path.read_text())
    manifest["resources"] = [
        {"kind": "asset", "path": "payload.txt"},
        {"kind": "documentation", "path": "docs/skill.md"},
        {"kind": "template", "path": "templates/sample.json"},
        {"kind": "extension", "path": f"extensions/{POINT}/sample.yaml"},
    ]
    manifest_path.write_text(yaml.safe_dump(manifest, sort_keys=False))
    repo.publish()

    collection = Path.home() / "Astrid/packs"
    consent = []
    installed = install(repo, collection, packs={"toy_library": "packs/toy_library"},
        expected_digests={"toy_library": pack_digest(pack)},
        consent=lambda preview: consent.append(preview) or True, refresh=accepted_refresh,
        **host_dependency(steerable_motion_host))
    assert consent and set(installed.paths) == {"toy_library"}
    registry = ExtensionRegistry().load()
    contribution = registry.resolve(POINT, ID)
    engine = comfyui_facts(registry)
    library, = contributions.host_library_inputs(engine)
    assert library["id"] == ID and contributions.thaw(library["fields"]) == fields
    assert not contributions.host_provider_inputs(engine).contributions
    with pytest.raises(TypeError):
        library["fields"]["entries"]["sample"]["metadata"]["description"] = "changed"
    identity = read_group(collection).admissions["toy_library"]
    provenance = {"pack": "toy_library", "version": contribution.version,
                  "digest": contribution.digest, "group_identity": {
                      key: identity[key] for key in ("sourceDigest", "definitionsDigest", "committedRevision")}}

    capsys.readouterr()
    assert cli.main(["describe", "--entry", "h3", "--intent", "--json"]) == 0
    description = json.loads(capsys.readouterr().out)
    item = _row(description)
    assert item == {"id": ID, "point": POINT, "api": 1, "status": "experimental",
        "choose_when": INTENT["choose_when"], "gives_up": INTENT["gives_up"],
        "skill_section": fields["skill_section"], "templates": fields["templates"],
        "provenance": provenance, "library": fields["entries"]}
    assert [group for group in description["intent_index"] if group["intent"] != INTENT["line"]] == baseline["intent_index"]
    assert {key: value for key, value in description.items() if key != "intent_index"} == normal
    assert entries.describe_entry("h3") == normal
    assert cli.main(["describe", "--entry", "h3", "--intent"]) == 0
    output = capsys.readouterr().out
    assert ID in output and INTENT["line"] in output and fields["skill_section"] in output
    assert '"bounds": [0.2, 0.9]' in output and '"description": "A toy sample"' in output

    install(repo, collection, packs={}, remove=("toy_library",), refresh=accepted_refresh)
    assert ID not in comfyui_facts().extension_metadata
    assert entries.describe_entry("h3", intent=True) == baseline
    assert entries.describe_entry("h3") == normal


def test_library_projection_requires_paired_admitted_identity_and_is_detached(steerable_motion_host):
    contributions = import_module(steerable_motion_host, "providers.contributions")
    thaw = contributions.thaw
    fields = _fields("a" * 64)
    facts = {"pack_id": "toy_library", "group_identity": {"sourceDigest": "b" * 64},
             "status": "experimental"}
    details = {"point": POINT, "api": 1, "version": "1.0.0", "digest": "c" * 12,
               "fields": fields}
    engine = SimpleNamespace(extension_facts={
        ID: facts, "toy_library.wrong_point": facts, "toy_library.no_metadata": facts,
        "other.wrong_owner": facts, "toy_library.bad_api": facts,
        "toy_library.bad_digest": facts, "toy_library.bad_identity": {**facts, "group_identity": None},
    }, extension_metadata={
        ID: details, "toy_library.wrong_point": {**details, "point": "other.library"},
        "toy_library.no_facts": details, "other.wrong_owner": details,
        "toy_library.bad_api": {**details, "api": 2},
        "toy_library.bad_digest": {**details, "digest": "wrong"},
        "toy_library.bad_identity": details,
    })
    library, = contributions.host_library_inputs(engine)
    assert library["id"] == ID
    assert thaw(library["fields"]) == fields
    fields["entries"]["sample"]["metadata"]["bounds"].append(1.0)
    assert thaw(library["fields"])["entries"]["sample"]["metadata"]["bounds"] == [0.2, 0.9]

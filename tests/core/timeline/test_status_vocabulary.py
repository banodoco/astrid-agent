import json
from dataclasses import asdict

import pytest

from astrid.core.timeline.status_vocabulary import load_status_vocabulary


def custom_status(entry_id="x-temp-vo", *, renders=False):
    return {
        "id": entry_id,
        "label": "Temporary voiceover",
        "colour": "#e78d36",
        "renders": renders,
        "description": "A timing track for the narrator.",
    }


def test_builtin_status_records():
    statuses = load_status_vocabulary(packs=())
    assert {key: record.renders for key, record in statuses.items()} == {
        "output": True, "reference": False, "previs": False, "guide": False, "draft": False,
    }
    for key, record in statuses.items():
        assert record.id == key
        assert record.label and record.colour and record.description
        assert set(asdict(record)) == {"id", "label", "colour", "renders", "description"}


def test_project_status_loads_from_timeline_meta():
    row = custom_status("x-1-2", renders=True)
    config = {"meta": {"astrid": {"statuses": [row]}, "other": {"statuses": ["opaque"]}}}
    statuses = load_status_vocabulary(config["meta"], packs=())
    assert asdict(statuses["x-1-2"]) == row
    assert "x-1-2" not in load_status_vocabulary(packs=())


@pytest.mark.parametrize("entry_id", ["temp-vo", "source", "output", "x-", "x--", "x-B", "x-a_b", "x-a\n"])
def test_custom_status_requires_runtime_extension_id(entry_id):
    with pytest.raises(ValueError, match=r"meta\.astrid\.statuses\[0\]\.id.*must match x-"):
        load_status_vocabulary({"astrid": {"statuses": [custom_status(entry_id)]}}, packs=())


@pytest.mark.parametrize("renders", ["false", 0, None])
def test_custom_status_requires_boolean_render_flag(renders):
    with pytest.raises(ValueError, match=r"\.renders must be true or false"):
        load_status_vocabulary({"astrid": {"statuses": [custom_status(renders=renders)]}}, packs=())


def test_pack_status_loads_from_discovered_manifest(tmp_path, monkeypatch):
    row = custom_status()
    root = tmp_path / "packs"
    pack = root / "narration"
    pack.mkdir(parents=True)
    (pack / "pack.yaml").write_text(json.dumps({
        "schema_version": 3,
        "id": "narration",
        "name": "Narration",
        "version": "1.0.0",
        "pack_api": "2.0",
        "documentation": {"kind": "none", "reason": "Fixture pack."},
        "extensions": {"astrid": {"statuses": [row]}},
    }), encoding="utf-8")
    monkeypatch.setenv("ASTRID_PACKS_PATH", str(root))

    project = custom_status("x-project-vo", renders=True)
    statuses = load_status_vocabulary({"astrid": {"statuses": [project]}}, project_root=tmp_path)
    assert asdict(statuses["x-temp-vo"]) == row
    assert asdict(statuses["x-project-vo"]) == project
    assert statuses["output"].renders is True

    # The portable document copy and the installed pack are one status.
    matched = load_status_vocabulary({"astrid": {"statuses": [dict(row)]}}, project_root=tmp_path)
    assert asdict(matched["x-temp-vo"]) == row
    assert set(matched) == set(load_status_vocabulary(packs=())) | {"x-temp-vo"}

    # Retain the original duplicate-ID refusal for a genuinely conflicting record.
    with pytest.raises(ValueError, match=r"pack 'narration'.*duplicate vocabulary id 'x-temp-vo'"):
        load_status_vocabulary({"astrid": {"statuses": [dict(row, renders=True)]}}, project_root=tmp_path)

    for conflict in (dict(row, label="Other"), dict(row, colour="#000000"),
                     dict(row, description="Other description.")):
        with pytest.raises(ValueError, match=r"pack 'narration'.*duplicate vocabulary id 'x-temp-vo'"):
            load_status_vocabulary({"astrid": {"statuses": [conflict]}}, project_root=tmp_path)

    # A second declaration within the installed pack is not a document copy.
    manifest = json.loads((pack / "pack.yaml").read_text(encoding="utf-8"))
    manifest["extensions"]["astrid"]["statuses"].append(dict(row))
    (pack / "pack.yaml").write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(ValueError, match=r"pack 'narration'.*duplicate vocabulary id 'x-temp-vo'"):
        load_status_vocabulary({"astrid": {"statuses": [row]}}, project_root=tmp_path)

    # Nor may two installed packs declare the same status, even identically.
    manifest["extensions"]["astrid"]["statuses"].pop()
    (pack / "pack.yaml").write_text(json.dumps(manifest), encoding="utf-8")
    other = root / "narration2"
    other.mkdir()
    manifest["id"] = "narration2"
    (other / "pack.yaml").write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(ValueError, match=r"pack .*duplicate vocabulary id 'x-temp-vo'"):
        load_status_vocabulary({"astrid": {"statuses": [row]}}, project_root=tmp_path)


@pytest.mark.parametrize("conflict", [False, True])
def test_document_status_duplicates_still_refuse(conflict):
    row = custom_status()
    other = dict(row, renders=conflict)
    with pytest.raises(ValueError, match=r"meta\.astrid\.statuses\[1\].*duplicate vocabulary id 'x-temp-vo'"):
        load_status_vocabulary({"astrid": {"statuses": [row, other]}}, packs=())

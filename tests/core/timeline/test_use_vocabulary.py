import json
from dataclasses import asdict

import pytest

from astrid.core.timeline.use_vocabulary import check_input_use, load_use_vocabulary


def custom_tag(entry_id="x-eyeline", *, asks="for"):
    return {
        "id": entry_id,
        "label": "Eyeline",
        "colour": "#e78d36",
        "asks": asks,
        "description": "A reference for the actor's eyeline.",
    }


def test_builtin_use_records():
    tags = load_use_vocabulary(packs=())
    assert {key: record.asks for key, record in tags.items()} == {
        "start": None, "end": None, "keyframe": "at", "character": "for",
        "look": None, "motion": None, "source": "range", "mask": None,
        "voice": None, "layout": None,
    }
    for key, record in tags.items():
        assert record.id == key
        assert record.label and record.colour and record.description
        assert set(asdict(record)) == {"id", "label", "colour", "asks", "description"}


def test_project_and_discovered_pack_use_tags(tmp_path, monkeypatch):
    row = custom_tag()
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
        "extensions": {"astrid": {"use_tags": [row]}},
    }), encoding="utf-8")
    monkeypatch.setenv("ASTRID_PACKS_PATH", str(root))

    project = custom_tag("x-timing", asks="at")
    config = {"meta": {"astrid": {"use_tags": [project]}, "other": {"use_tags": ["opaque"]}}}
    tags = load_use_vocabulary(config["meta"], project_root=tmp_path)
    assert asdict(tags["x-eyeline"]) == row
    assert asdict(tags["x-timing"]) == project
    assert tags["source"].asks == "range"
    assert check_input_use({"use": "x-eyeline", "note": "Match gaze", "media": "still"}, tags)
    assert not check_input_use({"use": "x-timing", "note": "Match timing", "media": "still", "at": 0}, tags)
    with pytest.raises(ValueError, match=r"duplicate vocabulary id 'x-eyeline'"):
        load_use_vocabulary({"astrid": {"use_tags": [row]}}, project_root=tmp_path)


@pytest.mark.parametrize("tag", ["eyeline", "start", "x-", "x--", "x-A", "x-a_b", "x-a\n"])
def test_custom_use_declaration_requires_extension_id(tag):
    with pytest.raises(ValueError, match=r"meta\.astrid\.use_tags\[0\]\.id.*must match x-"):
        load_use_vocabulary({"astrid": {"use_tags": [custom_tag(tag)]}}, packs=())


@pytest.mark.parametrize("asks", ["time", "", False, []])
def test_custom_use_declaration_validates_asks(asks):
    with pytest.raises(ValueError, match=r"\.asks must be null, at, range or for"):
        load_use_vocabulary({"astrid": {"use_tags": [custom_tag(asks=asks)]}}, packs=())


@pytest.mark.parametrize("tag", ["eyeline", "unknown", "x-", "x-A", "x-a_b"])
def test_setting_unknown_unprefixed_or_malformed_use_is_refused(tag):
    tags = load_use_vocabulary(packs=())
    with pytest.raises(ValueError, match=r"plan\.inputs\[0\]\.use.*unknown"):
        check_input_use({"media": "still", "note": "Match gaze", "use": tag}, tags, path="plan.inputs[0]")


@pytest.mark.parametrize("tag, field, value", [
    ("keyframe", "at", 0), ("character", "for", "Morpheus"), ("source", "range", [0, 1]),
])
def test_missing_asked_field_warns_without_refusing(tag, field, value):
    tags = load_use_vocabulary(packs=())
    entry = {"media": "still", "note": "Use this material", "use": tag}
    assert check_input_use(entry, tags, path="plan.inputs[0]") == [
        f"plan.inputs[0]: use {tag!r} asks for {field!r}",
    ]
    assert field not in entry
    assert check_input_use({**entry, field: value}, tags) == []


@pytest.mark.parametrize("tag", [None, "start", "end", "look", "motion", "mask", "voice", "layout", "x-unknown"])
def test_no_asked_field_or_untagged_input_is_valid(tag):
    tags = load_use_vocabulary(packs=())
    entry = {"media": "still", "note": "Use this material"}
    if tag is not None:
        entry["use"] = tag
    assert check_input_use(entry, tags) == []

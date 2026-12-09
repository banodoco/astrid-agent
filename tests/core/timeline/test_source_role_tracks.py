"""Track statuses survive storage and determine which tracks and clips render."""

from __future__ import annotations

import jsonschema
import pytest

from astrid.core.timeline.banodoco_composer import Timeline
from astrid.core.timeline.banodoco_schema import load_vendored_timeline_schema


def _config(status: str | None) -> dict:
    reference = {"id": "reference", "kind": "visual", "label": "Reference"}
    if status is not None:
        reference["status"] = status
    return {
        "tracks": [{"id": "main", "kind": "visual", "label": "Main"}, reference],
        "clips": [
            {"id": "keep", "at": 0.0, "track": "main", "clipType": "text", "hold": 2.0,
             "text": {"content": "OUTPUT"}, "params": {}},
            {"id": "ref", "at": 0.0, "track": "reference", "clipType": "text", "hold": 2.0,
             "text": {"content": "SOURCE"}, "params": {}},
        ],
    }


def test_vendored_schema_declares_the_timeline_status_enum() -> None:
    schema = load_vendored_timeline_schema()
    track = schema["properties"]["tracks"]["items"]
    clip = schema["definitions"]["TimelineClip"]
    status = schema["definitions"]["TimelineStatus"]
    for row in (track, clip):
        assert row["properties"]["status"] == {"$ref": "#/definitions/TimelineStatus"}
        assert "status" not in row["required"]
    assert "role" not in track["properties"]
    assert track["additionalProperties"] is False
    builtin, custom = status["anyOf"]
    assert builtin["enum"] == ["output", "reference", "previs", "guide", "draft"]
    assert custom == {"type": "string", "pattern": "^x-[a-z0-9][a-z0-9-]*$"}
    assert "default" not in status


def test_source_track_is_stored_but_not_rendered() -> None:
    timeline = Timeline(_config("reference"))
    assert {t["id"] for t in timeline.to_json_data()["tracks"]} == {"main", "reference"}
    rendered = timeline.for_render().to_json_data()
    assert [t["id"] for t in rendered["tracks"]] == ["main"]
    assert [c["id"] for c in rendered["clips"]] == ["keep"]


@pytest.mark.parametrize("status", [None, "output"])
def test_output_and_unset_statuses_render_everything(status: str | None) -> None:
    rendered = Timeline(_config(status)).for_render().to_json_data()
    assert [t["id"] for t in rendered["tracks"]] == ["main", "reference"]
    assert [c["id"] for c in rendered["clips"]] == ["keep", "ref"]


def test_unknown_status_is_rejected() -> None:
    with pytest.raises((ValueError, jsonschema.ValidationError)):
        Timeline(_config("preview"))


@pytest.mark.parametrize("serializer", ["timeline", "file", "admitted"])
def test_render_status_predicate_keeps_only_effective_output(serializer, tmp_path):
    import copy
    import json
    from astrid.packs.rendering.shared.rendering_backend import (
        _serialize_admitted_timeline, _serialize_timeline,
    )

    config = _config("reference")
    config["meta"] = {"astrid": {"statuses": [{
        "id": "x-workprint", "label": "Workprint", "colour": "#704214",
        "renders": False, "description": "A temporary cut.",
    }, {
        "id": "x-final", "label": "Final", "colour": "#123456",
        "renders": True, "description": "Approved.",
    }]}}
    for status in ("draft", "guide", "previs", "x-workprint", "output", "x-final"):
        config["tracks"].append({"id": status, "kind": "visual", "label": status, "status": status})
        config["clips"].append({**config["clips"][0], "id": status, "track": status})
    for status in ("draft", "guide", "previs", "reference", "x-workprint"):
        config["clips"].append({**config["clips"][0], "id": "clip-" + status, "status": status})
    config["clips"].append({**config["clips"][0], "id": "override", "track": "guide", "status": "output"})
    config["tracks"].extend([
        {"id": "audio-output", "kind": "audio", "label": "Audio", "status": "output"},
        {"id": "audio-guide", "kind": "audio", "label": "Guide audio", "status": "guide"},
    ])
    config["clips"].extend([
        {"id": "audio-keep", "track": "audio-output", "asset": "voice", "at": 0, "from": 0, "to": 2},
        {"id": "audio-drop", "track": "audio-guide", "asset": "voice", "at": 0, "from": 0, "to": 2},
    ])
    before = copy.deepcopy(config)
    if serializer == "timeline":
        timeline = Timeline(config)
        rendered = timeline.for_render().to_json_data()
        assert timeline.to_json_data() == before
    elif serializer == "file":
        path = tmp_path / "timeline.json"
        path.write_text(json.dumps(config), encoding="utf-8")
        rendered = _serialize_timeline(path)
        assert json.loads(path.read_text(encoding="utf-8")) == before
    else:
        rendered = _serialize_admitted_timeline(config)
    assert config == before
    assert [row["id"] for row in rendered["clips"]] == [
        "keep", "output", "x-final", "override", "audio-keep",
    ]
    assert [row["id"] for row in rendered["tracks"]] == [
        "main", "guide", "output", "x-final", "audio-output",
    ]


@pytest.mark.parametrize("role", ["source", "output"])
@pytest.mark.parametrize("serializer", ["timeline", "admitted"])
def test_legacy_role_is_refused_before_render(role, serializer):
    from astrid.packs.rendering.shared.rendering_backend import _serialize_admitted_timeline

    config = _config(None)
    config["tracks"][1]["role"] = role
    with pytest.raises((ValueError, jsonschema.ValidationError), match="role"):
        if serializer == "timeline":
            Timeline(config).for_render().to_json_data()
        else:
            _serialize_admitted_timeline(config)

@pytest.mark.parametrize("declared_in_document", [False, True])
def test_export_custom_status_requires_document_declaration(tmp_path, monkeypatch, declared_in_document):
    import copy
    import json
    from astrid.core.timeline.status_vocabulary import load_status_vocabulary
    from astrid.packs.rendering.shared.rendering_backend import _serialize_timeline

    row = {
        "id": "x-pack-final", "label": "Pack final", "colour": "#123456",
        "renders": True, "description": "Approved by the pack.",
    }
    root = tmp_path / "packs"
    pack = root / "rs17_projection_proof"
    pack.mkdir(parents=True)
    (pack / "pack.yaml").write_text(json.dumps({
        "schema_version": 3,
        "id": "rs17_projection_proof",
        "name": "Projection proof",
        "version": "1.0.0",
        "pack_api": "2.0",
        "documentation": {"kind": "none", "reason": "Fixture pack."},
        "extensions": {"astrid": {"statuses": [row]}},
    }), encoding="utf-8")
    monkeypatch.setenv("ASTRID_PACKS_PATH", str(root))
    assert load_status_vocabulary()["x-pack-final"].renders is True
    assert "x-undeclared" not in load_status_vocabulary()

    # Paired with the App's document-local projection witness.
    config = _config("x-pack-final")
    config["tracks"].append({
        "id": "unknown", "kind": "visual", "label": "Unknown", "status": "x-undeclared",
    })
    config["clips"].extend([
        {**config["clips"][0], "id": "unknown-inherited", "track": "unknown"},
        {**config["clips"][0], "id": "unknown-explicit", "status": "x-undeclared"},
        {**config["clips"][0], "id": "pack-explicit", "status": "x-pack-final"},
        {**config["clips"][0], "id": "override", "track": "unknown", "status": "output"},
    ])
    if declared_in_document:
        config["meta"] = {"astrid": {"statuses": [row]}}
    before = copy.deepcopy(config)
    path = tmp_path / "timeline.json"
    path.write_text(json.dumps(config), encoding="utf-8")

    rendered = _serialize_timeline(path)
    expected = ["keep", "ref", "pack-explicit", "override"] if declared_in_document else ["keep", "override"]
    assert [clip["id"] for clip in rendered["clips"]] == expected
    assert json.loads(path.read_text(encoding="utf-8")) == before
    assert config == before

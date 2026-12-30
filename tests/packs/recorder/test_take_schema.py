"""The Recorder's take format, as its pack declares it and as a panel is handed it.

Discovery resolves ``recorder.take`` to the one pack that declares it, with the format
version and the schema file the manifest names; the pack's own example take then goes
through that declared schema, so an example can never drift from what the App will
accept. The schema and the example both go through the shared check a document write
runs, so a schema that leaves the published draft-07 subset cannot pass in the Recorder
either.

The pack also ships one example of the reference a timeline clip carries back to its
take (``app.recorder``). The pack's own JavaScript test checks the same file, so the
panel that writes the reference and the agent that reads it cannot disagree about the
two fields it holds.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import yaml
from jsonschema import Draft7Validator

from astrid.core.pack.document_kinds import find_document_kind
from astrid.core.pack.document_schema import check_document, subset_problems

PACK_ROOT = Path(__file__).resolve().parents[3] / "astrid" / "packs" / "recorder"
SCHEMA_PATH = PACK_ROOT / "schemas" / "take.v1.json"
TAKE_EXAMPLE_PATH = PACK_ROOT / "examples" / "take-studio-tour.json"
CLIP_EXAMPLE_PATH = PACK_ROOT / "examples" / "clip-app-recorder.json"
SCRIPT_EXAMPLE_PATH = PACK_ROOT / "samples" / "script-studio-tour.json"
MANIFEST = yaml.safe_load((PACK_ROOT / "pack.yaml").read_text(encoding="utf-8"))


def _declared():
    declared = find_document_kind("recorder.take")
    assert declared is not None, "no pack declares recorder.take"
    return declared


def _example(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def test_the_pack_declares_the_take_format() -> None:
    declared = _declared()
    assert declared.pack.id == "recorder"
    assert declared.format_version == 1
    assert declared.schema_path == SCHEMA_PATH.resolve()
    assert isinstance(declared.schema, dict)
    assert declared.schema["properties"]["schema"]["const"] == "recorder.take/v1"
    assert declared.schema["properties"]["subject"]["properties"]["kind"] == {"const": "record"}
    assert declared.schema["properties"]["capture"]["enum"] == ["camera", "voice"]
    assert declared.schema["properties"]["completion"]["enum"] == ["complete", "partial"]


def test_the_declared_schema_is_inside_the_published_subset() -> None:
    declared = _declared()
    assert subset_problems(declared.schema) == []
    Draft7Validator.check_schema(declared.schema)


def test_the_declared_schema_keeps_the_rules_the_pack_cannot_express() -> None:
    """The rules a take keeps that need no comparison between items: at least one
    prompt, and at least one line on every prompt."""
    schema = _declared().schema
    assert schema["properties"]["prompts"]["minItems"] == 1
    assert schema["properties"]["prompts"]["items"]["properties"]["lines"]["minItems"] == 1


def test_the_example_take_passes_the_declared_schema() -> None:
    document = _example(TAKE_EXAMPLE_PATH)
    problem = check_document(_declared().schema, document)
    assert problem is None, f"{problem.path}: {problem.expected}"
    assert document["schema"] == "recorder.take/v1"


def test_the_example_take_is_declared_as_a_resource_of_its_format() -> None:
    resources = MANIFEST["documents"]["take"]["resources"]
    assert resources == [{"kind": "example", "path": "examples/take-studio-tour.json"}]
    assert (PACK_ROOT / resources[0]["path"]).is_file()


def test_the_declared_schema_refuses_a_take_it_should() -> None:
    """The example check is not vacuous: a wrong marker, a missing list, no prompts
    at all and a capture kind the pack does not record are each refused."""
    schema = _declared().schema
    document = _example(TAKE_EXAMPLE_PATH)
    assert check_document(schema, {**document, "schema": "recorder.take/v2"}) is not None
    assert check_document(schema, {key: value for key, value in document.items() if key != "marks"}) is not None
    assert check_document(schema, {**document, "prompts": []}) is not None
    assert check_document(schema, {**document, "capture": "screen"}) is not None


def test_the_example_take_holds_the_words_its_script_shows() -> None:
    """The example is a real freeze of the script the pack ships beside it: every
    visit copies its card's lines, and a visit that reads a pickup shows the
    pickup's own words and points."""
    script = _example(SCRIPT_EXAMPLE_PATH)
    take = _example(TAKE_EXAMPLE_PATH)
    cards = {card["id"]: card for card in script["cards"]}
    pickups = {pickup["id"]: pickup for pickup in script["pickups"]}

    for visit in take["prompts"]:
        card = cards[visit["card_id"]]
        pickup = pickups.get(visit["pickup_id"])
        assert [line["id"] for line in visit["lines"]] == [line["id"] for line in card["lines"]]
        for line in visit["lines"]:
            shown = next(item["text"] for item in card["lines"] if item["id"] == line["id"])
            if pickup and pickup["line_id"] == line["id"] and pickup["text_override"] is not None:
                shown = pickup["text_override"]
            assert line["text"] == shown
        points = pickup["points"] if pickup and pickup["points"] is not None else card["points"]
        assert visit["points"] == points


def test_the_example_take_marks_every_visit_inside_its_own_length() -> None:
    take = _example(TAKE_EXAMPLE_PATH)
    prompts = {visit["id"] for visit in take["prompts"]}
    marks = take["marks"]
    assert marks, "the example take marks no visit"
    assert {mark["prompt_id"] for mark in marks} <= prompts
    assert all(0 <= mark["start"] < mark["end"] <= take["duration_seconds"] for mark in marks)
    assert all(before["end"] <= after["start"] for before, after in zip(marks, marks[1:]))


def test_the_clip_reference_example_holds_the_two_fields_a_clip_carries() -> None:
    example = _example(CLIP_EXAMPLE_PATH)
    assert list(example["clip"]["app"]) == ["recorder"]
    reference = example["clip"]["app"]["recorder"]
    assert "take_id" in reference
    assert set(reference) <= {"take_id", "mark_id"}
    assert reference["take_id"].startswith("document:")


def test_the_clip_reference_names_a_mark_of_the_example_take() -> None:
    reference = _example(CLIP_EXAMPLE_PATH)["clip"]["app"]["recorder"]
    marks = {mark["id"] for mark in _example(TAKE_EXAMPLE_PATH)["marks"]}
    assert reference["mark_id"] in marks


def test_the_clip_reference_example_is_declared_where_the_pack_ships_it() -> None:
    declared = [resource for resource in MANIFEST["resources"] if resource["path"] == "examples/clip-app-recorder.json"]
    assert declared == [{"kind": "example", "path": "examples/clip-app-recorder.json"}]
    assert CLIP_EXAMPLE_PATH.is_file()

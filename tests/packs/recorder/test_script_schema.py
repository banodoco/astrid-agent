"""The Recorder's script format, as its pack declares it and as a panel is handed it.

Discovery resolves ``recorder.script`` to the one pack that declares it, with the format
version and the schema file the manifest names; the pack's own sample scripts then go
through that declared schema, so a sample can never drift from what the App will accept.
The subset check has one home — the example pack's own test — and this test reuses it, so
a schema that leaves the published draft-07 subset cannot pass in the Recorder either.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml
from jsonschema import Draft7Validator

from astrid.core.pack.document_kinds import find_document_kind
from tests.core.pack.test_document_examples import _subset_problems

PACK_ROOT = Path(__file__).resolve().parents[3] / "astrid" / "packs" / "recorder"
SCHEMA_PATH = PACK_ROOT / "schemas" / "script.v1.json"
SAMPLES = sorted((PACK_ROOT / "samples").glob("*.json"))
MANIFEST = yaml.safe_load((PACK_ROOT / "pack.yaml").read_text(encoding="utf-8"))


def _declared():
    declared = find_document_kind("recorder.script")
    assert declared is not None, "no pack declares recorder.script"
    return declared


def test_the_pack_declares_the_script_format() -> None:
    declared = _declared()
    assert declared.pack.id == "recorder"
    assert declared.format_version == 1
    assert declared.schema_path == SCHEMA_PATH.resolve()
    assert isinstance(declared.schema, dict)
    assert declared.schema["properties"]["schema"]["const"] == "recorder.script/v1"
    assert SAMPLES, "the pack ships no sample script"


def test_the_declared_schema_is_inside_the_published_subset() -> None:
    declared = _declared()
    assert _subset_problems(declared.schema) == []
    Draft7Validator.check_schema(declared.schema)


@pytest.mark.parametrize("sample", SAMPLES, ids=lambda path: path.name)
def test_every_sample_script_passes_the_declared_schema(sample: Path) -> None:
    document = json.loads(sample.read_text(encoding="utf-8"))
    errors = [error.message for error in Draft7Validator(_declared().schema).iter_errors(document)]
    assert errors == [], errors
    assert document["schema"] == "recorder.script/v1"


def test_every_sample_is_declared_as_a_resource_of_its_format() -> None:
    resources = MANIFEST["documents"]["script"]["resources"]
    assert {resource["path"] for resource in resources} == {
        sample.relative_to(PACK_ROOT).as_posix() for sample in SAMPLES
    }
    assert {resource["kind"] for resource in resources} == {"example"}


def test_the_declared_schema_refuses_a_sample_it_should() -> None:
    """The sample check is not vacuous: a wrong marker and a missing list are refused."""
    validator = Draft7Validator(_declared().schema)
    document = json.loads(SAMPLES[-1].read_text(encoding="utf-8"))
    assert list(validator.iter_errors({**document, "schema": "recorder.script/v2"}))
    assert list(validator.iter_errors({key: value for key, value in document.items() if key != "cards"}))

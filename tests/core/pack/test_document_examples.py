"""One example pack format, with shared good and bad examples of its data and its schema.

The vectors in ``examples/packs/field_notes/vectors.json`` are the shared contract:
the Python side reads them here, and the App reads the same file with Ajv. This test is
the Python half. It runs every case through the production check
(``astrid.core.pack.document_schema``), so the example pack and a real write agree, and
confirms the example pack is admitted by the pack validator every other pack goes through.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
import yaml
from jsonschema import Draft7Validator
from jsonschema.exceptions import SchemaError

from astrid.core.pack.document_schema import SUBSET, check_document, subset_problems
from astrid.core.pack.validate import validate_pack

PACK_ROOT = Path(__file__).resolve().parents[3] / "examples" / "packs" / "field_notes"
MANIFEST = yaml.safe_load((PACK_ROOT / "pack.yaml").read_text(encoding="utf-8"))
VECTORS = json.loads((PACK_ROOT / "vectors.json").read_text(encoding="utf-8"))
SUBSET_FILE = json.loads((PACK_ROOT / VECTORS["subset_path"]).read_text(encoding="utf-8"))
NOTE_SCHEMA = json.loads((PACK_ROOT / VECTORS["schema_path"]).read_text(encoding="utf-8"))

DATA_CASES = VECTORS["data"]
SCHEMA_CASES = VECTORS["schemas"]


def _case_id(case: dict[str, Any]) -> str:
    return case["name"]


def test_the_pack_declares_the_format_the_vectors_name() -> None:
    documents = MANIFEST["documents"]
    assert list(documents) == [VECTORS["format_key"]]
    declaration = documents[VECTORS["format_key"]]
    assert declaration["format_version"] == VECTORS["format_version"]
    assert declaration["schema"] == VECTORS["schema_path"]
    kind = f"{MANIFEST['id']}.{VECTORS['format_key']}"
    assert kind == VECTORS["kind"]
    assert f"{kind}/v{VECTORS['format_version']}" == VECTORS["marker"]
    assert NOTE_SCHEMA["$schema"] == SUBSET["dialect"]


def test_the_example_pack_and_the_code_publish_one_subset() -> None:
    """The App reads the JSON file and production reads ``SUBSET``; they are one list."""
    assert SUBSET_FILE == SUBSET
    assert subset_problems(NOTE_SCHEMA) == []


def test_the_pack_is_admitted_by_the_pack_validator() -> None:
    errors, _warnings = validate_pack(PACK_ROOT)
    assert errors == []


@pytest.mark.parametrize("case", DATA_CASES, ids=_case_id)
def test_data_vector(case: dict[str, Any]) -> None:
    """Every case is driven through the production check the SDK write path runs."""
    problem = check_document(NOTE_SCHEMA, case["document"])
    if case["expect"] == "valid":
        assert problem is None, f"{case['name']} was refused at {problem.path}: {problem.expected}"
        return
    assert case["expect"] == "invalid"
    assert problem is not None, f"{case['name']} was accepted"
    assert problem.path == case["path"], f"{case['name']} failed at {problem.path}"


@pytest.mark.parametrize("case", SCHEMA_CASES, ids=_case_id)
def test_schema_vector(case: dict[str, Any]) -> None:
    schema = (
        json.loads((PACK_ROOT / case["schema_path"]).read_text(encoding="utf-8"))
        if "schema_path" in case
        else case["schema"]
    )
    problems = subset_problems(schema)
    if case["expect"] == "supported":
        assert problems == []
        Draft7Validator.check_schema(schema)
        return
    assert case["expect"] == "refused"
    assert problems, f"{case['name']} was accepted"
    assert case["path"] in problems, f"{case['name']} was refused at {problems}"
    problem = check_document(schema, case.get("document", {}))
    assert problem is not None and problem.path == case["path"]


def test_only_schema_patterns_get_strict_anchors() -> None:
    """Data can itself contain a key called pattern, and errors show the author's syntax."""
    data = {"pattern": "^a$"}
    schema = {"items": {"properties": {
        "literal": {"const": data},
        "id": {"$schema": SUBSET["dialect"], "pattern": "^[0-9]+$"},
    }}}
    assert check_document(schema, [{"literal": data, "id": "1"}]) is None
    issue = check_document(schema, [{"literal": data, "id": "1\n"}])
    assert issue is not None and issue.path == "[0].id"
    assert "^[0-9]+$" in issue.expected
    assert subset_problems(schema) == []


def test_every_schema_vector_refuses_a_dialect_or_a_reference_outside_the_pack() -> None:
    """A refused case never rests on a keyword check alone when it names a dialect or a $ref."""
    refused = [case for case in SCHEMA_CASES if case["expect"] == "refused"]
    assert any(case["schema"].get("$schema") != SUBSET["dialect"] for case in refused)
    assert any("$ref" in json.dumps(case["schema"]) for case in refused)
    assert "$ref" not in SUBSET["keywords"]


def test_a_broken_schema_is_refused_rather_than_skipped() -> None:
    """The subset admits the pack's own schema and still refuses a schema it cannot check."""
    assert subset_problems(NOTE_SCHEMA) == []
    assert subset_problems({"type": "object", "properties": {"a": {"$ref": "#/x"}}}) == ["properties.a.$ref"]
    # A boolean schema is legal draft-07, but not part of this published subset.
    assert subset_problems(True) == ["<root>"]
    with pytest.raises(SchemaError):
        Draft7Validator.check_schema({"type": "nonsense"})

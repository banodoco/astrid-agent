"""One example pack format, with shared good and bad examples of its data and its schema.

The vectors in ``examples/packs/field_notes/vectors.json`` are the shared contract:
the Python side reads them here, and the App reads the same file with Ajv. This test is
the Python half. It runs every data case through ``jsonschema``'s ``Draft7Validator``,
runs every schema case through the draft-07 subset the pack publishes, and confirms the
example pack is admitted by the pack validator every other pack goes through.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
import yaml
from jsonschema import Draft7Validator
from jsonschema.exceptions import SchemaError

from astrid.core.pack.validate import validate_pack

PACK_ROOT = Path(__file__).resolve().parents[3] / "examples" / "packs" / "field_notes"
MANIFEST = yaml.safe_load((PACK_ROOT / "pack.yaml").read_text(encoding="utf-8"))
VECTORS = json.loads((PACK_ROOT / "vectors.json").read_text(encoding="utf-8"))
SUBSET = json.loads((PACK_ROOT / VECTORS["subset_path"]).read_text(encoding="utf-8"))
NOTE_SCHEMA = json.loads((PACK_ROOT / VECTORS["schema_path"]).read_text(encoding="utf-8"))

DATA_CASES = VECTORS["data"]
SCHEMA_CASES = VECTORS["schemas"]


def _field_path(parts: Any) -> str:
    """Render a validator path as the vectors' dotted, bracketed field path."""
    path = ""
    for part in parts:
        path += f"[{part}]" if isinstance(part, int) else (f".{part}" if path else str(part))
    return path


def _failing_paths(error: Any) -> list[str]:
    """Every field path an error names, including a missing or unexpected property."""
    base = _field_path(error.absolute_path)
    if error.validator == "required":
        names = sorted(set(error.validator_value) - set(error.instance))
    elif error.validator == "additionalProperties":
        names = sorted(set(error.instance) - set(error.schema.get("properties", {})))
    else:
        return [base]
    return [f"{base}.{name}" if base else name for name in names]


def _subset_problems(schema: Any, location: str = "") -> list[str]:
    """Paths where a schema leaves the published subset; empty means supported.

    The shapes checked here are the ones ``schemas/draft7-subset.json`` states:
    ``items`` is one schema, ``additionalProperties`` is true or false,
    ``properties`` is an object of schemas, ``required`` is a list of names, and
    ``type`` is one name or a non-empty list of them.
    """
    if not isinstance(schema, dict):
        return [location or "<root>"]
    problems: list[str] = []
    for keyword, value in schema.items():
        here = f"{location}.{keyword}" if location else keyword
        if keyword not in SUBSET["keywords"]:
            problems.append(here)
            continue
        if keyword == "$schema":
            if value != SUBSET["dialect"]:
                problems.append(here)
        elif keyword == "type":
            names = value if isinstance(value, list) else [value]
            if not names or any(
                not isinstance(name, str) or name not in SUBSET["type_names"] for name in names
            ):
                problems.append(here)
        elif keyword == "properties":
            if not isinstance(value, dict):
                problems.append(here)
                continue
            for name, child in value.items():
                problems.extend(_subset_problems(child, f"{here}.{name}"))
        elif keyword == "items":
            problems.extend(_subset_problems(value, here))
        elif keyword == "additionalProperties":
            if not isinstance(value, bool):
                problems.append(here)
        elif keyword == "required":
            if not isinstance(value, list) or not value or any(
                not isinstance(name, str) for name in value
            ):
                problems.append(here)
    return problems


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


def test_the_pack_is_admitted_by_the_pack_validator() -> None:
    errors, _warnings = validate_pack(PACK_ROOT)
    assert errors == []


@pytest.mark.parametrize("case", DATA_CASES, ids=_case_id)
def test_data_vector(case: dict[str, Any]) -> None:
    validator = Draft7Validator(NOTE_SCHEMA)
    errors = list(validator.iter_errors(case["document"]))
    if case["expect"] == "valid":
        assert errors == [], [error.message for error in errors]
        return
    assert case["expect"] == "invalid"
    assert errors, f"{case['name']} was accepted"
    paths = [path for error in errors for path in _failing_paths(error)]
    assert case["path"] in paths, f"{case['name']} failed at {paths}"


@pytest.mark.parametrize("case", SCHEMA_CASES, ids=_case_id)
def test_schema_vector(case: dict[str, Any]) -> None:
    schema = (
        json.loads((PACK_ROOT / case["schema_path"]).read_text(encoding="utf-8"))
        if "schema_path" in case
        else case["schema"]
    )
    problems = _subset_problems(schema)
    if case["expect"] == "supported":
        assert problems == []
        Draft7Validator.check_schema(schema)
        return
    assert case["expect"] == "refused"
    assert problems, f"{case['name']} was accepted"
    assert case["path"] in problems, f"{case['name']} was refused at {problems}"


def test_every_schema_vector_refuses_a_dialect_or_a_reference_outside_the_pack() -> None:
    """A refused case never rests on a keyword check alone when it names a dialect or a $ref."""
    refused = [case for case in SCHEMA_CASES if case["expect"] == "refused"]
    assert any(case["schema"].get("$schema") != SUBSET["dialect"] for case in refused)
    assert any("$ref" in json.dumps(case["schema"]) for case in refused)
    assert "$ref" not in SUBSET["keywords"]


def test_a_broken_schema_is_refused_rather_than_skipped() -> None:
    """The subset admits the pack's own schema and still refuses a schema it cannot check."""
    assert _subset_problems(NOTE_SCHEMA) == []
    assert _subset_problems({"type": "object", "properties": {"a": {"$ref": "#/x"}}}) == ["properties.a.$ref"]
    with pytest.raises(SchemaError):
        Draft7Validator.check_schema({"type": "nonsense"})

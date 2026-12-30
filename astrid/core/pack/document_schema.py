"""The draft-07 subset a pack schema may use, and the check one pack document runs.

The subset is one list, in code. The App reads the same list as JSON from
``examples/packs/field_notes/schemas/draft7-subset.json``, and
``tests/core/pack/test_document_examples.py`` proves the two are identical, so the
agent and a panel refuse the same schemas and the same data.

A schema outside the subset is refused, never skipped: an author whose keyword was
ignored would believe the data had been checked. ``$ref`` is outside the subset, so
no pack schema reaches outside its own pack. Every refusal names the failing value
by the shared field-path convention (``items[0].id``) and says what was expected.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from jsonschema import Draft7Validator
from jsonschema.exceptions import ValidationError

__all__ = [
    "ROOT_PATH",
    "SUBSET",
    "DocumentProblem",
    "check_document",
    "content_problem",
    "failing_paths",
    "field_path",
    "schema_problem",
    "subset_problems",
]

# How a failure at the document or schema root is named, in the message and in the
# App's own schema refusals.
ROOT_PATH = "<root>"

SUBSET: dict[str, Any] = {
    "dialect": "http://json-schema.org/draft-07/schema#",
    "keywords": [
        "$schema",
        "title",
        "description",
        "type",
        "enum",
        "const",
        "properties",
        "required",
        "additionalProperties",
        "items",
        "minItems",
        "maxItems",
        "minLength",
        "maxLength",
        "pattern",
    ],
    "type_names": ["array", "boolean", "integer", "null", "number", "object", "string"],
    "notes": [
        "A pack schema is a JSON object whose $schema, when written, is the dialect above.",
        "Any keyword outside keywords is refused, never skipped, so an author is never silently unchecked: $ref, $defs, format, uniqueItems, patternProperties, dependencies and the composition and conditional keywords all fall outside this list.",
        "$ref is refused, so no pack schema can reach outside its own pack.",
        "type is one name from type_names, or a non-empty list of them.",
        "items is one schema, not a list of schemas; additionalProperties is true or false; properties is an object of schemas; required is a list of property names.",
        "Every item in a list needs a fixed id of its own, but holding ids unique inside a list is the pack's job, not JSON Schema's: this subset has no keyword for it, and the pack checks it when it writes.",
    ],
}


@dataclass(frozen=True)
class DocumentProblem:
    """One refusal: the field path that failed, and what was expected there."""

    path: str
    expected: str

    @property
    def display_path(self) -> str:
        """The path to show: ``<root>`` for a failure at the document itself.

        ``path`` stays the raw empty string a validator reports at the root, so it
        is the same value the App's checker returns for the same case.
        """
        return self.path or ROOT_PATH


def field_path(parts: Iterable[Any]) -> str:
    """Render a validator path (or its parts) as the shared dotted, bracketed path."""
    path = ""
    for part in parts:
        if isinstance(part, int):
            path += f"[{part}]"
        else:
            path += f".{part}" if path else str(part)
    return path


def failing_paths(error: ValidationError) -> list[str]:
    """Every field path an error names, including a missing or unexpected property."""
    base = field_path(error.absolute_path)
    if error.validator == "required":
        names = sorted(set(error.validator_value) - set(error.instance))
    elif error.validator == "additionalProperties":
        names = sorted(set(error.instance) - set(error.schema.get("properties", {})))
    else:
        return [base]
    return [f"{base}.{name}" if base else name for name in names]


def subset_problems(schema: Any, location: str = "") -> list[str]:
    """Paths where a schema leaves the published subset; empty means supported.

    The shapes checked here are the ones ``SUBSET`` states: ``items`` is one
    schema, ``additionalProperties`` is true or false, ``properties`` is an object
    of schemas, ``required`` is a list of names, and ``type`` is one name from
    ``type_names`` or a non-empty list of them.
    """
    if not isinstance(schema, dict):
        return [location or ROOT_PATH]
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
                problems.extend(subset_problems(child, f"{here}.{name}"))
        elif keyword == "items":
            problems.extend(subset_problems(value, here))
        elif keyword == "additionalProperties":
            if not isinstance(value, bool):
                problems.append(here)
        elif keyword == "required":
            if not isinstance(value, list) or not value or any(
                not isinstance(name, str) for name in value
            ):
                problems.append(here)
    return problems


def schema_problem(schema: Any) -> DocumentProblem | None:
    """The first keyword or value shape that leaves the subset, or ``None``.

    Checked before any document is: an unsupported keyword is refused rather than
    ignored, so it can never be mistaken for a passing one.
    """
    problems = subset_problems(schema)
    return None if not problems else DocumentProblem(problems[0], _expected_at(problems[0]))


def content_problem(schema: Any, document: Any) -> DocumentProblem | None:
    """The first thing *document* fails in *schema*, named by its field path."""
    error = next(Draft7Validator(schema).iter_errors(document), None)
    return None if error is None else DocumentProblem(failing_paths(error)[0], error.message)


def check_document(schema: Any, document: Any) -> DocumentProblem | None:
    """The one reason ``(schema, document)`` is refused, or ``None`` when accepted.

    The schema is checked first, then the document, exactly as a checked write runs
    them: an unchecked keyword can never look like a document that passed.
    """
    return schema_problem(schema) or content_problem(schema, document)


def _expected_at(path: str) -> str:
    """What a pack author should have written at a schema path outside the subset."""
    keyword = path.rsplit(".", 1)[-1]
    if keyword == "$schema":
        return f"the dialect {SUBSET['dialect']}"
    if keyword == "$ref":
        return "no $ref: a pack schema never reaches outside its own pack"
    return "one of the supported draft-07 keywords: " + ", ".join(SUBSET["keywords"])

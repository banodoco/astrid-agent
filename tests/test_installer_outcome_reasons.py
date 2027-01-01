"""The installer reason enum is one table the Agent exports as JSON and the App reads (Plan 30 LA-4).

``outcome.REASONS`` holds the copy; ``astrid/installer/reasons.schema.json`` is the published JSON Schema. The
Agent checks the export against that schema here, and the App checks its own reason table against the same schema
in ``src/integrations/runtime/installerUpdateReasons.test.ts``. A reason added to either table alone therefore
fails one of the two, so the two never drift apart.
"""

from __future__ import annotations

import json

from jsonschema import Draft202012Validator

from astrid.installer import outcome


def test_reasons_export_conforms_to_its_schema():
    Draft202012Validator(outcome.reasons_schema()).validate(json.loads(outcome.reasons_json()))


def test_the_export_keeps_the_format_and_every_line_of_copy():
    document = json.loads(outcome.reasons_json())
    assert document["format"] == outcome.REASONS_FORMAT
    assert document["reasons"] == outcome.REASONS


def test_the_schema_declares_exactly_the_reasons_this_module_exports():
    codes = outcome.reasons_schema()["properties"]["reasons"]["propertyNames"]["enum"]
    assert codes == sorted(outcome.REASONS)


def test_the_schema_rejects_a_reason_added_only_to_the_table():
    """The drift guard: a code the schema does not declare fails validation, so one-sided additions cannot pass."""
    schema = outcome.reasons_schema()
    document = json.loads(outcome.reasons_json())
    document["reasons"]["a-reason-added-only-to-outcome"] = "copy"
    assert list(Draft202012Validator(schema).iter_errors(document))

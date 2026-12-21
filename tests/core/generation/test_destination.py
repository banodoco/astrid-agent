"""Plan 37 G2 — the typed ``Destination`` value, its schema and its resolution.

CPU-only, no Runtime: the lineage reads run against a fake client, as the card
specifies. The live SDK/CLI wiring is G4.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from astrid.core.generation.destination import (
    INVALID_DESTINATION,
    OTHER_PROJECT,
    PROMOTE_NEEDS_VARIANT_OF,
    SCHEMA,
    UNKNOWN_GENERATION,
    UNKNOWN_VARIANT,
    Destination,
    parse,
    resolve_variant,
)
from astrid.sdk.exceptions import CapabilityPreconditionError, CapabilityValidationError

DIGEST = "sha256:" + "a" * 64
PRIMARY_DIGEST = "sha256:" + "b" * 64


class _Result:
    def __init__(self, ok, data=None, error=None):
        self.ok = ok
        self.data = data
        self.error = error


def _code(error: pytest.ExceptionInfo) -> str | None:
    return error.value.details.get("code")


class _Generations:
    def __init__(self, *, owners=None, rows=None):
        self.owners = owners if owners is not None else {"generation-1": "project-1"}
        self.rows = rows if rows is not None else [
            {
                "variant_id": "variant-source",
                "generation_id": "generation-1",
                "object_id": DIGEST,
            },
            {
                "variant_id": "variant-primary",
                "generation_id": "generation-1",
                "object_id": PRIMARY_DIGEST,
                "is_primary": True,
            },
        ]

    def show(self, project, generation_id):
        owner = self.owners.get(generation_id)
        if owner is None:
            return _Result(False, error=SimpleNamespace(message="no such generation"))
        return _Result(True, {"generation_id": generation_id, "project_id": owner, "version": 4})

    def variants(self, project, generation_id):
        return _Result(True, [self.rows, None])


def _client(**kwargs):
    return SimpleNamespace(
        generations=_Generations(**kwargs),
        projects=SimpleNamespace(
            show=lambda project: _Result(True, {"project_id": "project-1", "slug": project})
        ),
    )


def test_schema_declares_version_one_and_refuses_unknown_keys():
    assert SCHEMA["version"] == 1
    assert SCHEMA["additionalProperties"] is False


def test_schema_rejects_unknown_keys_and_promote_without_variant_of():
    with pytest.raises(CapabilityValidationError) as unknown:
        parse({"variant_of": "generation-1", "bogus": 1})
    assert _code(unknown) == INVALID_DESTINATION

    with pytest.raises(CapabilityValidationError) as promote:
        parse({"primary": "promote"})
    assert _code(promote) == PROMOTE_NEEDS_VARIANT_OF

    with pytest.raises(CapabilityValidationError) as bad_primary:
        parse({"primary": "sideways"})
    assert _code(bad_primary) == INVALID_DESTINATION

    with pytest.raises(CapabilityValidationError) as not_object:
        parse(["variant_of"])
    assert _code(not_object) == INVALID_DESTINATION


def test_bare_generation_id_resolves_its_primary_variant():
    context = resolve_variant(_client(), "project-1", parse({"variant_of": "generation-1"}))
    assert context == {
        "generation_id": "generation-1",
        "expected_version": 4,
        "source_variant_id": "variant-primary",
        "source_object_id": PRIMARY_DIGEST,
        "primary_policy": "preserve",
    }


def test_explicit_variant_resolves_that_variant_and_promotes():
    context = resolve_variant(
        _client(),
        "project-1",
        parse(
            {
                "variant_of": {"generation_id": "generation-1", "variant_id": "variant-source"},
                "primary": "promote",
            }
        ),
    )
    assert context["source_variant_id"] == "variant-source"
    assert context["source_object_id"] == DIGEST
    assert context["primary_policy"] == "promote"


def test_unknown_generation_and_variant_refuse_with_codes():
    with pytest.raises(CapabilityPreconditionError) as missing:
        resolve_variant(_client(), "project-1", parse({"variant_of": "generation-9"}))
    assert _code(missing) == UNKNOWN_GENERATION

    with pytest.raises(CapabilityPreconditionError) as variant:
        resolve_variant(
            _client(),
            "project-1",
            parse({"variant_of": {"generation_id": "generation-1", "variant_id": "nope"}}),
        )
    assert _code(variant) == UNKNOWN_VARIANT


def test_other_project_refuses_with_code():
    with pytest.raises(CapabilityPreconditionError) as other:
        resolve_variant(
            _client(owners={"generation-1": "project-2"}),
            "project-1",
            parse({"variant_of": "generation-1"}),
        )
    assert _code(other) == OTHER_PROJECT


def test_no_lineage_resolves_to_none():
    assert resolve_variant(_client(), "project-1", parse({})) is None
    assert resolve_variant(_client(), "project-1", Destination()) is None

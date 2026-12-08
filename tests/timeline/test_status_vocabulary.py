"""Tests for astrid.core.timeline.status_vocabulary (plan 126, TS-2).

A status record is ``{id, label, colour, renders, description}``. Built-ins
are fixed; a project adds its own in the timeline ``meta`` namespace and a
pack declares its own in ``extensions.timeline.statuses``. A custom id must
carry the ``x-`` extension prefix, following the element role pattern.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from astrid.core.timeline.status_vocabulary import (
    BUILTIN_STATUSES,
    StatusVocabularyError,
    load_status_vocabulary,
    parse_status_entry,
)


def _meta_document(*entries: dict) -> dict:
    return {"meta": {"astrid": {"statuses": list(entries)}}}


class TestBuiltins:
    def test_builtin_statuses_present(self) -> None:
        vocabulary = load_status_vocabulary()

        assert {record.id for record in vocabulary.records()} == {
            "output",
            "reference",
            "previs",
            "guide",
            "draft",
        }
        assert {record.id for record in BUILTIN_STATUSES} == {
            "output",
            "reference",
            "previs",
            "guide",
            "draft",
        }

    def test_only_output_renders(self) -> None:
        vocabulary = load_status_vocabulary()

        assert vocabulary.renders("output") is True
        for status_id in ("reference", "previs", "guide", "draft"):
            assert vocabulary.renders(status_id) is False

    def test_builtin_records_carry_every_field(self) -> None:
        for record in BUILTIN_STATUSES:
            assert set(record.to_dict()) == {
                "id",
                "label",
                "colour",
                "renders",
                "description",
            }
            assert record.label
            assert record.colour
            assert record.description


class TestProjectEntries:
    def test_project_entry_from_meta_loads(self) -> None:
        vocabulary = load_status_vocabulary(
            _meta_document(
                {
                    "id": "x-temp-vo",
                    "label": "Temp VO",
                    "colour": "#2563eb",
                    "renders": True,
                    "description": "Temporary voiceover; ships in the export.",
                }
            )
        )

        record = vocabulary.require("x-temp-vo")
        assert record.label == "Temp VO"
        assert record.colour == "#2563eb"
        assert record.renders is True
        assert record.description == "Temporary voiceover; ships in the export."
        assert vocabulary.renders("x-temp-vo") is True

    def test_meta_mapping_directly_loads(self) -> None:
        vocabulary = load_status_vocabulary(
            {"astrid": {"statuses": [{"id": "x-mood", "renders": False}]}}
        )

        assert vocabulary.require("x-mood").renders is False

    def test_custom_entry_defaults_do_not_render(self) -> None:
        vocabulary = load_status_vocabulary(_meta_document({"id": "x-notes"}))

        record = vocabulary.require("x-notes")
        assert record.renders is False
        assert record.label == "x-notes"
        assert record.colour == ""


class TestExtensionRule:
    def test_unprefixed_custom_id_is_refused(self) -> None:
        with pytest.raises(StatusVocabularyError, match="x-"):
            load_status_vocabulary(_meta_document({"id": "temp-vo"}))

    def test_unprefixed_unknown_id_is_refused_when_parsed(self) -> None:
        with pytest.raises(StatusVocabularyError, match="x-"):
            parse_status_entry({"id": "bogus"})

    def test_bare_prefix_is_refused(self) -> None:
        with pytest.raises(StatusVocabularyError):
            parse_status_entry({"id": "x-"})

    def test_unknown_status_is_refused_with_allowed_list(self) -> None:
        vocabulary = load_status_vocabulary()

        with pytest.raises(StatusVocabularyError, match="output"):
            vocabulary.require("bogus")
        with pytest.raises(StatusVocabularyError):
            vocabulary.require("x-undeclared")


class TestPackEntries:
    def test_pack_declared_entry_loads(self) -> None:
        pack = {
            "id": "mask-tools",
            "extensions": {
                "timeline": {
                    "statuses": [
                        {
                            "id": "x-mask-guide",
                            "label": "Mask guide",
                            "colour": "#9333ea",
                            "renders": False,
                            "description": "Mask reference; never ships.",
                        }
                    ]
                }
            },
        }

        vocabulary = load_status_vocabulary(packs=[pack])

        record = vocabulary.require("x-mask-guide")
        assert record.label == "Mask guide"
        assert record.renders is False

    def test_pack_unprefixed_custom_id_is_refused(self) -> None:
        pack = {
            "id": "mask-tools",
            "extensions": {"timeline": {"statuses": [{"id": "mask-guide"}]}},
        }

        with pytest.raises(StatusVocabularyError, match="x-"):
            load_status_vocabulary(packs=[pack])

    def test_pack_definition_object_entry_loads(self) -> None:
        from astrid.core.pack.definition import PackDefinition

        pack = PackDefinition(
            id="mask-tools",
            name="Mask tools",
            version="1.0.0",
            root=Path("/tmp/mask-tools"),
            manifest_path=Path("/tmp/mask-tools/pack.yaml"),
            metadata={},
            extensions={"timeline": {"statuses": [{"id": "x-mask-guide", "renders": True}]}},
        )

        vocabulary = load_status_vocabulary(packs=[pack])

        assert vocabulary.renders("x-mask-guide") is True


class TestConflicts:
    def test_conflicting_declarations_are_refused(self) -> None:
        with pytest.raises(StatusVocabularyError, match="x-temp-vo"):
            load_status_vocabulary(
                _meta_document({"id": "x-temp-vo", "renders": True}),
                packs=[
                    {
                        "id": "vo-pack",
                        "extensions": {
                            "timeline": {"statuses": [{"id": "x-temp-vo", "renders": False}]}
                        },
                    }
                ],
            )

    def test_identical_redeclaration_coalesces(self) -> None:
        vocabulary = load_status_vocabulary(
            _meta_document({"id": "x-temp-vo", "renders": True}),
            packs=[
                {
                    "id": "vo-pack",
                    "extensions": {
                        "timeline": {"statuses": [{"id": "x-temp-vo", "renders": True}]}
                    },
                }
            ],
        )

        assert [r.id for r in vocabulary.records()].count("x-temp-vo") == 1

    def test_non_bool_renders_is_refused(self) -> None:
        with pytest.raises(StatusVocabularyError, match="renders"):
            parse_status_entry({"id": "x-temp-vo", "renders": "yes"})

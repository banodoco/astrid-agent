"""Workflow output cardinality: every declared final sink is admitted, one selector each."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from astrid.sdk.generation import _declared_output_intent


def _sink(node_id, output_type="SaveAudio", **fields):
    return SimpleNamespace(node_id=node_id, output_type=output_type, name=None,
                           artifact_kind=None, mime_type=None, filename_prefix=None,
                           expected_cardinality=None, **fields)


def _workflow(*outputs):
    return SimpleNamespace(outputs=tuple(outputs))


def _selectors(intent):
    return [(selector["selector"], selector["ordinal"], selector["variant_key"], selector["required"])
            for selector in intent["groups"][0]["selectors"]]


def test_two_sinks_are_admitted_as_primary_and_variant_on_one_port():
    intent = _declared_output_intent(
        _workflow(_sink("4"), _sink("5")), modality="audio",
        metadata={"model": "sam-audio-separate", "mode": "workflow"})
    assert intent == {
        "version": 1, "modality": "audio", "partial_success_policy": "reject",
        "groups": [{"group_key": "main", "selectors": [
            {"selector": "main-0", "ordinal": 0, "variant_key": "original", "required": True},
            {"selector": "main-1", "ordinal": 1, "variant_key": "variant-1", "required": True},
        ]}],
        "metadata": {"model": "sam-audio-separate", "mode": "workflow"},
    }


def test_single_sink_keeps_the_one_primary_selector():
    assert _selectors(_declared_output_intent(_workflow(_sink("9")), modality="image", metadata={})) == [
        ("main-0", 0, "original", True),
    ]


@pytest.mark.parametrize("outputs", [
    (),
    (_sink(None, "PreviewImage"),),
    (_sink("9"), _sink(None, "PreviewImage")),
])
def test_only_outputs_with_a_node_id_are_declared_sinks(outputs):
    assert _selectors(_declared_output_intent(_workflow(*outputs), modality="video", metadata={})) == [
        ("main-0", 0, "original", True),
    ]


def test_three_sinks_keep_declaration_order():
    workflow = _workflow(_sink("7"), _sink("9"), _sink("8"))
    assert _selectors(_declared_output_intent(workflow, modality="image", metadata={})) == [
        ("main-0", 0, "original", True),
        ("main-1", 1, "variant-1", True),
        ("main-2", 2, "variant-2", True),
    ]

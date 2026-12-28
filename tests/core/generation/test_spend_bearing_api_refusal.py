"""Plan 146 ``DP-3``: host-side pre-dispatch refusal of spend-bearing partner/API classes.

Every class in VibeComfy's generated ``SPEND_BEARING_API_CLASSES`` (the
``comfy_api_nodes.*`` partner/API nodes) must be refused before any local or
Modal submission, offer a human/operator-only fix, and keep its emitted
``then_argv`` a read-only preview so following it can never turn the refusal
into a live paid call.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from astrid.core.generation import node_approvals as approvals
from astrid.core.generation.preflight import GenerationReadinessError
from vibecomfy.node_packs import SPEND_BEARING_API_CLASSES

RETRY = ["astrid", "generate", "workflow", "workflow.py", "--placement", "managed"]


def _workflow(*class_types):
    return SimpleNamespace(nodes={f"node{index}": SimpleNamespace(class_type=name)
                                  for index, name in enumerate(class_types)})


def _refuse(workflow, **kwargs):
    with pytest.raises(GenerationReadinessError) as caught:
        approvals.refuse_spend_bearing_api_classes(workflow, **kwargs)
    return caught.value


def test_the_gate_scans_the_generated_set():
    """The refusal reads VibeComfy's generated set, not a hand-maintained literal."""
    assert isinstance(SPEND_BEARING_API_CLASSES, frozenset) and SPEND_BEARING_API_CLASSES
    assert approvals.spend_bearing_api_classes_for_workflow is not None


def test_every_spend_bearing_class_is_refused_before_dispatch():
    assert SPEND_BEARING_API_CLASSES
    for name in sorted(SPEND_BEARING_API_CLASSES):
        error = _refuse(_workflow("CheckpointLoaderSimple", name),
                        placement_class="local", retry_argv=RETRY)
        payload = error.to_envelope()
        assert payload["status"] == "blocked"
        assert payload["issues"][0]["code"] == "spend_bearing_api_class"
        assert payload["issues"][0]["details"]["class_types"] == [name]


@pytest.mark.parametrize("placement", ["local", "attached", "runpod"])
def test_clean_core_workflow_passes(placement):
    assert approvals.refuse_spend_bearing_api_classes(
        _workflow("CheckpointLoaderSimple", "KSampler", "SaveImage"),
        placement_class=placement, retry_argv=RETRY) is None


def test_refusal_is_human_only_and_the_retry_stays_read_only():
    name = sorted(SPEND_BEARING_API_CLASSES)[0]
    error = _refuse(_workflow(name), placement_class="local",
                    retry_argv=[*RETRY, "--consent", "code", "--dry-run"], entry={"id": "mine"})
    payload = error.to_envelope()
    assert payload["status"] == "blocked"
    fix = payload["fixes"][0]
    assert fix["who"] == "human" and "argv" not in fix
    assert name in fix["instruction"]["step"]
    then = fix["instruction"]["then_argv"]
    # The retry is the caller's own invocation, with no consent token to replay.
    assert then[:3] == ["astrid", "generate", "workflow"]
    assert "--consent" not in then and "code" not in then
    assert then.count("--dry-run") == 1


def test_retry_appends_one_dry_run_when_the_caller_named_none():
    name = sorted(SPEND_BEARING_API_CLASSES)[0]
    then = _refuse(_workflow(name), placement_class="runpod",
                   retry_argv=RETRY).to_envelope()["fixes"][0]["instruction"]["then_argv"]
    assert then == [*RETRY, "--dry-run"]
    assert "--consent" not in then


def test_authorize_nodes_refuses_spend_bearing_before_any_consent():
    name = sorted(SPEND_BEARING_API_CLASSES)[0]
    with pytest.raises(GenerationReadinessError) as caught:
        approvals.authorize_nodes([], placement_class="local", retry_argv=RETRY,
                                  workflow=_workflow(name))
    assert caught.value.readiness["issues"][0]["code"] == "spend_bearing_api_class"


def test_authorize_nodes_ignores_a_workflow_of_core_classes_only():
    # No workflow (or a clean one) keeps the pre-existing consent contract intact.
    assert approvals.authorize_nodes([], placement_class="local", retry_argv=RETRY) == []
    assert approvals.authorize_nodes([], placement_class="local", retry_argv=RETRY,
                                     workflow=_workflow("KSampler")) == []

"""WS-17 wording at the joined public preview transport.

The SAM receipt supplies independently recorded structured input. Synthetic
conflict/protection cases exercise only the existing message projection; they
are not producer, installation, or apply witnesses. The actual CLI negative
controls and exact golden equality remain in test_requirements_preview.py.
"""
from __future__ import annotations

import copy
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from astrid.core.generation import requirements


# Replaces the retired Release 17 deferral text (Lead ruling #2449 7683642196):
# apply now exists, and the preview still names what changes the target.
BOUNDARY = ("This preview is read-only. Only --apply with the exact digest of an approved "
            "plan changes the target, and apply refuses while this issue remains.")


def _case():
    receipt = json.loads((Path(__file__).parent / "fixtures" /
                          "sam.requirements-dry-run.expected.json").read_text(encoding="utf-8"))
    value = receipt["plan"]
    args = SimpleNamespace(add=list(value["inputs"]["add"]),
                           add_model=list(value["inputs"]["add_models"]), consent=[])
    source = Path(receipt["fixes"][5]["instruction"]["then_argv"][3])
    return receipt, value, args, source


def _project(value, args, source, code, **kwargs):
    before = copy.deepcopy(value)
    issues, fixes = requirements._readiness(value, args, source, **kwargs)
    assert value == before
    issue, = [item for item in issues if item["details"]["gap"]["code"] == code]
    fix, = [item for item in fixes if item["id"] in issue["fix_ids"]]
    assert issue["severity"] == "error"
    assert fix["scope"] == "read_only" and "argv" not in fix
    retry = fix["instruction"]["then_argv"]
    assert retry[:4] == ["astrid", "generate", "requirements", str(source)]
    assert "--apply" not in retry
    assert BOUNDARY in fix["instruction"]["step"]
    assert "Release 17" not in fix["instruction"]["step"]
    return issue, fix


def test_requirements_unreviewed_pack_copy():
    receipt, value, args, source = _case()
    issue, fix = _project(value, args, source, "node_code_unapproved")
    node, = [item for item in value["requirements"] if item["kind"] == "node"]
    assert issue["code"] == "needs_consent"
    assert issue["message"] == "No matching reviewed pin or approval is shown for this exact node pack."
    assert issue["details"] == receipt["issues"][5]["details"]
    assert fix["who"] == "human"
    assert fix["instruction"]["then_argv"] == receipt["fixes"][5]["instruction"]["then_argv"]
    step = fix["instruction"]["step"]
    assert node["node"]["repo"] + "@" + node["node"]["commit"] in step
    assert node["recipe_sha256"] in step
    assert value["target"]["placement_class"] + " target" in step
    assert "Review the declared dependencies." in step


def test_requirements_needs_approval_is_read_only():
    _, value, args, source = _case()
    node, = [item for item in value["requirements"] if item["kind"] == "node"]
    assert node["approval"]["state"] == "needs_approval"
    assert node["approval"]["runtime_grant"] == "not_observed"
    issue, fix = _project(value, args, source, "node_code_unapproved")
    assert issue["code"] == "needs_consent" and fix["who"] == "human"
    step = fix["instruction"]["step"]
    assert "Approval is required before installing or loading this code." in step
    assert "If installed or loaded, third-party code can access files, credentials and network available to the target process." in step
    assert "Dependencies may be resolved at install time." in step
    code = "code=" + node["approval"]["consent_code"]
    assert "recheck the preview with " + code in step
    assert "matching the code is not proof of human approval, a saved approval or a Runtime grant" in step
    assert "Otherwise stop." in step
    assert fix["instruction"]["then_argv"][-2:] == ["--consent", code]


@pytest.mark.parametrize("code", ["conflicting_node_refs", "node_target_conflict"])
def test_requirements_conflicting_pin_copy(code):
    _, value, args, source = _case()
    node, = [item for item in value["requirements"] if item["kind"] == "node"]
    repo = node["node"]["repo"]
    gap = {"code": code, "state": "blocked", "who": "human", "requirement": node["id"]}
    value["gaps"] = [gap]
    if code == "conflicting_node_refs":
        args.add = [repo + "@main", repo + "@" + node["node"]["commit"]]
    issue, fix = _project(value, args, source, code)
    assert issue["code"] == "pin_conflict"
    assert issue["details"]["gap"] == gap
    assert fix["who"] == "human"
    step = fix["instruction"]["step"]
    assert "do not reuse consent after changes" in step
    retry = fix["instruction"]["then_argv"]
    assert "--consent" not in retry
    if code == "conflicting_node_refs":
        assert issue["message"] == "Node pack source declarations conflict or are invalid."
        assert "Choose one compatible source pin and recipe per node pack." in step
        assert [retry[i + 1] for i, part in enumerate(retry) if part == "--add"] == args.add
    else:
        assert issue["message"] == "The selected target has a node pack conflict."
        assert "Leave the conflicting destination intact." in step
        assert "Check whether it is a checkout" in step
        assert "Keep the existing checkout." not in step
        assert "choose a separate suitable target" in step


def test_requirements_model_conflict_copy_with_reconciliation():
    _, value, args, source = _case()
    model, = [item for item in value["requirements"] if item["kind"] == "model"]
    gap = {"code": "model_destination_conflict", "state": "blocked",
           "who": "human", "requirement": model["id"]}
    value["gaps"] = [gap]
    report = {"kind": "models", "rows": [], "runnable": False, "selection_required": True}
    issue, fix = _project(value, args, source, gap["code"], model_evidence=report)
    assert issue["code"] == "pin_conflict" and issue["details"]["gap"] == gap
    assert issue["details"]["reconciliation"] == report
    assert fix["who"] == "human" and fix["details"] == {
        "selection_required": True, "runnable": False, "reconciliation_ref": fix["id"],
    }
    step = fix["instruction"]["step"]
    assert "Resolve the conflicting source or destination." in step
    assert "Do not replace existing files automatically." in step
    assert "do not reuse consent after changes" in step
    assert "--consent" not in fix["instruction"]["then_argv"]


def test_requirements_protected_change_copy():
    _, value, args, source = _case()
    node, = [item for item in value["requirements"] if item["kind"] == "node"]
    value["target"]["owner"] = "human"
    gap = {"code": "human_environment_change", "state": "blocked",
           "who": "human", "requirement": node["id"]}
    value["gaps"] = [gap]
    issue, fix = _project(value, args, source, gap["code"])
    assert issue["code"] == "protected_change"
    assert issue["message"] == "A potential change to a protected or unverified environment is blocked."
    assert issue["details"]["gap"] == gap and fix["who"] == "human"
    step = fix["instruction"]["step"]
    assert "Verify the target and its ownership." in step
    assert "Leave any existing node pack and dependencies intact." in step
    assert "choose a separate suitable target, then preview again" in step
    assert "This is not permission to override protection." in step
    assert "rolled back" not in step and "nothing changed" not in step
    assert "--consent" not in fix["instruction"]["then_argv"]


@pytest.mark.parametrize("owner", ["human", None], ids=["human", "unknown"])
def test_requirements_observed_checkout_protection_copy(owner):
    _, value, args, source = _case()
    node, = [item for item in value["requirements"] if item["kind"] == "node"]
    value["target"]["owner"] = owner
    node["observed"].update(state="present", repo=node["node"]["repo"],
                            commit=node["node"]["commit"], dirty=False)
    gap = {"code": "human_environment_change", "state": "blocked",
           "who": "human", "requirement": node["id"]}
    value["gaps"] = [gap]
    issue, fix = _project(value, args, source, gap["code"])
    assert issue["code"] == "protected_change"
    assert issue["details"]["gap"] == gap and fix["who"] == "human"
    step = fix["instruction"]["step"]
    if owner == "human":
        assert issue["message"] == "A potential change affecting the observed checkout on the user-owned target is blocked."
        assert "Keep the observed checkout intact and leave any existing dependencies unchanged." in step
    else:
        assert issue["message"] == "A potential change to a protected or unverified environment is blocked."
        assert "Verify the target and its ownership." in step
        assert "Leave any existing node pack and dependencies intact." in step
        assert "user-owned target" not in issue["message"]
    assert "This is not permission to override protection." in step
    assert "--consent" not in fix["instruction"]["then_argv"]


@pytest.mark.parametrize("present", [True, False, None], ids=["present", "absent", "unknown"])
def test_requirements_install_py_copy(present):
    _, value, args, source = _case()
    node, = [item for item in value["requirements"] if item["kind"] == "node"]
    if present is False:
        node["source_tree"]["install_py"] = {"present": False, "run": False}
    elif present is None:
        node["source_tree"] = None
    else:
        assert node["source_tree"]["install_py"]["present"] is True
    assert node["action"]["install_py"] == "never"
    _, fix = _project(value, args, source, "node_code_unapproved")
    step = fix["instruction"]["step"]
    assert "Astrid will not run install.py, even with a matching code." in step
    assert "Review any extra setup separately." in step
    assert "contains install.py" not in step and "No install.py found" not in step

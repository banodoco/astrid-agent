"""Generic helper proof; host integration is a separately authorized seam."""
import copy

import pytest

from astrid.core.execution.build_commitment import retain_context, verify_output_commitments
from astrid.core.execution.host_errors import HostError


def proposal():
    return {"version": 1, "namespace": "fixture.example", "digest": "sha256:" + "a" * 64,
            "output_roles": ["video", "audio"]}


def outputs(context):
    rows = []
    for role in context.output_roles:
        returned = context.for_role(role)
        returned["computed_digest"] = returned.pop("expected_digest")
        rows.append({"output_role": role, "build_commitment": returned})
    return rows


def test_absent_opt_in_preserves_behavior():
    assert retain_context({}, task_id="", attempt_id="") is None
    verify_output_commitments(None, [{"arbitrary_existing_output": True}])


def test_retained_context_is_independent_of_mutable_proposal():
    spec = {"build_commitment": proposal()}
    context = retain_context(spec, task_id="task-a", attempt_id="attempt-a")
    spec["build_commitment"]["digest"] = "sha256:" + "b" * 64
    spec["build_commitment"]["output_roles"].append("substitute")
    assert context.digest == "sha256:" + "a" * 64
    assert context.output_roles == ("video", "audio")
    verify_output_commitments(context, outputs(context))


@pytest.mark.parametrize("field,value", [
    ("version", True), ("namespace", ""), ("digest", "sha256:" + "A" * 64),
    ("output_roles", []), ("output_roles", ["video", "video"]),
])
def test_invalid_opt_in_is_refused(field, value):
    value_proposal = proposal()
    value_proposal[field] = value
    with pytest.raises(HostError):
        retain_context({"build_commitment": value_proposal}, task_id="task", attempt_id="attempt")


@pytest.mark.parametrize("field,value", [
    ("task_id", "task-b"), ("attempt_id", "attempt-b"), ("output_role", "audio"),
    ("computed_digest", "sha256:" + "b" * 64), ("namespace", "fixture.other"),
    ("version", True),
])
def test_substituted_output_is_refused(field, value):
    context = retain_context({"build_commitment": proposal()}, task_id="task-a", attempt_id="attempt-a")
    rows = outputs(context)
    rows[0]["build_commitment"][field] = value
    with pytest.raises(HostError):
        verify_output_commitments(context, rows)


@pytest.mark.parametrize("change", ["missing", "duplicate", "missing-return", "outer-role"])
def test_missing_or_duplicate_output_binding_is_refused(change):
    context = retain_context({"build_commitment": proposal()}, task_id="task-a", attempt_id="attempt-a")
    rows = outputs(context)
    if change == "missing":
        rows.pop()
    elif change == "duplicate":
        rows[1] = copy.deepcopy(rows[0])
    elif change == "missing-return":
        del rows[0]["build_commitment"]
    else:
        rows[0]["output_role"] = "substitute"
    with pytest.raises(HostError):
        verify_output_commitments(context, rows)


def test_retry_keeps_admission_but_refuses_previous_attempt_return():
    spec = {"build_commitment": proposal()}
    first = retain_context(spec, task_id="task-a", attempt_id="attempt-a")
    retry = retain_context(spec, task_id="task-a", attempt_id="attempt-b")
    assert retry.digest == first.digest
    with pytest.raises(HostError):
        verify_output_commitments(retry, outputs(first))
    verify_output_commitments(retry, outputs(retry))


def test_optional_build_transport_accepts_proposal_and_preserves_old_default():
    from astrid.core.generation.workflows import BuildTransport, build_transport

    assert build_transport({}) == BuildTransport()
    assert BuildTransport().build_commitment is None
    transport = BuildTransport(build_commitment=proposal())
    assert build_transport({"transport": transport}) is transport
    with pytest.raises(ValueError, match="invalid build commitment"):
        build_transport({"transport": BuildTransport(build_commitment={"digest": "unsealed"})})

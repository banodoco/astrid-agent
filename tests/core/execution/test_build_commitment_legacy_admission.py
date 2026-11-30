"""Optional retention preserves legacy admission and rejects present bad envelopes."""
from __future__ import annotations

import pytest

from astrid.core.execution.generic_host import HostError
from tests.core.execution.test_build_commitment_host import _creative_uploads, _host_task


@pytest.mark.parametrize(
    "authority",
    [None, False, 0, [], "", "not-an-authority"],
    ids=["null", "false", "zero", "empty-list", "empty-string", "string"],
)
def test_present_malformed_authority_refuses_before_dispatch(tmp_path, monkeypatch, authority):
    host, runtime, task = _host_task(tmp_path, opted=False)
    task["task"]["spec"]["spec"]["authority_context"] = authority
    dispatched = []
    dispatch = host._run_command_definition

    def observe_dispatch(*args, **kwargs):
        dispatched.append(True)
        return dispatch(*args, **kwargs)

    monkeypatch.setattr(host, "_run_command_definition", observe_dispatch)
    with pytest.raises(HostError, match="build commitment requires an authority object"):
        host.run_task(task, lease_token="lease-a")
    assert dispatched == []
    assert runtime.settlements == [] and len(runtime.failures) == 1
    assert runtime.failures[0][3]["retryable"] is False
    assert _creative_uploads(runtime) == []


@pytest.mark.parametrize(
    "spec",
    [None, False, 0, [], "", {"spec": []}, {"spec": "not-a-spec"}],
    ids=["null", "false", "zero", "empty-list", "empty-string", "nested-list", "nested-string"],
)
def test_present_malformed_spec_refuses_before_dispatch(tmp_path, monkeypatch, spec):
    host, runtime, task = _host_task(tmp_path, opted=False)
    task["task"]["spec"] = spec
    dispatched = []
    dispatch = host._run_command_definition

    def observe_dispatch(*args, **kwargs):
        dispatched.append(True)
        return dispatch(*args, **kwargs)

    monkeypatch.setattr(host, "_run_command_definition", observe_dispatch)
    with pytest.raises(HostError, match="immutable spec envelope"):
        host.run_task(task, lease_token="lease-a")
    assert dispatched == []
    assert runtime.settlements == [] and len(runtime.failures) == 1
    assert runtime.failures[0][3]["retryable"] is False
    assert _creative_uploads(runtime) == []


@pytest.mark.parametrize("proposal", [None, False, {}, [], ""],
                         ids=["null", "false", "empty-object", "empty-list", "empty-string"])
def test_present_malformed_commitment_refuses_before_publication(tmp_path, proposal):
    host, runtime, task = _host_task(tmp_path)
    task["task"]["spec"]["spec"]["authority_context"]["build_commitment"] = proposal
    with pytest.raises(HostError, match="invalid build commitment proposal"):
        host.run_task(task, lease_token="lease-a")
    assert runtime.settlements == [] and len(runtime.failures) == 1
    assert runtime.failures[0][3]["retryable"] is False
    assert _creative_uploads(runtime) == []
    assert not any(b"CREATIVE_WRITTEN" in row["data"] for row in runtime.uploaded_objects.values())


@pytest.mark.parametrize("authority", [{}, {"unrelated": "admitted-metadata"}], ids=["empty", "unrelated"])
def test_valid_authority_without_commitment_preserves_dispatch(tmp_path, authority):
    host, runtime, task = _host_task(tmp_path, opted=False)
    task["task"]["spec"]["spec"]["authority_context"] = authority
    host.run_task(task, lease_token="lease-a")
    assert len(runtime.settlements) == 1 and runtime.failures == []
    output = next(row for row in runtime.settlements[0][2]["outputs"] if row.get("role") == "result")
    assert output["provenance"]["observed_context"] is None
    assert "build_commitment" not in output["provenance"]
    assert len(_creative_uploads(runtime)) == 1

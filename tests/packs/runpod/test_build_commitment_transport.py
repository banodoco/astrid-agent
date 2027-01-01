"""The real machine-job serializer carries optional host build authority.

The existing machine fixture replaces only the provider and pod transport;
claim, job serialization, shipping, fetch and release use production code.
"""
from __future__ import annotations

from dataclasses import replace

import pytest

from astrid.core.execution.build_commitment import _prepare_build_execution, retain_context
from astrid.core.execution.machine_run import run_on_machine
from astrid.core.generation.local_job import read_job
from tests.packs.runpod import test_machine as machine_fixtures

case = machine_fixtures.case
lease_selection_case = machine_fixtures.lease_selection_case
machine_case = machine_fixtures.machine_case
retained = machine_fixtures.retained
small_lease = machine_fixtures.small_lease
sources = machine_fixtures.sources


@pytest.mark.parametrize("enabled", [False, True], ids=["absent", "admitted"])
def test_machine_job_serializer_preserves_optional_current_build_context(machine_case, enabled):
    fixture = machine_case
    machine_fixtures._claim_machine(fixture)
    job = fixture.job()
    context = retain_context({"build_commitment": {
        "version": 1, "namespace": "fixture.build.v1", "digest": "sha256:" + "a" * 64,
        "output_roles": ["vibecomfy_run:0"],
    }} if enabled else {}, task_id=job.task_id, attempt_id=job.attempt_id)
    original_inputs = dict(job.inputs)
    prepared = _prepare_build_execution(context, job.inputs)
    job = replace(job, inputs=prepared)
    try:
        run_on_machine(fixture.machine, job, destination=job.scratch / "outputs",
                       cancelled=lambda: False, sleep=lambda seconds: None)
        # This is the exact JSON written by RunPodMachine._start and shipped
        # through its digest-checked upload, retained locally after pod reset.
        serialized = read_job(job.scratch / "machine" / "job.json")
        assert serialized["schema"] == "astrid.machine-job.v1"
        assert serialized["task_identity"] == job.task_id
        assert serialized["attempt_identity"] == job.attempt_id
        assert "build_execution_context" not in original_inputs
        assert "build_execution_context" not in serialized["inputs"]
        if enabled:
            assert serialized["execution"]["build_execution_context"] == context.for_role("vibecomfy_run:0")
        else:
            assert prepared == original_inputs
            assert "build_execution_context" not in serialized["execution"]
        assert any(path.endswith("/job-inputs.tar") for path in fixture.pod.put_log)
        assert fixture.read()["lease"]["state"] == "idle"
    finally:
        fixture.host.release()

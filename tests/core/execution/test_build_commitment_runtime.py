"""An H3 proposal survives real Runtime storage, restart and claim readback."""
from __future__ import annotations

import copy

from astrid.core.execution.build_commitment import (
    freeze_proposal_authority,
    retain_context,
    verify_output_commitments,
)
from tests.helpers.admitted_build import admitted_build  # noqa: F401 - fixture
from tests.helpers.steerable_motion import import_module


def test_real_runtime_reopens_build_authority_and_binds_the_current_claim(admitted_build, steerable_motion_host, tmp_path):
    from runtime_protocol.service import RuntimeService
    from runtime_protocol.store import RealmStore

    stages = import_module(steerable_motion_host, "generation.stages")
    _, state = admitted_build
    proposal = stages.build_commitment_proposal(state)
    expected = copy.deepcopy(proposal)
    authority = freeze_proposal_authority(None, proposal)
    capability, worker = "fixture.build-commitment", "build-commitment-worker"
    definition_digest = "sha256:" + "a" * 64
    root = tmp_path / "realm"
    RealmStore.initialize(root).close()
    service = RuntimeService(root)
    try:
        service.register_capability({"capability_id": capability, "definition_digest": definition_digest})
        service.register_executor({"executor_id": worker, "capabilities": [capability],
                                   "runtime_epoch": service.health()["runtime_epoch"]},
                                  idempotency_key="register-before-reopen")
        admitted = service.create_task({
            "capability_id": capability, "capability_digest": definition_digest,
            "schema_version": "1", "input_object_ids": [],
            "spec": {"authority_context": authority}, "idempotency_key": "admit-build-commitment",
        }, enforce_readiness=True)
        task_id = admitted["task"]["id"]
    finally:
        service.close()

    # Neither a caller's proposal nor its submitted mapping is the authority
    # after admission. Reopen the database before examining or claiming it.
    proposal["digest"] = "sha256:" + "b" * 64
    authority["build_commitment"]["output_roles"].append("substituted:1")
    service = RuntimeService(root)
    try:
        reloaded = service.task(task_id)["task"]
        assert reloaded["spec"]["spec"]["authority_context"]["build_commitment"] == expected
        service.register_executor({"executor_id": worker, "capabilities": [capability],
                                   "runtime_epoch": service.health()["runtime_epoch"]},
                                  idempotency_key="register-after-reopen")
        claim = service.claim_next({"executor_id": worker, "capability_ids": [capability],
                                    "runtime_epoch": service.health()["runtime_epoch"]},
                                   idempotency_key="claim-after-reopen")
        assert claim["task_id"] == task_id
        claimed = claim["spec"]["spec"]["authority_context"]
        assert claimed["build_commitment"] == expected
        retained = retain_context(claimed, task_id=claim["task_id"], attempt_id=claim["attempt_id"])
        claimed["build_commitment"]["digest"] = "sha256:" + "c" * 64
        computed = stages.verify_build_execution_context(state, retained.for_role("vibecomfy_run:0"))
        assert computed["computed_digest"] == expected["digest"]
        assert computed["task_id"] == task_id and computed["attempt_id"] == claim["attempt_id"]
        verify_output_commitments(retained, [{"output_role": "vibecomfy_run:0", "build_commitment": computed}])
    finally:
        service.close()

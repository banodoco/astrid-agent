"""A reusable engine binds the current deployment separately for each build."""
import pytest

from astrid.core.execution.build_commitment import freeze_proposal_authority, retain_context
from astrid.core.generation import baked_object_info as baked
from astrid.core.generation.engine_facts import comfyui_facts
from astrid.core.generation.placement import paid_request_sha256


def test_engine_facts_bind_the_current_image_before_approval(tmp_path, monkeypatch):
    monkeypatch.setattr(baked, "BAKED_DIR", tmp_path)
    binder = comfyui_facts().bind_deployment_seal
    assert callable(binder)
    raw = {"version": 1, "namespace": "steerable_motion.build.v1",
           "digest": "sha256:" + "01" * 32, "output_roles": ["vibecomfy_run:0"]}
    assert binder(raw) == raw
    first, second = "sha256:" + "ab" * 32, "sha256:" + "cd" * 32
    baked.write_baked_manifest(tmp_path / baked.MANIFEST_NAME, object_info_sha256=first)
    local = binder(raw)
    assert local == baked.bind_object_info(raw, object_info_sha256=first)
    with baked.deployment_seal_handoff(second):
        other = binder(raw)
    assert other == baked.bind_object_info(raw, object_info_sha256=second)
    assert binder(raw) == local
    assert "object_info_sha256" not in raw and raw["digest"] == "sha256:" + "01" * 32

    approvals = set()
    for proposal in (raw, local, other):
        authority = freeze_proposal_authority(None, proposal)
        context = retain_context(authority, task_id="t", attempt_id="a")
        assert context.digest == proposal["digest"]
        approvals.add(paid_request_sha256(
            policy={"lifecycle": "per_call", "paid": True}, metadata={}, execution={},
            files={"python": "a" * 64, "companion": "b" * 64, "source": "c" * 64},
            build_commitment=authority["build_commitment"]))
    assert len(approvals) == 3

    (tmp_path / baked.MANIFEST_NAME).write_text("{}", encoding="utf-8")
    with pytest.raises(baked.BakedManifestError):
        binder(raw)

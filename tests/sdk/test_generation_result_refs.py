"""The synchronous projection keeps Runtime identities after spool cleanup."""
from types import SimpleNamespace

import pytest

from astrid.core.generation.backends.base import GenerationResult
from astrid.sdk.results import InvocationResult, _reconstruct_generation_result


def terminal(*, ok=True):
    source = {'digest': 'sha256:' + 'a' * 64, 'sha256': 'a' * 64,
              'bytes': 17, 'filename': 'original.py'}
    settings = {'object_id': 'sha256:' + 'b' * 64, 'sha256': 'b' * 64,
                'bytes': 23, 'filename': 'executed-api.json'}
    association = {'association_id': 'assoc-manifest', 'output_port': 'result_manifest',
                   'object_id': 'sha256:' + 'c' * 64, 'filename': 'managed-generation-result.json'}
    log_output = {'role': 'log', 'variant_key': 'engine', 'filename': 'engine.log',
                  'media_type': 'text/plain', 'size_bytes': 10, 'digest': 'sha256:' + 'd' * 64}
    artifact_output = {'role': 'artifact', 'variant_key': 'preview', 'filename': 'preview.png',
                       'media_type': 'image/png', 'size_bytes': 20, 'digest': 'sha256:' + 'e' * 64}
    settled = {'manifest_ref': association['object_id'], 'inputs': {'effective_settings': settings},
               'manifest_path': '/deleted/spool/result.json',
               'outputs': [log_output, artifact_output]}
    task = {'task_id': 'task-1', 'state': 'succeeded' if ok else 'failed',
            'spec': {'inputs': {'source': source}}, 'result': settled}
    result = InvocationResult('vibecomfy.run', 'executor', 'command', ok,
                              kernel_task_id='task-1', error=None if ok else {'message': 'producer failed'},
                              raw_result={'task': task, 'managed_outputs': [association]})
    return SimpleNamespace(result=result, source=source, settings=settings, association=association,
                           log_output=log_output)


def test_terminal_projection_uses_task_manifest_and_input_refs():
    fixture = terminal()
    result = _reconstruct_generation_result(fixture.result)
    assert result.task_id == 'task-1'
    assert result.manifest_ref == fixture.association['object_id']
    assert result.result_manifest == fixture.association
    assert result.source_ref == fixture.source
    assert result.effective_settings_ref == fixture.settings
    assert '/deleted/spool' not in str(result.to_dict())
    assert GenerationResult.from_dict(result.to_dict()) == result


def test_success_json_projects_only_task_log_outputs_and_roundtrips():
    fixture = terminal()
    result = _reconstruct_generation_result(fixture.result)
    serialized = result.to_dict()
    assert serialized['logs'] == [fixture.log_output]
    assert GenerationResult.from_dict(serialized) == result


def test_manifest_association_alone_is_a_durable_projection():
    fixture = terminal()
    del fixture.result.raw_result['task']['result']['manifest_ref']
    result = _reconstruct_generation_result(fixture.result)
    assert result.manifest_ref == fixture.association['object_id']
    assert result.result_manifest['association_id'] == 'assoc-manifest'


def test_runtime_manifest_ref_object_is_projected_as_a_durable_digest():
    fixture = terminal()
    del fixture.result.raw_result['task']['result']['manifest_ref']
    fixture.result.raw_result['task']['result']['payload'] = {'manifest_ref': {
        'object_id': fixture.association['object_id'], 'size': 321,
    }}
    result = _reconstruct_generation_result(fixture.result)
    assert result.manifest_ref == fixture.association['object_id']
    assert result.result_manifest['association_id'] == 'assoc-manifest'


def test_failed_readback_keeps_manifest_and_input_refs_on_exception():
    fixture = terminal(ok=False)
    with pytest.raises(Exception, match='producer failed') as caught:
        _reconstruct_generation_result(fixture.result)
    assert caught.value.task_id == 'task-1'
    assert caught.value.manifest_ref == fixture.association['object_id']
    assert caught.value.source_ref == fixture.source
    assert caught.value.effective_settings_ref == fixture.settings


def test_unassociated_staged_settings_are_not_public_object_refs():
    fixture = terminal()
    fixture.result.raw_result['task']['result']['inputs']['effective_settings'] = {
        'sha256': 'b' * 64, 'bytes': 23, 'filename': 'api.json', 'path': '/deleted/api.json'}
    result = _reconstruct_generation_result(fixture.result)
    assert result.effective_settings_ref is None


def test_runtime_nested_spec_and_associated_refs_drop_spool_locators():
    fixture = terminal()
    raw = fixture.result.raw_result
    raw['task']['spec'] = {'input_object_ids': [fixture.source['digest']],
                           'spec': raw['task']['spec']}
    raw['managed_outputs'][0]['path'] = '/deleted/spool/result.json'
    raw['task']['result']['inputs']['effective_settings'] = {
        **fixture.settings, 'path': '/deleted/spool/settings.json'}
    result = _reconstruct_generation_result(fixture.result)
    assert result.source_ref == fixture.source
    assert result.effective_settings_ref == fixture.settings
    assert '/deleted/spool' not in str(result.to_dict())


def test_runtime_unprefixed_cas_refs_keep_their_original_identity():
    fixture = terminal()
    fixture.source['digest'] = 'a' * 64
    fixture.settings['object_id'] = 'b' * 64
    fixture.association['object_id'] = 'c' * 64
    fixture.result.raw_result['task']['result']['manifest_ref'] = 'c' * 64
    result = _reconstruct_generation_result(fixture.result)
    assert result.manifest_ref == 'c' * 64
    assert result.result_manifest['object_id'] == 'c' * 64
    assert result.source_ref == fixture.source
    assert result.effective_settings_ref == fixture.settings


def test_opted_in_workflow_evidence_is_read_only_from_authenticated_settled_manifest():
    import hashlib
    import json
    from astrid.core.generation.workflows import seal_hook_evidence

    authority = {"task_id": "task-1", "attempt_id": "attempt-1", "primary_output_sha256": "a" * 64}
    contract = {"capability": "fixture.view.v1", "max_bytes": 4096}
    evidence = seal_hook_evidence({"view": {"request_digest": "b" * 64}},
        capability=contract["capability"], max_bytes=contract["max_bytes"], authority=authority)
    managed = {"task_id": "task-1", "attempt_id": "attempt-1", "outputs": [
        {"ordinal": 0, "sha256": "a" * 64}], "evidence": {"producer": {
            "workflow_hook_evidence_required": contract, "workflow_hook_evidence": evidence}}}
    manifest_digest = hashlib.sha256(json.dumps(managed, sort_keys=True, separators=(",", ":"),
                                               ensure_ascii=False).encode()).hexdigest()
    association = {"output_port": "result_manifest", "object_id": "sha256:" + manifest_digest}
    settled_manifest = {"managed_generation_result": managed,
                        "producer_hook_evidence_required": contract}
    primary = {"output_port": "vibecomfy_run", "ordinal": 0, "role": "artifact",
               "sha256": "a" * 64, "task_id": "task-1", "attempt_id": "attempt-1"}
    association.update(task_id="task-1", attempt_id="attempt-1")
    result = InvocationResult("vibecomfy.run", "executor", "command", True,
        kernel_task_id="task-1", kernel_attempt_id="attempt-1", raw_result={"task": {
            "task_id": "task-1", "attempt_id": "attempt-1", "state": "succeeded",
            "result": {"result_manifest": association,
                       "payload": {"manifest": settled_manifest}}},
            "managed_outputs": [association, primary]})

    reconstructed = _reconstruct_generation_result(result)
    carried = reconstructed.manifest["_producer_hook_evidence"]
    assert carried["authority"] == authority
    assert carried["value"] == {"view": {"request_digest": "b" * 64}}
    assert carried["sha256"] == evidence["sha256"]

    original_task = result.raw_result["task"]["task_id"]
    result.raw_result["task"]["task_id"] = "other-task"
    with pytest.raises(Exception, match="task or attempt"):
        _reconstruct_generation_result(result)
    result.raw_result["task"]["task_id"] = original_task
    result.raw_result["task"]["attempt_id"] = "other-attempt"
    with pytest.raises(Exception, match="task or attempt"):
        _reconstruct_generation_result(result)
    result.raw_result["task"]["attempt_id"] = "attempt-1"
    result.raw_result["managed_outputs"][1]["sha256"] = "f" * 64
    with pytest.raises(Exception, match="primary output is not associated"):
        _reconstruct_generation_result(result)
    result.raw_result["managed_outputs"][1]["sha256"] = "a" * 64

    # A coordinated replacement of the evidence envelope and its inline CAS
    # pointer is not authority to replace the retained Runtime association.
    from copy import deepcopy
    altered = deepcopy(managed)
    altered["evidence"]["producer"]["workflow_hook_evidence"] = seal_hook_evidence(
        {"view": {"request_digest": "c" * 64}}, capability=contract["capability"],
        max_bytes=contract["max_bytes"], authority=authority)
    altered_digest = hashlib.sha256(json.dumps(altered, sort_keys=True, separators=(",", ":"),
                                               ensure_ascii=False).encode()).hexdigest()
    settled = result.raw_result["task"]["result"]
    settled["payload"]["manifest"]["managed_generation_result"] = altered
    settled["result_manifest"] = {**association, "object_id": "sha256:" + altered_digest}
    with pytest.raises(Exception, match="manifest associations disagree"):
        _reconstruct_generation_result(result)
    settled["result_manifest"] = association
    settled["payload"]["manifest"]["managed_generation_result"] = managed

    managed["evidence"]["producer"]["workflow_hook_evidence"]["value"]["view"]["request_digest"] = "c" * 64
    result.raw_result["task"]["result"]["payload"]["manifest"]["managed_generation_result"] = managed
    with pytest.raises(Exception, match="integrity|authenticated"):
        _reconstruct_generation_result(result)

    result.raw_result["task"]["result"]["payload"]["manifest"] = {
        "producer_hook_evidence_required": contract}
    with pytest.raises(Exception, match="evidence is unavailable"):
        _reconstruct_generation_result(result)


def test_nested_task_manifest_with_missing_opted_in_evidence_fails_closed():
    contract = {"capability": "fixture.view.v1", "max_bytes": 4096}
    managed = {"task_id": "task-1", "attempt_id": "attempt-1", "outputs": [
        {"ordinal": 0, "sha256": "a" * 64}], "evidence": {"producer": {
            "workflow_hook_evidence_required": contract}}}
    from hashlib import sha256
    import json
    digest = sha256(json.dumps(managed, sort_keys=True, separators=(",", ":"),
                            ensure_ascii=False).encode()).hexdigest()
    association = {"output_port": "result_manifest", "object_id": "sha256:" + digest}
    result = InvocationResult("vibecomfy.run", "executor", "command", True,
        kernel_task_id="task-1", kernel_attempt_id="attempt-1", raw_result={"task": {
            "task_id": "task-1", "attempt_id": "attempt-1", "state": "succeeded",
            "result": {"result_manifest": association,
                       "payload": {"manifest": {"managed_generation_result": managed,
                                                  "producer_hook_evidence_required": contract}}}}})
    with pytest.raises(Exception, match="evidence is unavailable"):
        _reconstruct_generation_result(result)


def test_unassociated_private_workflow_evidence_cannot_enter_generation_projection():
    fixture = terminal()
    fixture.result.raw_result["task"]["result"]["payload"] = {
        "manifest": {"_producer_hook_evidence": {"value": {"view": {"untrusted": True}}}}
    }
    with pytest.raises(Exception, match="not authenticated by the settled result"):
        _reconstruct_generation_result(fixture.result)

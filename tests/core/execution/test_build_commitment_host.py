"""Actual host dispatch and publication under an optional build admission."""
from __future__ import annotations

import json

import pytest

from astrid.core.execution.generic_host import GenericPackHost, HostError
from tests.test_generic_host import FakeRuntime


def _proposal():
    return {"version": 1, "namespace": "fixture.build", "digest": "sha256:" + "a" * 64,
            "output_roles": ["answer:0"]}


def _host_task(tmp_path, *, mutation="none", fail_after=False, opted=True):
    pack = tmp_path / "fixture"
    pack.mkdir()
    program = """
import hashlib, json, sys
from pathlib import Path
out = Path(sys.argv[1])
out.mkdir(parents=True, exist_ok=True)
job = json.loads(sys.argv[2])
context = job.get('execution_context')
returned = dict(context or {})
if context is not None:
    returned['computed_digest'] = returned.pop('expected_digest')
mutation = sys.argv[3]
if mutation == 'digest':
    returned['computed_digest'] = 'sha256:' + 'b' * 64
elif mutation in ('task_id', 'attempt_id', 'namespace', 'output_role'):
    returned[mutation] = 'substituted'
elif mutation == 'version':
    returned['version'] = True
payload = out / 'answer.txt'
payload.write_bytes(b'creative-candidate')
row = {'name': 'answer', 'path': 'answer.txt', 'ordinal': 0, 'role': 'result',
       'is_primary': True, 'content_hash': 'sha256:' + hashlib.sha256(payload.read_bytes()).hexdigest(),
       'bytes': payload.stat().st_size, 'provenance': {'observed_context': context}}
if context is not None and mutation != 'missing':
    row['provenance']['build_commitment'] = returned
if mutation == 'outer_role':
    row['ordinal'] = 1
(out / 'manifest.json').write_text(json.dumps({'schema_version': 1, 'kind': 'fixture',
    'inputs': {}, 'outputs': [row], 'created': 'test', 'warnings': []}))
print('CREATIVE_WRITTEN', flush=True)
if sys.argv[4] == 'true':
    raise RuntimeError('deliberate producer failure after writing evidence')
"""
    manifest = {
        "schema_version": 1, "id": "test.build", "name": "Build custody fixture", "kind": "external",
        "version": "1.0", "command": {"argv": ["{python_exec}", "-c", program, "{out}",
                                                   "{after_outputs_job}", mutation, str(fail_after).lower()]},
        "inputs": [{"name": "after_outputs_job", "type": "string", "required": True}],
        "outputs": [{"name": "answer", "type": "file", "artifact_type": "text/plain"}],
        "metadata": {"output_result_manifest": True, "resource_keys": ["cpu"]},
    }
    (pack / "executor.yaml").write_text(json.dumps(manifest))
    runtime = FakeRuntime()
    host = GenericPackHost(pack_roots=[tmp_path], client=runtime, attempt_root=tmp_path / "attempt")
    host.discover()
    host.register()
    spec = {"inputs": {"after_outputs_job": json.dumps({"entry": "fixture", "inputs": {}, "files": {}})}}
    if opted:
        spec["authority_context"] = {"build_commitment": _proposal()}
    task = {"task": {"id": "task-a", "capability": "test.build", "project_id": "demo",
                     "attempt_id": "attempt-a", "fence": 1, "spec": {"spec": spec}}}
    runtime.tasks["task-a"] = task
    return host, runtime, task


def _creative_uploads(runtime):
    return [row for row in runtime.uploaded_objects.values() if row["data"] == b"creative-candidate"]


def test_host_retains_admitted_context_before_dispatch_and_preserves_output_provenance(tmp_path, monkeypatch):
    host, runtime, task = _host_task(tmp_path)
    dispatch = host._run_command_definition

    def mutate_caller_then_dispatch(*args, **kwargs):
        task["task"]["spec"]["spec"]["authority_context"]["build_commitment"]["digest"] = "sha256:" + "b" * 64
        return dispatch(*args, **kwargs)

    monkeypatch.setattr(host, "_run_command_definition", mutate_caller_then_dispatch)
    host.run_task(task, lease_token="lease-a")
    assert len(runtime.settlements) == 1 and runtime.failures == []
    output = next(row for row in runtime.settlements[0][2]["outputs"] if row.get("role") == "result")
    provenance = output["provenance"]
    assert provenance["observed_context"] == {
        "version": 1, "namespace": "fixture.build", "expected_digest": "sha256:" + "a" * 64,
        "task_id": "task-a", "attempt_id": "attempt-a", "output_role": "answer:0",
    }
    assert provenance["build_commitment"]["computed_digest"] == "sha256:" + "a" * 64
    assert len(_creative_uploads(runtime)) == 1


@pytest.mark.parametrize("mutation", ["missing", "digest", "task_id", "attempt_id", "namespace", "output_role", "version", "outer_role"])
@pytest.mark.parametrize("fail_after", [False, True], ids=["success-path", "terminal-evidence-path"])
def test_host_refuses_unbound_creative_outputs_on_every_publication_path(tmp_path, mutation, fail_after):
    host, runtime, task = _host_task(tmp_path, mutation=mutation, fail_after=fail_after)
    with pytest.raises(HostError):
        host.run_task(task, lease_token="lease-a")
    assert runtime.settlements == []
    assert len(runtime.failures) == 1
    assert any(b"CREATIVE_WRITTEN" in row["data"] for row in runtime.uploaded_objects.values())
    assert _creative_uploads(runtime) == []
    assert not any(row.get("role") == "result" for row in runtime.failures[0][3].get("outputs", []))


def test_matching_terminal_evidence_keeps_its_admitted_build_identity(tmp_path):
    host, runtime, task = _host_task(tmp_path, fail_after=True)
    with pytest.raises(HostError):
        host.run_task(task, lease_token="lease-a")
    assert runtime.settlements == [] and len(runtime.failures) == 1
    output = next(row for row in runtime.failures[0][3]["outputs"] if row.get("role") == "result")
    assert output["provenance"]["build_commitment"]["computed_digest"] == "sha256:" + "a" * 64
    assert len(_creative_uploads(runtime)) == 1


def test_absent_commitment_keeps_existing_dispatch_and_settlement(tmp_path):
    host, runtime, task = _host_task(tmp_path, opted=False)
    host.run_task(task, lease_token="lease-a")
    assert len(runtime.settlements) == 1 and runtime.failures == []
    output = next(row for row in runtime.settlements[0][2]["outputs"] if row.get("role") == "result")
    assert output["provenance"]["observed_context"] is None
    assert "build_commitment" not in output["provenance"]
    assert len(_creative_uploads(runtime)) == 1

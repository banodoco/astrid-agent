"""Plan 55 LS-15: the fast lane is taken through the retained generation child.

The VibeComfy pack's per-target session only spans jobs inside the retained
generation child (LS-8, ``ASTRID_GENERATION_SESSION=1``). This drives the real
``GenerationSessionMixin`` host and the real worker process
(``generic_host_worker --generation-session``) with two jobs on one pack action
that consults ``fast_lane`` exactly as the VibeComfy local-server run does, and
proves the second job takes the fast lane: no re-prepare and no schema read.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
import yaml

from astrid.core.execution.generic_host import GenericPackHost
from astrid.core.pack import loader as pack_loader
from astrid.packs.vibecomfy import fast_lane

#: A pack action that uses the fast lane the way the VibeComfy run action does:
#: take this target's session, read the node list once, and prepare the facts
#: once — then writes what it observed beside the job's output.
ACTION = (
    "import json, os\n"
    "from pathlib import Path\n"
    "def run(value='default', workflow='wf-1', out=''):\n"
    "    from astrid.packs.vibecomfy.fast_lane import PreparedFacts, resident_session\n"
    "    lane = resident_session('stand-in-comfy')\n"
    "    reads = {'n': 0}\n"
    "    def read():\n"
    "        reads['n'] += 1\n"
    "        return {'AstridFixture': {'input': {'required': {}}}}\n"
    "    evidence = {'resident': os.environ.get('ASTRID_GENERATION_SESSION'),\n"
    "                'lane_present': lane is not None}\n"
    "    if lane is not None:\n"
    "        key = lane.key(workflow=workflow, inputs={'value': value})\n"
    "        held = lane.lookup(key)\n"
    "        evidence['held_object_info'] = held is not None and held.object_info is not None\n"
    "        lane.surface_for(key, read)\n"
    "        prepared = {'n': 0}\n"
    "        def prepare():\n"
    "            prepared['n'] += 1\n"
    "            return PreparedFacts(prepared_identity='tpl-1')\n"
    "        facts, record = lane.run(key, prepare=prepare, execute=lambda held: [])\n"
    "        evidence.update(reads=reads['n'], prepares=prepared['n'], lane=record.lane,\n"
    "                        fast_lane_runs=lane.fast_lane_runs, full_path_runs=lane.full_path_runs,\n"
    "                        prepared_identity=facts.prepared_identity, outputs=list(record.outputs))\n"
    "    Path(out).mkdir(parents=True, exist_ok=True)\n"
    "    Path(out, 'evidence.json').write_text(json.dumps(evidence), encoding='utf-8')\n"
    "    return evidence\n"
)

DECLARATION = {
    "description": "An action that consults the fast lane.",
    "invocation": {"kind": "python", "path": "actions/render.py", "function": "run"},
    "inputs": [
        {"name": "value", "type": "string", "required": False, "default": "default"},
        {"name": "workflow", "type": "string", "required": False, "default": "wf-1"},
        {"name": "out", "type": "string", "required": False, "default": ""},
    ],
    "outputs": {},
    "metadata": {"adapter_family": "cpu", "resource_keys": ["cpu"], "project_scope": "optional"},
}


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path):
    monkeypatch.setenv("ASTRID_SOURCE_STATE", str(tmp_path / "absent-state.json"))
    monkeypatch.delenv("ASTRID_PACKS_PATH", raising=False)
    # A direct call to this test is not the retained child; the child sets it itself.
    monkeypatch.delenv(fast_lane.RESIDENT_ENV, raising=False)
    # The probe pack lives inside this test's own bundled-packs root, so the
    # inventory judges it bundled and its action may import the pack under test.
    monkeypatch.setattr(pack_loader, "packs_root", lambda: tmp_path / "packs")


def _pack(tmp_path: Path):
    """One pack whose action consults the fast lane, admitted like any other."""
    root = tmp_path / "packs" / "ls15lane"
    source = root / "actions" / "render.py"
    source.parent.mkdir(parents=True)
    source.write_text(ACTION)
    (root / "pack.yaml").write_text(yaml.safe_dump({
        "schema_version": 3, "id": "ls15lane", "name": "Ls15 Fast Lane", "version": "1.0.0",
        "pack_api": "2.0", "actions": {"render": DECLARATION}}))
    host = GenericPackHost(pack_roots=[root], executor_id="ls15-owner")
    assert [record.id for record in host.discover()] == ["ls15lane.render"]
    definition, admission = host.admit(capability_kind="executor", capability_id="ls15lane.render")
    return root, host, definition, admission


def _job(definition, admission, attempt: Path, value: str, workflow: str) -> dict:
    """The per-invocation worker payload, as ``invoke_capability`` builds it."""
    return {
        "remotion_host_fd": None,
        "capability_kind": "executor",
        "capability_id": "ls15lane.render",
        "request": {"inputs": {"value": value, "workflow": workflow, "out": str(attempt / "outputs")},
                    "out": str(attempt / "outputs"), "project": "demo",
                    "project_was_auto_resolved": True, "python_exec": sys.executable,
                    "verbose": True, "dry_run": False, "invocation": "runtime"},
        "definition": definition,
        "admission": admission,
        "result_path": str(attempt / ".astrid-capability-result.json"),
        "log_dir": str(attempt),
    }


def _run_job(host, definition, admission, attempt: Path, value: str, workflow: str, invocation_id: str):
    manager = host.managed_tool_session
    token = manager.admit(capability_id="vibecomfy.run", invocation_id=invocation_id)
    result = host.invoke_generation_session(
        token, _job(definition, admission, attempt, value, workflow), timeout=120)
    manager.settle(token, result_evidence={
        "generation": token.generation, "binding_identity": list(token.binding_identity),
        "token_id": token.token_id, "invocation_id": token.invocation_id})
    return result


def _prepare(host, root: Path, tmp_path: Path) -> None:
    host.prepare_generation_session(
        owner_dir=tmp_path / "owner", root=root, python=sys.executable,
        source_digest="source-1", config_digest="config-1",
        readiness_timeout=60.0, release_timeout=30.0)


def test_the_second_job_on_the_retained_child_takes_the_fast_lane(tmp_path):
    root, host, definition, admission = _pack(tmp_path)
    try:
        _prepare(host, root, tmp_path)
        first = _run_job(host, definition, admission, tmp_path / "attempts" / "one", "one", "wf-1", "job-1")
        second = _run_job(host, definition, admission, tmp_path / "attempts" / "two", "two", "wf-1", "job-2")
    finally:
        host.shutdown()

    # One retained interpreter served both jobs: no second Python process.
    assert first.process_id == second.process_id
    one, two = first.payload["action_result"], second.payload["action_result"]
    assert one["resident"] == "1" and one["lane_present"] is True

    # The first job ran the full path: one schema read, one preparation. The
    # session held nothing for this key when it started (the run path's own
    # "was this the fast lane?" predicate).
    assert (one["lane"], one["reads"], one["prepares"]) == ("full", 1, 1)
    assert one["held_object_info"] is False
    assert one["full_path_runs"] == 1 and one["fast_lane_runs"] == 0

    # The second job with the same key took the fast lane: no schema read and no
    # preparation of its own, and the facts the first job left are what it used.
    assert two["lane"] == "fast", "the second job must not prepare again"
    assert (two["reads"], two["prepares"]) == (0, 0), "the second job must not re-read or re-prepare"
    assert two["held_object_info"] is True
    assert two["prepared_identity"] == "tpl-1"
    assert two["full_path_runs"] == 1 and two["fast_lane_runs"] == 1

    # Both jobs still produced their own valid output and their own record.
    for attempt in ("one", "two"):
        evidence = json.loads((tmp_path / "attempts" / attempt / "outputs" / "evidence.json").read_text())
        assert evidence["outputs"] == []


def test_a_changed_workflow_identity_takes_the_full_path_again(tmp_path):
    """A different workflow identity is a different key: the child prepares again."""
    root, host, definition, admission = _pack(tmp_path)
    try:
        _prepare(host, root, tmp_path)
        _run_job(host, definition, admission, tmp_path / "attempts" / "one", "one", "wf-1", "job-1")
        changed = _run_job(host, definition, admission, tmp_path / "attempts" / "two", "one", "wf-2", "job-2")
    finally:
        host.shutdown()

    result = changed.payload["action_result"]
    assert result["lane"] == "full" and result["prepares"] == 1 and result["reads"] == 1
    assert result["full_path_runs"] == 2 and result["fast_lane_runs"] == 0
    assert result["held_object_info"] is False  # a new key holds nothing, so this job re-read


def test_a_per_job_process_has_no_session(monkeypatch):
    """Outside the retained child nothing is held: today's full path is kept."""
    monkeypatch.delenv(fast_lane.RESIDENT_ENV, raising=False)
    assert fast_lane.resident_session("stand-in-comfy") is None

    monkeypatch.setenv(fast_lane.RESIDENT_ENV, "1")
    session = fast_lane.resident_session("stand-in-comfy")
    assert session is not None and session.target == "stand-in-comfy"
    assert fast_lane.resident_session("stand-in-comfy") is session

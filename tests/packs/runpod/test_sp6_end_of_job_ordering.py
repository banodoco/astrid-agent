"""Plan 54 SP-6: a warm job's result is its admitted task's settlement, and nothing else.

The card: *ordering at the end of a job* — only filesystem and realm clean-up may
follow the result, and success is never reported before the job's own settlement.

Over the resident route (SP-3) the machine's job is an *admission*: the pod's own
pack host admits the task, serves it from its retained child and writes the job's
``result.json`` from the admitted task's terminal record
(``astrid.packs.runpod.admitted_job.result_document``). The job's shell command exits
zero as soon as that file exists — whether the task completed, settled ``failed``, or
never settled at all because the host did not answer within the transport deadline or
the Runtime refused the admission.

These tests drive the real machine (``RunPodMachine.start``/``poll``/``fetch``/
``release``) over the repo's ``machine_case`` pod double, write the pod's report with
the production helpers the pod host itself uses, and pin that only ``completed`` is a
result: a failed or unknown settlement is refused *before* any output is installed and
before the pod is kept warm for the next job, and the machine never starts a second job
for it (SP-42: an unknown outcome is reconciled, never resubmitted).

The cold route is unchanged by design: there the job's own process writes its result
and a failed run is already signalled by the job's exit code.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import replace
from types import SimpleNamespace

import pytest

from astrid.core.execution.machine_run import run_on_machine
from astrid.packs.runpod import admitted_job, remote_placement as rp
from astrid.packs.runpod import machine as rm

from tests.packs.runpod.test_generation_preparation import retained as retained  # noqa: F401
from tests.packs.runpod.test_machine import _claim_machine, machine_case as machine_case  # noqa: F401
from tests.packs.runpod.test_remote_placement import sources as sources  # noqa: F401
from tests.packs.runpod.test_target_selection import case as case  # noqa: F401
from tests.packs.runpod.test_warm_session import (  # noqa: F401
    lease_selection_case as lease_selection_case, small_lease as small_lease,
)

#: One complete retained-generation tuple: the job's own admission names the pod
#: host's warm child, so ``RunPodMachine.start`` ships the admission command.
SESSION = {
    "root": "/opt/astrid", "python": "/opt/astrid/venv/bin/python",
    "owner_dir": "/root/astrid/generation-owner", "source_digest": "source-1",
    "config_digest": "config-1", "readiness_timeout": 60.0, "release_timeout": 30.0,
    "capability_id": "sp6.render", "capability_digest": "c" * 64,
    "input_object_ids": ["value-1"], "project_id": "demo",
}

_RUN_ROOT = re.compile(r"([^\s\"';]*)/job\.json")


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class _PodSettlement:
    """The pod host's own settlement record for the job, and the report it is echoed in.

    ``document`` is the file the pod host writes (the production writers below), so a
    test steers exactly what the controller can read back.
    """

    def __init__(self) -> None:
        self.starts: list[str] = []
        self.run_root: str | None = None
        self.document = admitted_job.result_document(
            "task-1", {"status": "completed", "result": {"value": "one"},
                       "outputs": [{"name": "answer"}], "error": None})

    def failed(self, error: str) -> None:
        self.document = admitted_job.result_document(
            "task-1", {"status": "failed", "result": None, "outputs": [], "error": error})

    def unsettled(self, error: str) -> None:
        """The host never observed the task: the outcome is unknown, never a result."""
        self.document = admitted_job.failed_result("task-1", error, status="unknown")


@pytest.fixture
def warm_case(machine_case, tmp_path, monkeypatch):
    """One warm job on the real machine, with a steerable pod-side settlement."""
    c = machine_case
    _claim_machine(c)
    settlement = _PodSettlement()
    original = c.pod.job_start

    def job_start(command, *, job_id):
        if admitted_job.FRAME_SUFFIX not in command:
            return original(command, job_id=job_id)  # bootstrap, preparation and reset jobs
        root = _RUN_ROOT.search(command).group(1)
        settlement.run_root = root
        out = f"{root}/out"
        receipt = {"outputs": [{"path": "artifacts/cpu.png", "name": "take", "role": "result",
                                "is_primary": True, "content_hash": "sha256:" + _sha(b"png-bytes"),
                                "bytes": len(b"png-bytes")}]}
        tree = {f"{out}/artifacts/cpu.png": b"png-bytes",
                f"{out}/manifest.json": json.dumps(receipt).encode()}
        c.pod.files.update(tree)
        files = {path[len(out) + 1:]: {"sha256": _sha(data), "size": len(data)}
                 for path, data in tree.items()}
        body = json.dumps({"schema_version": 1, "files": files}, sort_keys=True, indent=2) + "\n"
        c.pod.files[f"{out}/{rp.MANIFEST_NAME}"] = body.encode()
        # The pod host's settlement record, serialized by production's own writer, and
        # the report line the job's command echoes it in.
        landing = admitted_job.write_result(tmp_path / "pod-result.json", settlement.document)
        c.pod.files[f"{root}/result.json"] = landing.read_bytes()
        report = f"{rp.RESULT_MARK}{landing.read_text(encoding='utf-8').strip()}\n{rp.MANIFEST_MARK}{_sha(body.encode())}\n"
        directory = f"/workspace/.astrid-jobs/{job_id}"
        c.pod.files[f"{directory}/stdout"] = report.encode()
        c.pod.files[f"{directory}/stderr"] = b""
        c.pod.jobs[job_id] = 0
        c.pod.publish_return_archive(root, report)
        settlement.starts.append(job_id)
        return {"id": job_id, "dir": directory}

    monkeypatch.setattr(c.pod, "job_start", job_start)
    base = c.job()
    job = replace(base, policy={**base.policy, rm.GENERATION_SESSION_KEY: dict(SESSION)})
    assert rm.retained_generation_session(job.policy) == SESSION
    return SimpleNamespace(case=c, job=job, settlement=settlement, output=job.scratch / "outputs")


def test_a_warm_job_whose_task_failed_is_never_reported_as_success(warm_case):
    """A failed settlement is this job's failure: nothing installed, nothing resubmitted."""
    warm = warm_case
    warm.settlement.failed("the run failed on the pod")

    with pytest.raises(rm.MachineError, match="did not complete") as refusal:
        run_on_machine(warm.case.machine, warm.job, destination=warm.output, cancelled=lambda: False)

    assert "the run failed on the pod" in str(refusal.value)
    assert list(warm.output.glob("**/*")) == []
    # One admission, one job: the machine never starts a second job for this attempt.
    assert len(warm.settlement.starts) == 1
    record = warm.case.read()
    # A verified failure keeps the machine warm through its own clean-up (the reset).
    assert record["lease"]["state"] == "idle"
    assert record["lease"]["last_job"]["outcome"] == "failed"
    assert warm.case.deletes == []
    # Only clean-up ran after the refusal, and it named this job's own folders.
    assert warm.case.pod.resets[-1]["ok"] is True
    assert warm.settlement.run_root in warm.case.pod.resets[-1]["dirs"]


def test_a_warm_job_whose_outcome_is_unknown_is_never_reported_as_success(warm_case):
    """An unobserved admission is reported unsettled, never as a result, and never retried."""
    warm = warm_case
    warm.settlement.unsettled("the admitted task did not settle within the transport deadline")

    with pytest.raises(rm.MachineError, match="did not settle") as refusal:
        run_on_machine(warm.case.machine, warm.job, destination=warm.output, cancelled=lambda: False)

    assert "never resubmit" in str(refusal.value)
    assert list(warm.output.glob("**/*")) == []
    assert len(warm.settlement.starts) == 1
    # The caller's receipt names a failure, not the result the pod never settled.
    assert warm.case.read()["lease"]["last_job"]["outcome"] == "failed"


def test_a_settled_warm_job_still_reports_its_result_and_verified_files(warm_case):
    """The gate accepts exactly what the pod host writes for a completed task."""
    warm = warm_case

    fetched = run_on_machine(warm.case.machine, warm.job, destination=warm.output, cancelled=lambda: False)

    assert fetched["result"] == warm.settlement.document
    assert fetched["result"]["ok"] is True and fetched["result"]["status"] == "completed"
    assert sorted(fetched["files"]) == ["artifacts/cpu.png", "manifest.json"]
    assert (warm.output / "artifacts" / "cpu.png").read_bytes() == b"png-bytes"
    assert json.loads((warm.output / "manifest.json").read_text(encoding="utf-8"))["outputs"][0]["name"] == "take"
    assert warm.case.read()["lease"]["state"] == "idle"

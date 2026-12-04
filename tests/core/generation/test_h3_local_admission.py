"""The job-file route retains the one H3 proposal before the run settles."""

import importlib
import json

import pytest

from tests.core.generation import test_h3_local_job


@pytest.mark.parametrize("prepared", [False, True], ids=["public-job", "controller-prepared-job"])
def test_legacy_job_context_is_host_admitted_and_labeled(tmp_path, monkeypatch, prepared):
    action = importlib.import_module("astrid.packs.vibecomfy.actions.run.run")
    after_outputs = action._after_outputs

    def checked_hook(serialized):
        job = json.loads(serialized)
        context = job["execution_context"]
        assert context["task_id"] and context["attempt_id"]
        assert context["output_role"] == "vibecomfy_run:0"
        assert context["expected_digest"].startswith("sha256:")
        finish = after_outputs(serialized)

        def verify(outputs):
            result = finish(outputs)
            commitment = result.build_commitments[context["output_role"]]
            assert commitment["computed_digest"] == context["expected_digest"]
            assert result.producer_evidence["local_admission"] == {
                "custody": "local-process", "admitted_by": "host",
                "native_bindings": {"seed": 987} if prepared else {},
            }
            return result

        return verify

    monkeypatch.setattr(action, "_after_outputs", checked_hook)
    test_h3_local_job.test_job_runs_h3_build_and_after_outputs_once_each(tmp_path, monkeypatch, prepared)


def test_claimed_h3_job_cannot_fall_back_to_local_admission(tmp_path):
    from astrid.core.generation.local_job import JobInputError, run_job

    job = tmp_path / "job.json"
    job.write_text(json.dumps({
        "schema": "astrid.machine-job.v1", "entry": "h3", "align": "check",
        "task_identity": "controller-job", "attempt_identity": "controller-attempt",
        "inputs": {}, "execution": {"python": "unused.py"},
    }))
    with pytest.raises(JobInputError, match="requires a complete trusted build execution context"):
        run_job("h3", job, tmp_path / "out")

"""Plan 54 SP-25: one execution path for the local host and the rented machine.

The row asks that "the same job run locally and on the fake machine executes the
same functions after dispatch (asserted by a shared trace)". Here one
``vibecomfy.run`` job runs twice against the same CPU ComfyUI stand-in:

* through the **local host** — ``astrid.packs.vibecomfy.local_job.run_owned_action``,
  the entry the App and the agent use on this machine; and
* through the **rented machine's dispatch** — the pack action's declared command
  entrypoint (``astrid.packs.vibecomfy.actions.run.run main``, the
  ``runtime_entrypoint`` of the ``vibecomfy.run`` executor in
  ``astrid/packs/vibecomfy/pack.yaml``), which is exactly the process the
  resident executor runs for a rented job.

Each run records the functions of the one execution path, in order, into the file
``ASTRID_EXECUTION_TRACE`` names; the test asserts the two traces are equal. Only
the transport differs: the local host calls the path in-process, the rented
machine reaches it through its worker.
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from astrid.packs.vibecomfy import local_job
from tests.core.generation.test_local_run_site import _install_owned_preparation_fixture
from tests.packs.vibecomfy.test_local_server_run import comfy  # noqa: F401  (CPU ComfyUI stand-in)


#: The one execution path's trace file, ``production_engine.EXECUTION_TRACE_ENV``.
TRACE_ENV = "ASTRID_EXECUTION_TRACE"


def _trace(path: Path) -> list[str]:
    if not path.is_file():
        return []
    return [line for line in path.read_text(encoding="utf-8").splitlines() if line]


def _machine_command(workflow: Path, out: Path, *, task: str, attempt: str, comfy_url: str) -> list[str]:
    """The ``vibecomfy.run`` job command, exactly as the machine's executor declares it.

    Mirrors ``astrid/packs/vibecomfy/pack.yaml``'s ``vibecomfy.run`` invocation
    (``python -m astrid.packs.vibecomfy.actions.run.run run ...``) with the
    host-supplied values the controller substitutes.
    """
    return [
        sys.executable, "-X", "utf8", "-m", "astrid.packs.vibecomfy.actions.run.run", "run",
        str(workflow),
        "--out", str(out),
        "--task-identity", task,
        "--attempt-identity", attempt,
        "--execution-identity", "-",
        "--readiness-profile-path", "-",
        "--readiness-profile-hash", "-",
        "--source-video", "",
        "--source-video-node", "99",
        "--source-video-widget", "video",
        "--managed-assets", "",
        "--workflow-inputs", "{}",
        "--after-outputs-job", "{}",
        "--comfy-url", comfy_url,
        "--comfy-output-dir", "",
    ]


def test_local_host_and_rented_machine_run_the_same_functions_after_dispatch(
        comfy, tmp_path, monkeypatch):  # noqa: F811
    local_trace = tmp_path / "local.trace"
    machine_trace = tmp_path / "machine.trace"

    # ---- The local host: the App's and the agent's own path, in-process. ----
    _install_owned_preparation_fixture(monkeypatch, tmp_path, comfy)
    monkeypatch.setenv(TRACE_ENV, str(local_trace))
    local_out = tmp_path / "local" / "out"
    local_job.run_owned_action(
        comfy.workflow, local_out, task_identity="task-sp25", attempt_identity="attempt-sp25",
        align="trust", workflow_inputs="{}",
    )

    # ---- The rented machine: the pack action's declared entrypoint, as its worker runs it. ----
    machine_out = tmp_path / "machine" / "out"
    machine_out.mkdir(parents=True)
    command = _machine_command(comfy.workflow, machine_out, task="task-sp25", attempt="attempt-sp25",
                               comfy_url=comfy.url)
    environment = {**os.environ, TRACE_ENV: str(machine_trace)}
    completed = subprocess.run(command, cwd=str(machine_out), env=environment,
                               capture_output=True, text=True, timeout=600)
    assert completed.returncode == 0, (completed.stdout, completed.stderr)

    local_steps, machine_steps = _trace(local_trace), _trace(machine_trace)
    # The trace is real: both transports ran the execution path and recorded it.
    assert local_steps, "the local host recorded no execution path"
    assert machine_steps, "the rented machine recorded no execution path"
    # The same functions, in the same order: only the transport differs.


    assert machine_steps == local_steps

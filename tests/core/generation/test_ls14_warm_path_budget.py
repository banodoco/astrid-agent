"""Plan 55 LS-14 (CPU): the standing CPU regression budget on the warm local path.

The card: "the budget test becomes a required check ... a pull request that adds
a process start or a poll to the warm path fails the check". This is that check's
CPU half, scoped to ``tests/``: one warm job — the second job on one target with
the same fast-lane key — is measured against the accepted budget in
:mod:`tests.helpers.local_speed_budget`, so an added process start, sleep, poll,
workflow compile or output hash pass is refused.

The harness is the offline attached stand-in (``tests/packs/vibecomfy/
test_local_server_run.py``): a loopback HTTP ComfyUI behind real sockets, with
non-loopback traffic refused. It exercises the real warm path — the pack's
``local_server`` profile, its held transport and the LS-15 fast-lane session —
with no network, no GPU and no product code changed.
"""
from __future__ import annotations

import importlib

import pytest

from tests.helpers.local_speed_budget import (
    REFERENCE,
    LocalSpeedMeter,
    WarmPathBudgetError,
    check_warm_budget,
)
from tests.packs.vibecomfy.test_local_server_run import comfy  # noqa: F401  (CPU stand-in ComfyUI)

pytestmark = pytest.mark.integration  # the pinned VibeComfy checkout's local run path


@pytest.fixture
def offline(monkeypatch):
    """Refuse every non-loopback connection, so the measured job is offline-safe.

    The repo's established pattern (``tests/integrations/test_runpod_slot_path_cpu.py``):
    the product degrades to a local answer instead of reaching the network.
    """
    import socket

    real_getaddrinfo, real_connect = socket.getaddrinfo, socket.socket.connect
    loopback = ("127.0.0.1", "localhost", "::1")

    def getaddrinfo(host, port, *args, **kwargs):
        if host in loopback:
            return real_getaddrinfo(host, port, *args, **kwargs)
        raise RuntimeError(f"network disabled: {host}")

    def connect(self, address):
        if isinstance(address, tuple) and address[0] in loopback:
            return real_connect(self, address)
        raise RuntimeError(f"network disabled: {address}")

    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    monkeypatch.setattr(socket.socket, "connect", connect)


@pytest.fixture(autouse=True)
def fresh_fast_lane():
    """A warm job is the *second* job on a target; start every test with no session."""
    from astrid.packs.vibecomfy import fast_lane

    lane = fast_lane.local_fast_lane()
    with lane._lock:
        lane._sessions.clear()
    yield
    with lane._lock:
        lane._sessions.clear()


def _run_local_job(comfy, tmp_path, number: int):  # noqa: F811
    """Run one attached job through the real warm path and return its manifest and root."""
    action = importlib.import_module("astrid.packs.vibecomfy.actions.run.run")
    out = tmp_path / f"attempt-{number}" / "outputs"
    manifest = action._run_and_settle(
        comfy.workflow, out, task_identity=f"task-{number}", attempt_identity=f"attempt-{number}",
        comfy_url=comfy.url, comfy_output_dir=str(comfy.output),
    )
    return manifest, out


def _assert_valid_job(manifest, out, number: int) -> None:
    """A budget the job did not run is vacuous: check a valid output and its record."""
    managed = manifest["managed_generation_result"]
    assert managed["task_id"] == f"task-{number}"
    result = next(row for row in manifest["outputs"] if row["role"] == "result")
    produced = out / result["path"]
    assert produced.is_file() and produced.stat().st_size > 0
    assert (out / manifest["managed_generation_result_path"]).is_file()


def _warm_counts(comfy, tmp_path, monkeypatch):  # noqa: F811
    """Run a full job, then a warm job under the meter; return the warm counts."""
    monkeypatch.setenv("ASTRID_GENERATION_SESSION", "1")
    first, first_out = _run_local_job(comfy, tmp_path, 0)
    _assert_valid_job(first, first_out, 0)

    meter = LocalSpeedMeter().install(monkeypatch, output_root=tmp_path)
    meter.reset()
    before = len(comfy.calls)
    second, second_out = _run_local_job(comfy, tmp_path, 1)
    return meter.counts(comfy.calls[before:]), second, second_out


def test_a_warm_job_with_the_same_key_stays_within_the_cpu_budget(comfy, tmp_path, monkeypatch, offline):  # noqa: F811
    """The warm job reuses the held facts, adds nothing, and still produces its result."""
    monkeypatch.setenv("ASTRID_GENERATION_SESSION", "1")
    first, first_out = _run_local_job(comfy, tmp_path, 0)
    _assert_valid_job(first, first_out, 0)

    meter = LocalSpeedMeter().install(monkeypatch, output_root=tmp_path)
    meter.reset()
    before = len(comfy.calls)
    warm, warm_out = _run_local_job(comfy, tmp_path, 1)
    requests = comfy.calls[before:]
    counts = meter.counts(requests)

    # The gate first: a warm job that added any process start, sleep, poll,
    # compile or hash pass is refused by name.
    check_warm_budget(counts)

    # The warm job adds nothing the plan counts. The one accepted process start
    # is VibeComfy's checkout revision probe (an LS-12 target), not Astrid's.
    assert counts.process_starts == REFERENCE["process_starts"]
    assert (counts.sleeps, counts.async_sleeps, counts.polls) == (0, 0, 0)
    assert counts.workflow_compiles == 0, "the warm job reuses the fast lane's conversion"
    assert counts.hash_passes_over_outputs == 0, "no second pass over the output bytes"

    # The job still ran: a valid output, a valid manifest and a job record.
    _assert_valid_job(warm, warm_out, 1)
    submissions = [path for method, path in ((row[0], row[1]) for row in requests) if (method, path) == ("POST", "/prompt")]
    assert submissions == ["/prompt"], "the warm job submits its prompt exactly once"
    assert counts.requests_by_path.get("GET /view?filename=astrid_2.png&subfolder=&type=output") == 1

    # The fast-lane session recorded the two jobs' lanes: full, then fast.
    from astrid.packs.vibecomfy import fast_lane

    session = fast_lane.local_fast_lane().session_for(target=comfy.url)
    assert [record.lane for record in session.records] == ["full", "fast"]
    assert session.surface_reuses >= 1, "the warm job reused a held node list"


def test_the_budget_refuses_an_added_process_start_on_the_warm_path(comfy, tmp_path, monkeypatch, offline):  # noqa: F811
    """A candidate that adds one process start to the warm path fails the check."""
    import subprocess

    from astrid.packs.vibecomfy import local_server_engine

    real_preflight = local_server_engine._live_preflight

    def start_a_process(*args, **kwargs):
        subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, cwd=tmp_path, check=False)
        return real_preflight(*args, **kwargs)

    monkeypatch.setattr(local_server_engine, "_live_preflight", start_a_process)
    counts, _, _ = _warm_counts(comfy, tmp_path, monkeypatch)

    assert counts.process_starts == REFERENCE["process_starts"] + 1
    with pytest.raises(WarmPathBudgetError, match="process_starts"):
        check_warm_budget(counts)


def test_the_budget_refuses_an_added_poll_on_the_warm_path(comfy, tmp_path, monkeypatch, offline):  # noqa: F811
    """A candidate that adds one sleep/poll to the warm path fails the check."""
    import time

    from astrid.packs.vibecomfy import local_server_engine

    real_preflight = local_server_engine._live_preflight

    def poll_once(*args, **kwargs):
        time.sleep(0.001)
        return real_preflight(*args, **kwargs)

    monkeypatch.setattr(local_server_engine, "_live_preflight", poll_once)
    counts, _, _ = _warm_counts(comfy, tmp_path, monkeypatch)

    assert counts.sleeps == REFERENCE["sleeps"] + 1
    with pytest.raises(WarmPathBudgetError, match="sleeps"):
        check_warm_budget(counts)


def test_the_budget_refuses_an_added_workflow_compile_on_the_warm_path(comfy, tmp_path, monkeypatch, offline):  # noqa: F811
    """A candidate that re-converts the workflow on the warm path fails the check."""
    from vibecomfy.porting import import_service
    from vibecomfy.schema.provider import get_target_schema_provider

    from astrid.packs.vibecomfy import local_server_engine

    real_preflight = local_server_engine._live_preflight

    def recompile(bundle, run_inputs, url, destination, **kwargs):
        # Convert the same workflow the product converts — exactly the stage the
        # fast lane memoises — and let the job continue normally.
        provider = get_target_schema_provider(url, cache_dir=destination / ".vibecomfy-schema")
        import_service.import_workflow_bytes(
            comfy.workflow.read_bytes(), workflow_id="regression", schema_provider=provider, infer_inputs=True,
        )
        return real_preflight(bundle, run_inputs, url, destination, **kwargs)

    monkeypatch.setattr(local_server_engine, "_live_preflight", recompile)
    counts, _, _ = _warm_counts(comfy, tmp_path, monkeypatch)

    assert counts.workflow_compiles == REFERENCE["workflow_compiles"] + 1
    with pytest.raises(WarmPathBudgetError, match="workflow_compiles"):
        check_warm_budget(counts)

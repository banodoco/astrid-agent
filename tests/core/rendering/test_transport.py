from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from astrid.core.execution import custody_broker, process_group
from astrid.core.pack import source_setup
from astrid.core.rendering import RenderPlan, RenderResult, SupportReport
from astrid.core.rendering import transport as transport_module
from astrid.core.rendering.errors import (
    RendererBinaryMissingError,
    RendererInternalError,
    RendererProtocolError,
    RendererTimeoutError,
)
from astrid.core.rendering.transport import CommandTransport, _resolve_executable

FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures"
WIRE_FIXTURE_DIR = FIXTURE_DIR / "v1"
BACKEND_SCRIPT = FIXTURE_DIR / "transport_backend.py"
RENDERER_ID = "acme.visual"


def test_absolute_executable_symlink_is_preserved(tmp_path: Path) -> None:
    executable = tmp_path / "python"
    executable.symlink_to(sys.executable)

    resolved = _resolve_executable(
        str(executable),
        cwd=tmp_path,
        child_env={"PATH": os.defpath},
        backend=RENDERER_ID,
    )

    assert resolved == str(executable)


def _wire_fixture(name: str) -> dict[str, Any]:
    return json.loads((WIRE_FIXTURE_DIR / name).read_text(encoding="utf-8"))


def _request(tmp_path: Path, payload: dict[str, Any]) -> Path:
    path = tmp_path / "request.json"
    path.write_text(json.dumps({**payload, "launch_gate": str(tmp_path / "launch.gate")}), encoding="utf-8")
    return path


@pytest.fixture(autouse=True)
def _backend_waits_for_custody(monkeypatch: pytest.MonkeyPatch) -> None:
    """Hold the fixture backend until custody has made its first observation of it.

    A renderer that exits first is the Linux custody gap owned in
    the custody broker (no stopped launch); under CPU load every instantly
    exiting backend here hit it. These tests are about the transport's wire and
    lifecycle behaviour, so the backend (see ``launch_gate`` in
    fixtures/transport_backend.py) starts only once ``popen_owned_process`` returns.
    """
    launch = transport_module.popen_owned_process

    def gated(argv, *args, **kwargs):
        process = launch(argv, *args, **kwargs)
        argv = [str(part) for part in argv]
        if "--request" in argv:
            request = Path(argv[argv.index("--request") + 1])
            try:
                gate = json.loads(request.read_text(encoding="utf-8")).get("launch_gate")
            except (OSError, ValueError):
                gate = None
            if gate:
                Path(gate).touch()
        return process

    monkeypatch.setattr(transport_module, "popen_owned_process", gated)


def _run(
    tmp_path: Path,
    payload: dict[str, Any],
    *,
    verb: str = "render",
    backend: str = RENDERER_ID,
    timeout: float | None = 5,
    env: dict[str, str] | None = None,
    transport: CommandTransport | None = None,
):
    selected = transport or CommandTransport(backend, termination_grace=0.15)
    result_path = tmp_path / "result.json"
    value = selected.run(
        verb,
        [sys.executable, BACKEND_SCRIPT],
        request_path=_request(tmp_path, payload),
        result_path=result_path,
        cwd=FIXTURE_DIR,
        env=env,
        timeout=timeout,
    )
    return selected, value


def test_test_harness_isolates_pack_source_inventory(tmp_path: Path) -> None:
    """Transport tests must not inherit the developer's installed-source registry."""
    source_state = source_setup.source_state_path()
    assert source_state.is_relative_to(tmp_path)
    assert not source_state.exists()
    assert Path(os.environ["HOME"]).is_relative_to(tmp_path)
    assert Path(os.environ["XDG_STATE_HOME"]).is_relative_to(tmp_path)
    fake_bin = tmp_path / "empty-bin"
    fake_bin.mkdir()
    environment = dict(os.environ, PATH=str(fake_bin))
    assert custody_broker._inventory_launch_policy(environment, str(tmp_path)) is None


def _assert_pid_disappears(pid: int, *, timeout: float = 3) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        time.sleep(0.02)
    pytest.fail(f"process {pid} survived process-group cleanup")


def _tree_request(tmp_path: Path) -> tuple[dict[str, Any], Path, Path]:
    parent_pid_path = tmp_path / "parent.pid"
    child_pid_path = tmp_path / "child.pid"
    return (
        {
            "action": "sleep-tree",
            "ignore_term": True,
            "parent_pid_path": str(parent_pid_path),
            "child_pid_path": str(child_pid_path),
        },
        parent_pid_path,
        child_pid_path,
    )


def test_successful_render_uses_authoritative_result_file(tmp_path: Path) -> None:
    transport, result = _run(
        tmp_path,
        {"action": "result", "payload": _wire_fixture("result.json")},
    )

    assert isinstance(result, RenderResult)
    assert result.video.path == "outputs/visual.mp4"
    assert transport.last_logs == {"stdout": "", "stderr": ""}


def test_success_waits_for_owned_cleanup_after_detached_leader_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A success DTO is not returned until an observed escaped worker is gone.

    This is deliberately a pure transport orchestration test. Native custody
    admission and per-process signalling are exercised by the integration test
    below, but this test proves the success path waits at the cleanup barrier.
    """
    events: list[tuple[str, Any]] = []
    result_path = tmp_path / "result.json"

    class ExitedLeader:
        pid = 91801
        returncode = 0
        _astrid_process_group_id = pid

        def poll(self):
            return self.returncode

        def communicate(self, *, timeout):
            events.append(("communicate", timeout))
            if not result_path.exists():
                result_path.write_text(
                    json.dumps(_wire_fixture("result.json")), encoding="utf-8"
                )
            return "", ""

    process = ExitedLeader()

    def launch(_argv, **_kwargs):
        events.append(("launch", process.pid))
        return process

    def observe(owned, **_kwargs):
        assert owned is process
        events.append(("observe", process.pid))
        # The known worker is in a new session and has already outlived the
        # leader. Its birth-fenced identity is what retained cleanup consumes.
        return {91802: "worker-birth-identity"}

    def terminate_tree(owned, **_kwargs):
        assert owned is process
        events.append(("terminate_tree", process.pid))

    def terminate_group(owned, **_kwargs):
        assert owned is process
        events.append(("terminate_group", process.pid))

    def verify_absent(owned, **_kwargs):
        assert owned is process
        assert ("terminate_tree", process.pid) in events
        assert ("terminate_group", process.pid) in events
        events.append(("verify_absent", process.pid))

    monkeypatch.setattr(transport_module, "_resolve_executable", lambda value, **_: str(value))
    monkeypatch.setattr(transport_module, "popen_owned_process", launch)
    monkeypatch.setattr(transport_module, "observe_tree", observe)
    monkeypatch.setattr(transport_module, "terminate_tree", terminate_tree)
    monkeypatch.setattr(transport_module, "terminate_group", terminate_group)
    monkeypatch.setattr(transport_module, "verify_tree_absent", verify_absent)
    monkeypatch.delenv("ASTRID_RENDER_INHERIT_PROCESS_GROUP", raising=False)

    result = CommandTransport(RENDERER_ID).run(
        "render", [sys.executable, BACKEND_SCRIPT],
        request_path=_request(tmp_path, {"action": "detached-success"}),
        result_path=result_path, cwd=FIXTURE_DIR, timeout=5,
    )

    assert isinstance(result, RenderResult)
    verify_index = events.index(("verify_absent", process.pid))
    final_communicate_index = max(i for i, event in enumerate(events) if event[0] == "communicate")
    assert verify_index < final_communicate_index
    assert final_communicate_index == len(events) - 1


@pytest.mark.posix_native  # POSIX-only process-group API
def test_detached_worker_is_cleaned_after_successful_leader_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Native custody integration: worker exits only after transport cleanup.

    The fixture's leader writes the successful protocol result and exits after
    the test confirms custody observed its worker in a separate session. The
    worker ignores TERM and keeps writing, so the normal-success cleanup path
    must retain and KILL that exact incarnation before returning the DTO.
    """
    registry = tmp_path / "detached-identities"
    release_gate = tmp_path / "release-leader.gate"
    payload = {
        "action": "detached-success",
        "leader_release_gate": str(release_gate),
        "payload": _wire_fixture("result.json"),
    }
    sibling = subprocess.Popen(
        [sys.executable, "-c", "import signal; signal.pause()"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    original_launch = transport_module.popen_owned_process
    original_observe = transport_module.observe_tree
    original_verify = transport_module.verify_tree_absent
    original_killpg = os.killpg
    observed: list[subprocess.Popen[str]] = []
    verified: list[int] = []
    released = False

    def launch_after_observation(argv, *args, **kwargs):
        process = original_launch(argv, *args, **kwargs)
        observed.append(process)
        argv_text = [str(part) for part in argv]
        request = json.loads(
            Path(argv_text[argv_text.index("--request") + 1]).read_text(encoding="utf-8")
        )
        pid_path = registry / "detached-worker.pid"
        ready_path = registry / "detached-worker.ready"
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            live = original_observe(process)
            if pid_path.is_file() and ready_path.is_file():
                worker_pid = int(pid_path.read_text(encoding="utf-8"))
                if process.pid in live and worker_pid in live:
                    Path(request["leader_release_gate"]).touch()
                    nonlocal released
                    released = True
                if released and process.poll() is not None:
                    # Once the leader has exited, the worker must remain known
                    # through retained ancestry evidence, despite setsid().
                    assert worker_pid in original_observe(process)
                    return process
            if process.poll() is not None and not released:
                pytest.fail("renderer leader exited before detached worker was observed")
            time.sleep(0.01)
        pytest.fail("detached worker did not reach the custody-observed state")

    def verify_after_cleanup(process):
        original_verify(process)
        verified.append(process.pid)

    def guarded_killpg(pgid, signum):
        assert pgid != os.getpgrp(), "renderer cleanup signalled the host process group"
        return original_killpg(pgid, signum)

    monkeypatch.setattr(transport_module, "popen_owned_process", launch_after_observation)
    monkeypatch.setattr(transport_module, "verify_tree_absent", verify_after_cleanup)
    monkeypatch.setattr(os, "killpg", guarded_killpg)
    try:
        assert sibling.poll() is None
        result = CommandTransport(RENDERER_ID, termination_grace=0.05).run(
            "render",
            [sys.executable, FIXTURE_DIR / "owned_tree_backend.py", "detached-success", tmp_path, registry],
            request_path=_request(tmp_path, payload),
            result_path=tmp_path / "detached-result.json",
            cwd=FIXTURE_DIR,
            timeout=5,
        )
        assert isinstance(result, RenderResult)
        assert len(observed) == 1 and observed[0].returncode == 0
        assert verified == [observed[0].pid]
        with pytest.raises(ChildProcessError):
            os.waitpid(observed[0].pid, os.WNOHANG)
        worker_pid = int((registry / "detached-worker.pid").read_text(encoding="utf-8"))
        _assert_pid_disappears(worker_pid)
        last_write = (registry / "detached-worker.last-write").read_text(encoding="utf-8")
        time.sleep(0.1)
        assert (registry / "detached-worker.last-write").read_text(encoding="utf-8") == last_write
        assert sibling.poll() is None
        assert os.getpid() in process_group._process_snapshot()
    finally:
        try:
            for process in observed:
                transport_module._terminate_process_group(process, grace=0.05)
        finally:
            sibling.terminate()
            sibling.wait(timeout=3)


@pytest.mark.parametrize("verb", ["render", "support"])
@pytest.mark.parametrize("timeout_mode", ["omitted", "explicit_none"])
def test_unbounded_timeout_keeps_polling_and_parses_result(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    verb: str,
    timeout_mode: str,
) -> None:
    observed = []
    original_observe = transport_module.observe_tree

    release_gate = tmp_path / "release.gate"

    def record_observation(process, **kwargs):
        observed.append((process.pid, kwargs["deadline"]))
        live = original_observe(process, **kwargs)
        if len(observed) >= 2:
            release_gate.touch()  # the backend may finish only after two polls
        return live

    monkeypatch.setattr(transport_module, "observe_tree", record_observation)
    payload_name = "support.json" if verb == "support" else "result.json"
    kwargs = {"timeout": None} if timeout_mode == "explicit_none" else {}
    result = CommandTransport(RENDERER_ID).run(
        verb,
        [sys.executable, BACKEND_SCRIPT],
        request_path=_request(
            tmp_path,
            {
                "action": "delayed-result",
                "release_gate": str(release_gate),
                "payload": _wire_fixture(payload_name),
            },
        ),
        result_path=tmp_path / "result.json",
        cwd=FIXTURE_DIR,
        **kwargs,
    )

    expected_type = SupportReport if verb == "support" else RenderResult
    assert isinstance(result, expected_type)
    assert len(observed) >= 2
    assert all(deadline is None for _, deadline in observed)


def _fake_render_process(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock):
    """A fake renderer, a fake clock and no kernel: the retry loop is deterministic."""
    result_path = tmp_path / "result.json"
    payload = _wire_fixture("result.json")

    class FakeProcess:
        pid = 91811
        returncode = 0

        def communicate(self, *, timeout):
            result_path.write_text(json.dumps(payload), encoding="utf-8")
            return "", ""

    process = FakeProcess()
    monkeypatch.setattr(transport_module, "time", SimpleNamespace(monotonic=lambda: clock.now))
    monkeypatch.setattr(transport_module, "_resolve_executable", lambda value, **_: str(value))
    monkeypatch.setattr(transport_module, "popen_owned_process", lambda *_args, **_kwargs: process)
    monkeypatch.setattr(transport_module, "_terminate_process_group",
                        lambda *_args, **_kwargs: ("", ""))
    monkeypatch.setattr(transport_module, "_terminate_leftover_group",
                        lambda *_args, **_kwargs: None)
    monkeypatch.delenv("ASTRID_RENDER_INHERIT_PROCESS_GROUP", raising=False)
    return process, result_path


def test_observe_tree_busy_is_retried_and_a_later_attempt_succeeds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = SimpleNamespace(now=100.0)
    process, result_path = _fake_render_process(tmp_path, monkeypatch, clock)
    attempts = []
    polled = []
    finish = process.communicate

    def communicate(*, timeout):
        # A busy observation does not skip the pipe drain: the child stays
        # alive until the third observation succeeds.
        polled.append(timeout)
        clock.now += 0.01
        if len(attempts) < 3:
            raise subprocess.TimeoutExpired(["renderer"], timeout)
        return finish(timeout=timeout)

    def observe(owned, **kwargs):
        assert owned is process
        attempts.append(kwargs)
        clock.now += 0.01
        if len(attempts) < 3:
            raise custody_broker.CustodyLockBusy(
                "candidate reconciliation deadline expired acquiring custody lock")
        return {}

    process.communicate = communicate
    monkeypatch.setattr(transport_module, "observe_tree", observe)
    result = CommandTransport(RENDERER_ID).run(
        "render", [sys.executable, BACKEND_SCRIPT],
        request_path=_request(tmp_path, {"action": "result",
                                         "payload": _wire_fixture("result.json")}),
        result_path=result_path, cwd=tmp_path, timeout=5,
    )

    assert isinstance(result, RenderResult)
    assert attempts == [{"deadline": None}] * 3
    assert polled == [0.05] * 3


def test_observe_tree_busy_still_times_out_at_the_render_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = SimpleNamespace(now=100.0)
    process, result_path = _fake_render_process(tmp_path, monkeypatch, clock)
    attempts = []
    polled = []

    def communicate(*, timeout):
        polled.append(timeout)
        raise subprocess.TimeoutExpired(["renderer"], timeout)

    def observe(owned, **kwargs):
        assert owned is process
        attempts.append(kwargs)
        clock.now += 0.07
        raise custody_broker.CustodyLockBusy(
            "candidate reconciliation deadline expired acquiring custody lock")

    process.communicate = communicate
    monkeypatch.setattr(transport_module, "observe_tree", observe)
    with pytest.raises(RendererTimeoutError) as caught:
        CommandTransport(RENDERER_ID).run(
            "render", [sys.executable, BACKEND_SCRIPT],
            request_path=_request(tmp_path, {"action": "result",
                                             "payload": _wire_fixture("result.json")}),
            result_path=result_path, cwd=tmp_path, timeout=0.2,
        )

    assert caught.value.error.kind == "timeout"
    assert caught.value.error.details["kind"] == "wall_clock"
    assert len(attempts) == 3
    assert polled == [0.05, 0.05]
    assert not result_path.exists()


def test_observe_tree_busy_with_unbounded_timeout_still_detects_a_stall(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With no render wall cap, a busy run must still drain and stall-check."""
    clock = SimpleNamespace(now=100.0)
    process, result_path = _fake_render_process(tmp_path, monkeypatch, clock)
    attempts = []
    polled = []

    def communicate(*, timeout):
        polled.append(timeout)
        clock.now += 0.06
        raise subprocess.TimeoutExpired(["renderer"], timeout)

    def observe(owned, **kwargs):
        assert owned is process
        attempts.append(kwargs)
        if len(attempts) > 50:
            raise AssertionError("busy retry loop never drained the child")
        raise custody_broker.CustodyLockBusy(
            "candidate reconciliation deadline expired acquiring custody lock")

    process.communicate = communicate
    monkeypatch.setattr(transport_module, "observe_tree", observe)
    with pytest.raises(RendererTimeoutError) as caught:
        CommandTransport(RENDERER_ID).run(
            "render", [sys.executable, BACKEND_SCRIPT],
            request_path=_request(tmp_path, {"action": "result",
                                             "payload": _wire_fixture("result.json")}),
            result_path=result_path, cwd=tmp_path, timeout=None, stall_timeout=0.2,
        )

    assert caught.value.error.details["kind"] == "stall"
    assert polled == [0.05] * 4
    assert len(attempts) == 4
    assert not result_path.exists()


def test_bare_python3_uses_the_runtime_interpreter_not_child_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_bin = tmp_path / "fake-bin"
    fake_bin.mkdir()
    fake_python = fake_bin / "python3"
    fake_python.write_text("#!/bin/sh\nexit 97\n", encoding="utf-8")
    fake_python.chmod(0o755)
    monkeypatch.setenv("PATH", str(fake_bin))

    result = CommandTransport(RENDERER_ID).run(
        "render",
        ["python3", BACKEND_SCRIPT],
        request_path=_request(
            tmp_path,
            {"action": "result", "payload": _wire_fixture("result.json")},
        ),
        result_path=tmp_path / "result.json",
        cwd=FIXTURE_DIR,
        timeout=5,
    )

    assert isinstance(result, RenderResult)


@pytest.mark.parametrize("command_name", ["python3.11", "custom-python"])
def test_explicit_or_versioned_python_command_is_not_rewritten(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    command_name: str,
) -> None:
    fake_bin = tmp_path / "fake-bin"
    fake_bin.mkdir()
    fake_python = fake_bin / command_name
    fake_python.write_text("#!/bin/sh\nexit 97\n", encoding="utf-8")
    fake_python.chmod(0o755)
    monkeypatch.setenv("PATH", str(fake_bin))
    command = str(fake_python) if command_name == "custom-python" else command_name

    with pytest.raises(RendererInternalError) as caught:
        CommandTransport(RENDERER_ID).run(
            "render",
            [command, BACKEND_SCRIPT],
            request_path=_request(tmp_path, {"action": "absent"}),
            result_path=tmp_path / "result.json",
            cwd=FIXTURE_DIR,
            timeout=5,
        )

    assert caught.value.details["returncode"] == 97


@pytest.mark.parametrize(
    ("verb", "fixture_name", "backend", "result_type"),
    [
        ("support", "support.json", "acme.visual", SupportReport),
        ("plan", "plan.json", "fixture.planner", RenderPlan),
        ("finalize", "result.json", "rendering.ffmpeg-finalizer", RenderResult),
    ],
)
def test_each_protocol_verb_uses_its_frozen_result_dto(
    tmp_path: Path,
    verb: str,
    fixture_name: str,
    backend: str,
    result_type: type,
) -> None:
    _, result = _run(
        tmp_path,
        {"action": "result", "payload": _wire_fixture(fixture_name)},
        verb=verb,
        backend=backend,
    )

    assert isinstance(result, result_type)


def test_missing_binary_is_renderer_qualified(tmp_path: Path) -> None:
    request_path = _request(tmp_path, {"action": "absent"})

    with pytest.raises(RendererBinaryMissingError) as caught:
        CommandTransport(RENDERER_ID).run(
            "render",
            ["astrid-renderer-that-does-not-exist"],
            request_path=request_path,
            result_path=tmp_path / "result.json",
            cwd=FIXTURE_DIR,
            timeout=1,
        )

    assert caught.value.error.kind == "binary_missing"
    assert caught.value.error.backend == RENDERER_ID


def test_nonzero_exit_is_internal_and_captures_both_streams(tmp_path: Path) -> None:
    with pytest.raises(RendererInternalError) as caught:
        _run(
            tmp_path,
            {
                "action": "nonzero",
                "returncode": 23,
                "stdout": "renderer stdout",
                "stderr": "renderer stderr",
            },
        )

    assert caught.value.error.kind == "internal"
    assert caught.value.error.backend == RENDERER_ID
    assert caught.value.details["returncode"] == 23
    assert "renderer stdout" in caught.value.details["stdout"]
    assert "renderer stderr" in caught.value.details["stderr"]


@pytest.mark.posix_native  # POSIX-only process-group API
def test_timeout_kills_process_group_and_reaps_direct_child(tmp_path: Path, monkeypatch) -> None:
    payload, parent_pid_path, child_pid_path = _tree_request(tmp_path)
    deadlines = []
    original_observe = transport_module.observe_tree
    def record_deadline(process, **kwargs):
        deadlines.append(kwargs["deadline"])
        return original_observe(process, **kwargs)
    monkeypatch.setattr(transport_module, "observe_tree", record_deadline)

    with pytest.raises(RendererTimeoutError) as caught:
        _run(tmp_path, payload, timeout=0.5)

    # Renderer expiry must not cancel an in-flight custody transaction.
    assert deadlines and all(deadline is None for deadline in deadlines)
    parent_pid = int(parent_pid_path.read_text(encoding="utf-8"))
    assert caught.value.error.kind == "timeout"
    assert caught.value.error.backend == RENDERER_ID
    with pytest.raises(ChildProcessError):
        os.waitpid(parent_pid, os.WNOHANG)
    _assert_pid_disappears(parent_pid)


def test_sigterm_ignoring_child_is_escalated_and_reaped(tmp_path: Path) -> None:
    """A child tree that ignores SIGTERM must still be SIGKILLed and reaped."""
    payload, parent_pid_path, child_pid_path = _tree_request(tmp_path)

    with pytest.raises(RendererTimeoutError) as caught:
        _run(tmp_path, payload, timeout=0.5)

    assert caught.value.error.kind == "timeout"
    parent_pid = int(parent_pid_path.read_text(encoding="utf-8"))
    _assert_pid_disappears(parent_pid)


@pytest.mark.parametrize("timeout", [10, None])
@pytest.mark.posix_native  # POSIX-only process-group API
def test_sigint_kills_process_group_reaps_and_reraises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, timeout: float | None
) -> None:
    payload, parent_pid_path, child_pid_path = _tree_request(tmp_path)
    original_observe = transport_module.observe_tree
    interrupted = []

    def interrupt_after_capture(process, **kwargs):
        live = original_observe(process, **kwargs)
        if not interrupted and child_pid_path.exists():
            child_pid = int(child_pid_path.read_text(encoding="utf-8"))
            if process.pid in live and child_pid in live:
                interrupted.append(True)
                # Deliver SIGINT synchronously after ancestry has been
                # captured, rather than racing the census subprocess itself.
                os.kill(os.getpid(), signal.SIGINT)
        return live

    monkeypatch.setattr(transport_module, "observe_tree", interrupt_after_capture)
    with pytest.raises(KeyboardInterrupt) as caught:
        _run(tmp_path, payload, timeout=timeout)

    parent_pid = int(parent_pid_path.read_text(encoding="utf-8"))
    child_pid = int(child_pid_path.read_text(encoding="utf-8"))
    assert interrupted
    assert caught.value.renderer_error.kind == "interrupted"
    assert caught.value.renderer_error.backend == RENDERER_ID
    with pytest.raises(ChildProcessError):
        os.waitpid(parent_pid, os.WNOHANG)
    _assert_pid_disappears(parent_pid)
    _assert_pid_disappears(child_pid)


@pytest.mark.parametrize("inherited", [False, True])
@pytest.mark.parametrize("interrupted", [False, True])
def test_detached_tree_timeout_and_interrupt_preserve_host_and_sibling(
    tmp_path, monkeypatch, inherited, interrupted,
):
    registry = tmp_path / "identities"
    fixture = FIXTURE_DIR / "owned_tree_backend.py"
    if inherited:
        monkeypatch.setenv("ASTRID_RENDER_INHERIT_PROCESS_GROUP", "1")
    else:
        monkeypatch.delenv("ASTRID_RENDER_INHERIT_PROCESS_GROUP", raising=False)
    sibling = subprocess.Popen(
        [sys.executable, "-c", "import os, signal; os.write(1, b'ready\\n'); signal.pause()"],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    original_observe = transport_module.observe_tree
    original_launch = transport_module.popen_owned_process
    original_killpg = os.killpg
    observed = []
    raised_interrupt = []

    def observe(process, **kwargs):
        live = original_observe(process, **kwargs)
        if (
            interrupted
            and not raised_interrupt
            and len(live) == 4
            and (registry / "ready.txt").is_file()
        ):
            raised_interrupt.append(True)
            raise KeyboardInterrupt()
        return live

    def launch_after_readiness(*args, **kwargs):
        process = original_launch(*args, **kwargs)
        observed.append(process)
        while True:
            live = original_observe(process)
            try:
                tree_pids = {
                    int((registry / f"{role}.pid").read_text())
                    for role in ("backend", "node", "browser", "worker")
                }
            except (OSError, ValueError):
                tree_pids = set()
            if (
                len(tree_pids) == 4
                and set(live) == tree_pids
                and (registry / "last-write.txt").is_file()
                and (registry / "ready.txt").is_file()
            ):
                return process
            if process.poll() is not None:
                pytest.fail("owned fixture command exited before tree readiness")
            time.sleep(0.01)

    def killpg(pgid, sig):
        assert pgid != os.getpgrp(), "transport signalled its containing group"
        original_killpg(pgid, sig)

    monkeypatch.setattr(transport_module, "observe_tree", observe)
    monkeypatch.setattr(transport_module, "popen_owned_process", launch_after_readiness)
    monkeypatch.setattr(os, "killpg", killpg)
    try:
        assert sibling.stdout is not None
        assert sibling.stdout.readline() == b"ready\n"
        expected = KeyboardInterrupt if interrupted else RendererTimeoutError
        with pytest.raises(expected):
            CommandTransport(RENDERER_ID, termination_grace=0.05).run(
                "render", [sys.executable, fixture, "backend", tmp_path, registry],
                request_path=_request(tmp_path, {}), result_path=tmp_path / "result.json",
                cwd=FIXTURE_DIR, timeout=3 if interrupted else 0.5,
            )
        assert len(observed[0]._astrid_tree_members) == 4
        for pid in observed[0]._astrid_tree_members:
            _assert_pid_disappears(pid)
        assert all(
            (registry / f"{role}.pid").is_file()
            for role in ("backend", "node", "browser", "worker")
        )
        assert (registry / "last-write.txt").is_file()
        assert sibling.poll() is None
        assert os.getpid() in process_group._process_snapshot()
        stopped_write = (registry / "last-write.txt").read_text()
        time.sleep(0.1)
        assert (registry / "last-write.txt").read_text() == stopped_write
        assert hasattr(observed[0], "_astrid_process_group_id") is not inherited
    finally:
        try:
            for process in observed:
                snapshot = process_group._process_snapshot()
                for pid, birth in reversed(tuple(getattr(process, "_astrid_tree_members", {}).items())):
                    info = snapshot.get(pid)
                    if info is not None and info.birth == birth:
                        try:
                            os.kill(pid, signal.SIGKILL)
                        except ProcessLookupError:
                            pass  # An ancestor may reap/exit after its child is killed.
                process.wait(timeout=3)
        finally:
            sibling.terminate()
            try:
                sibling.wait(timeout=3)
            finally:
                if sibling.stdout is not None:
                    sibling.stdout.close()


def test_owned_tree_worker_ready_marker_follows_identity_and_first_write(tmp_path: Path) -> None:
    """Verify the leaf handshake with a directly owned worker, without custody launch."""
    registry = tmp_path / "identities"
    registry.mkdir()
    for role in ("backend", "node", "browser"):
        (registry / f"{role}.pid").write_text("test-parent")
    worker = subprocess.Popen(
        [sys.executable, FIXTURE_DIR / "owned_tree_backend.py", "worker", tmp_path, registry],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        while not (registry / "ready.txt").is_file():
            if worker.poll() is not None:
                pytest.fail("owned fixture worker exited before readiness")
            time.sleep(0.01)
        assert (registry / "ready.txt").read_text() == "ready"
        assert (registry / "last-write.txt").is_file()
        assert all(
            (registry / f"{role}.pid").is_file()
            for role in ("backend", "node", "browser", "worker")
        )
    finally:
        if worker.poll() is None:
            worker.kill()
        worker.wait()


def test_absent_result_file_is_protocol_failure(tmp_path: Path) -> None:
    with pytest.raises(RendererProtocolError) as caught:
        _run(tmp_path, {"action": "absent"})

    assert caught.value.error.kind == "protocol"
    assert caught.value.error.backend == RENDERER_ID


def test_malformed_result_json_is_protocol_failure(tmp_path: Path) -> None:
    with pytest.raises(RendererProtocolError) as caught:
        _run(tmp_path, {"action": "malformed"})

    assert caught.value.error.kind == "protocol"
    assert caught.value.error.backend == RENDERER_ID


def test_incompatible_result_version_is_protocol_failure(tmp_path: Path) -> None:
    payload = _wire_fixture("result.json")
    payload["schema_version"] = 2

    with pytest.raises(RendererProtocolError) as caught:
        _run(tmp_path, {"action": "result", "payload": payload})

    assert caught.value.error.kind == "protocol"
    assert caught.value.error.backend == RENDERER_ID
    assert caught.value.details["received"] == 2


def test_success_logs_capture_and_redact_stdout_and_stderr(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret = "transport-log-secret-value"
    monkeypatch.setenv("TRANSPORT_LOG_SECRET", secret)

    transport, result = _run(
        tmp_path,
        {
            "action": "result",
            "payload": _wire_fixture("result.json"),
            "stdout": "render complete",
            "stderr": f"OPENAI_API_KEY={secret}",
        },
    )

    assert isinstance(result, RenderResult)
    assert any("render complete" in log for log in result.logs)
    assert secret not in json.dumps(result.logs)
    assert "[redacted]" in transport.last_logs["stderr"]


def test_environment_is_allowlisted_and_host_secrets_are_not_passed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TRANSPORT_HOST_SECRET_TOKEN", "must-not-reach-child")

    _, result = _run(
        tmp_path,
        {
            "action": "environment",
            "name": "TRANSPORT_HOST_SECRET_TOKEN",
            "safe_name": "LANG",
            "payload": _wire_fixture("result.json"),
        },
        env={
            "TRANSPORT_HOST_SECRET_TOKEN": "overlay-must-not-reach-child",
            "LANG": "transport-safe-locale",
        },
    )

    assert isinstance(result, RenderResult)
    assert result.metadata == {
        "secret_value": "absent",
        "safe_value": "transport-safe-locale",
    }


def test_pinned_renderer_runtime_is_propagated_to_protocol_child(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ASTRID_NODE_EXECUTABLE", "/srv/astrid/node")
    monkeypatch.setenv("ASTRID_REMOTION_PROJECT_DIR", "/srv/astrid/remotion")
    monkeypatch.setenv(
        "ASTRID_TIMELINE_SCHEMA_PYTHONPATH", "/srv/astrid/timeline-schema"
    )

    _, result = _run(
        tmp_path,
        {
            "action": "environment",
            "name": "ASTRID_NODE_EXECUTABLE",
            "safe_name": "ASTRID_REMOTION_PROJECT_DIR",
            "payload": _wire_fixture("result.json"),
        },
    )

    assert isinstance(result, RenderResult)
    assert result.metadata == {
        "secret_value": "/srv/astrid/node",
        "safe_value": "/srv/astrid/remotion",
    }


@pytest.mark.posix_native  # POSIX-only process-group API
def test_renderer_cleanup_never_substitutes_numeric_group_signal(monkeypatch):
    calls = []
    process = SimpleNamespace(_astrid_process_group_id=12, communicate=lambda **_: ("", ""))
    monkeypatch.setattr(transport_module, "terminate_tree", lambda owned, **_: calls.append(("tree", owned)))
    monkeypatch.setattr(transport_module, "terminate_group", lambda owned, **_: calls.append(("group", owned)))
    monkeypatch.setattr(transport_module, "verify_tree_absent", lambda owned: calls.append(("verified", owned)))
    monkeypatch.setattr(os, "kill", lambda *_: pytest.fail("numeric PID signal"))
    monkeypatch.setattr(os, "killpg", lambda *_: pytest.fail("numeric PGID signal"))
    transport_module._terminate_process_group(process, grace=0)
    assert calls == [("tree", process), ("group", process), ("verified", process)]


def test_host_progress_is_inherited_only_with_retained_attempt_containment(tmp_path, monkeypatch):
    monkeypatch.setenv("ASTRID_INTERNAL_INVOCATION", "1")
    progress = tmp_path / ".astrid-progress.json"
    monkeypatch.setenv("ASTRID_PROGRESS_PATH", str(progress))
    _, result = _run(tmp_path, {"action": "environment", "name": "TRANSPORT_HOST_SECRET_TOKEN", "safe_name": "ASTRID_PROGRESS_PATH", "payload": _wire_fixture("result.json")})
    assert result.metadata["safe_value"] == str(progress)
    foreign = tmp_path / "foreign"; foreign.mkdir()
    monkeypatch.setenv("ASTRID_PROGRESS_PATH", str(foreign / ".astrid-progress.json"))
    with pytest.raises(RendererProtocolError, match="retained attempt"):
        _run(tmp_path, {"action": "absent"})


# --- 38-LR4: launch-custody coverage excludes only proven non-descendants ---
# Hand-built censuses in the Runtime producer's shape; this process is pinned
# as pid LAUNCHER so the adopter chain is the fixture's, not the test host's.

L4_BOOT, L4_PIDNS = "b007-1d", 4026531836
L4_CLOCK = {"boot_id": L4_BOOT, "pidns_inode": L4_PIDNS, "time_ns_inode": 4026531834,
            "boottime_offset_ns": 0, "clock_ticks_per_second": 100}
LAUNCHER, ROOT, LAUNCH_TICKS = 300, 400, 1000


def _l4_birth(ticks):
    return f"proc-start-ticks:{ticks};boot:{L4_BOOT};pidns:{L4_PIDNS}"


def _l4_census(live=(), classified=(), *, edges=()):
    """Rows are (pid, ppid, pgid, sid, ticks); classified rows have topology only."""
    census = process_group._Census()
    census.topology_scope = {"boot_id": L4_BOOT, "pidns_inode": L4_PIDNS}
    census.topology_clock = dict(L4_CLOCK)
    for pid, ppid, pgid, sid, ticks in live:
        census[pid] = process_group._ProcessInfo(pid, ppid, pgid, _l4_birth(ticks), uid=1000, session=sid)
        census.topology[pid] = {"pid": pid, "parent_pid": ppid, "process_group": pgid, "session_id": sid,
                                "start_ticks": str(ticks), "kind": "live"}
    for pid, ppid, pgid, sid, ticks in classified:
        census.topology[pid] = {"pid": pid, "parent_pid": ppid, "process_group": pgid, "session_id": sid,
                                "start_ticks": str(ticks), "kind": "live"}
        census.identity_unavailable[pid] = "Linux PID namespace observation unavailable"
    census.unverified_parents = frozenset(edges)
    census.status = "partial" if edges else "complete"
    return census


L4_INIT = (1, 0, 1, 1, 2)
L4_KTHREADD = (2, 0, 0, 0, 2)
L4_SUBREAPER = (200, 1, 200, 200, 100)     # an ancestor of this process (e.g. systemd --user)
L4_AGENT = (150, 1, 150, 150, 50)          # another user's daemon, not an ancestor
L4_LAUNCHER = (LAUNCHER, 200, LAUNCHER, LAUNCHER, 500)
L4_ROOT = (ROOT, LAUNCHER, ROOT, ROOT, LAUNCH_TICKS)
# The launcher's chain as recorded before the launch: launcher -> subreaper -> init.
L4_RECORDED = {"scope": (L4_BOOT, L4_PIDNS), "chain": ((LAUNCHER, 500), (200, 100), (1, 2))}


@pytest.fixture
def l4(monkeypatch):
    from astrid.core.execution import platform_helpers

    linux = SimpleNamespace(**{**vars(sys), "platform": "linux"})
    monkeypatch.setattr(platform_helpers, "sys", linux)
    monkeypatch.setattr(process_group, "sys", linux)
    monkeypatch.setattr(platform_helpers.os, "getpid", lambda: LAUNCHER)
    births = {(ROOT, _l4_birth(LAUNCH_TICKS))}
    clocks = {(ROOT, _l4_birth(LAUNCH_TICKS)): dict(L4_CLOCK)}

    def complete(*classified, live=(), edges=(), recorded=L4_RECORDED):
        census = _l4_census(live=[L4_LAUNCHER, L4_ROOT, *live],
                            classified=[L4_INIT, L4_KTHREADD, L4_SUBREAPER, L4_AGENT, *classified],
                            edges=edges)
        return platform_helpers._scoped_linux_census_complete(
            census, births, clocks, groups={ROOT}, sessions={ROOT}, launch_ancestors=recorded)

    complete.module = platform_helpers
    return complete


def test_launch_coverage_excludes_rows_proven_outside_the_launch(l4):
    assert l4()  # only rows older than the launch
    assert l4((900, 2, 0, 0, 2000))                                 # a kernel worker started after launch
    assert l4((901, 150, 150, 150, 2001))                           # a child of another user's daemon
    assert l4((902, 901, 902, 902, 2002), (901, 150, 150, 150, 2001))  # its grandchild, via a classified row
    assert l4((903, 0, 903, 903, 2003))                             # no parent in this namespace


@pytest.mark.parametrize("row", [
    pytest.param([(910, 1, 910, 910, 2010)], id="reparented-to-init"),
    pytest.param([(911, 200, 911, 911, 2011)], id="reparented-to-a-subreaper-ancestor"),
    pytest.param([(912, LAUNCHER, 912, 912, 2012)], id="adopted-by-the-launcher"),
    pytest.param([(913, ROOT, 913, 913, 2013)], id="child-of-the-root"),
    pytest.param([(914, 915, 914, 914, 2015), (915, ROOT, 915, 915, 2014)], id="grandchild-via-classified-parent"),
    pytest.param([(916, 917, 916, 916, 2017), (917, 1, 917, 917, 2016)], id="grandchild-of-an-orphan"),
    pytest.param([(918, 150, ROOT, 918, 2018)], id="in-the-private-group"),
    pytest.param([(919, 150, 919, ROOT, 2019)], id="in-the-private-session"),
])
def test_launch_coverage_never_excludes_a_possible_descendant(l4, row):
    assert not l4(*row)


@pytest.mark.parametrize("case", [
    "parent-missing", "same-tick-parent", "younger-parent", "cycle", "ticks-not-digits",
    "live-row-disagrees", "launcher-chain-broken",
])
def test_launch_coverage_refuses_unproven_rows(l4, monkeypatch, case):
    from astrid.core.execution import platform_helpers

    rows, live = [], []
    if case == "parent-missing":
        rows = [(920, 7777, 920, 920, 2020)]
    elif case == "same-tick-parent":
        rows = [(921, 922, 921, 921, 2021), (922, 150, 922, 922, 2021)]
    elif case == "younger-parent":
        rows = [(923, 924, 923, 923, 2023), (924, 150, 924, 924, 2030)]
    elif case == "cycle":
        rows = [(925, 926, 925, 925, 2026), (926, 925, 926, 926, 2025)]
    elif case == "ticks-not-digits":
        rows = [(927, 150, 927, 927, "2e3")]
    elif case == "live-row-disagrees":
        rows, live = [(928, 150, 928, 928, 2028)], [(928, 1, 928, 928, 2028)]
    elif case == "launcher-chain-broken":
        monkeypatch.setattr(platform_helpers.os, "getpid", lambda: 8888)  # no row for this process
        rows = [(901, 150, 150, 150, 2001)]
    if case == "live-row-disagrees":
        census_rows = rows
        assert not l4(*census_rows, live=live)
    else:
        assert not l4(*rows)


def test_launch_coverage_older_rows_still_follow_the_old_rule(l4):
    assert l4((160, 1, 160, 160, 999))        # started before the launch
    assert not l4((161, ROOT, 161, 161, 999))  # but never with an owned parent


def test_launch_coverage_unverified_edge_row_needs_the_same_proof(l4):
    assert l4(live=[(930, 150, 930, 930, 2030)], edges=[930])
    assert not l4(live=[(931, 1, 931, 931, 2031)], edges=[931])


def test_observer_scope_classification_does_not_use_launch_ancestry(l4):
    from astrid.core.execution import platform_helpers

    census = _l4_census(live=[L4_LAUNCHER, L4_ROOT], classified=[L4_INIT, L4_AGENT, L4_SUBREAPER,
                                                                 (901, 150, 150, 150, 2001)])
    births = {(ROOT, _l4_birth(LAUNCH_TICKS))}
    clocks = {(ROOT, _l4_birth(LAUNCH_TICKS)): dict(L4_CLOCK)}
    assert not platform_helpers._scoped_linux_rows_excludable(census, births, clocks, {901})
    assert platform_helpers._scoped_linux_rows_excludable(census, births, clocks, {901}, ancestry=L4_RECORDED)


@pytest.mark.parametrize("case", [
    "intermediate-live-row-disagrees", "intermediate-live-row-without-session", "init-adopts-off-chain",
    "chain-through-owned-member", "same-tick-as-launch-reparented-to-init", "intermediate-in-private-group",
])
def test_launch_coverage_refuses_unproven_intermediate_links(monkeypatch, case):
    from astrid.core.execution import platform_helpers

    linux = SimpleNamespace(**{**vars(sys), "platform": "linux"})
    monkeypatch.setattr(platform_helpers, "sys", linux)
    monkeypatch.setattr(process_group, "sys", linux)
    monkeypatch.setattr(platform_helpers.os, "getpid", lambda: LAUNCHER)
    births = {(ROOT, _l4_birth(LAUNCH_TICKS))}
    subreaper, live, classified = L4_SUBREAPER, [], [(960, 961, 960, 960, 2060)]
    if case == "intermediate-live-row-disagrees":
        live = [(961, 150, 961, 961, 2050)]
    elif case == "intermediate-live-row-without-session":
        live = [(961, 150, 961, 961, 2050)]
    elif case == "init-adopts-off-chain":
        subreaper, classified = (200, 0, 200, 200, 100), [(960, 1, 960, 960, 2060)]
    elif case == "chain-through-owned-member":
        live = [(961, 962, 961, 961, 2050), (962, 150, 962, 962, 1500)]
        births = births | {(962, _l4_birth(1500))}
    elif case == "same-tick-as-launch-reparented-to-init":
        classified = [(960, 961, 960, 960, 2060), (961, 1, 961, 961, LAUNCH_TICKS)]
    elif case == "intermediate-in-private-group":
        live = [(961, 150, ROOT, 961, 2050)]
    census = _l4_census(live=[L4_LAUNCHER, L4_ROOT, *live],
                        classified=[L4_INIT, L4_KTHREADD, subreaper, L4_AGENT, *classified])
    if case == "intermediate-live-row-disagrees":  # live says init (an adopter), topology says a daemon
        census[961] = process_group._ProcessInfo(961, 1, 961, _l4_birth(2050), uid=1000, session=961)
    elif case == "intermediate-live-row-without-session":
        del census.topology[961]
        census[961] = process_group._ProcessInfo(961, 150, 961, _l4_birth(2050), uid=1000, session=None)
    clocks = {pair: dict(L4_CLOCK) for pair in births}
    assert not platform_helpers._scoped_linux_census_complete(
        census, births, clocks, groups={ROOT}, sessions={ROOT}, launch_ancestors=L4_RECORDED)
    if case in {"intermediate-live-row-disagrees", "intermediate-live-row-without-session"}:
        census = _l4_census(live=[L4_LAUNCHER, L4_ROOT, (961, 150, 961, 961, 2050)],
                            classified=[L4_INIT, L4_KTHREADD, subreaper, L4_AGENT, *classified])
        assert platform_helpers._scoped_linux_census_complete(  # the same chain, consistently recorded
            census, births, clocks, groups={ROOT}, sessions={ROOT}, launch_ancestors=L4_RECORDED)


# Reviewer break cases (38-LR4 review, findings 1 and 2), ported as regressions.

def _l4_complete(census, recorded=L4_RECORDED):
    from astrid.core.execution import platform_helpers

    births = {(ROOT, _l4_birth(LAUNCH_TICKS))}
    return platform_helpers._scoped_linux_census_complete(
        census, births, {(ROOT, _l4_birth(LAUNCH_TICKS)): dict(L4_CLOCK)},
        groups={ROOT}, sessions={ROOT}, launch_ancestors=recorded)


def test_l4_break_control_orphan_at_subreaper_ancestor_refuses(l4):
    census = _l4_census(live=[L4_LAUNCHER, L4_ROOT],
                        classified=[L4_INIT, L4_SUBREAPER, (911, 200, 911, 911, 2011)])
    assert not _l4_complete(census)


def test_l4_break_pid_reuse_in_launcher_chain_drops_real_adopter(l4):
    # The launcher's parent (250) died mid-census, the launcher went to 200 and
    # pid 250 was reused by a younger process; 911 is a tree orphan held by 200.
    census = _l4_census(live=[(LAUNCHER, 250, LAUNCHER, LAUNCHER, 500), L4_ROOT, (250, 1, 250, 250, 1500)],
                        classified=[L4_INIT, L4_SUBREAPER, (911, 200, 911, 911, 2011)])
    census.unverified_parents = frozenset({LAUNCHER})
    census.status = "partial"
    assert not _l4_complete(census)
    # Even with 200 absent from the record, the younger link alone leaves the adopter set unproven.
    assert not _l4_complete(census, recorded={"scope": (L4_BOOT, L4_PIDNS), "chain": ((LAUNCHER, 500), (1, 2))})


def test_l4_break_subreaper_flag_cleared_after_adoption(l4):
    # 200 adopted tree orphan 911, then stopped being a subreaper; the launcher
    # was later reparented to init. Only the chain recorded at launch still names 200.
    census = _l4_census(live=[(LAUNCHER, 1, LAUNCHER, LAUNCHER, 500), L4_ROOT],
                        classified=[L4_INIT, L4_SUBREAPER, (911, 200, 911, 911, 2011)])
    assert not _l4_complete(census)


@pytest.mark.parametrize("recorded", [
    None,
    {"scope": ("another-boot", L4_PIDNS), "chain": L4_RECORDED["chain"]},
    {"scope": (L4_BOOT, L4_PIDNS), "chain": ()},
    {"scope": (L4_BOOT, L4_PIDNS), "chain": [(LAUNCHER, 500)]},
])
def test_l4_missing_or_foreign_launch_record_refuses_young_rows(l4, recorded):
    census = _l4_census(live=[L4_LAUNCHER, L4_ROOT],
                        classified=[L4_INIT, L4_KTHREADD, L4_SUBREAPER, L4_AGENT, (901, 150, 150, 150, 2001)])
    assert _l4_complete(census)
    assert not _l4_complete(census, recorded=recorded)


def test_l4_recorded_ancestor_counts_only_as_the_same_incarnation(l4):
    # The agent (150) was an ancestor at launch with start 50; a reused pid 150 is another process.
    recorded = {"scope": (L4_BOOT, L4_PIDNS), "chain": ((LAUNCHER, 500), (150, 50), (200, 100), (1, 2))}
    held = _l4_census(live=[L4_LAUNCHER, L4_ROOT],
                      classified=[L4_INIT, L4_SUBREAPER, L4_AGENT, (901, 150, 901, 901, 2001)])
    assert not _l4_complete(held, recorded=recorded)  # same incarnation: a possible adopter
    reused = _l4_census(live=[L4_LAUNCHER, L4_ROOT],
                        classified=[L4_INIT, L4_SUBREAPER, (150, 1, 150, 150, 60), (901, 150, 901, 901, 2001)])
    assert _l4_complete(reused, recorded=recorded)  # another incarnation holds nothing of ours


@pytest.mark.parametrize("case", ["cycle", "unknown-link", "missing-link"])
def test_l4_unproven_current_launcher_chain_refuses(l4, case):
    census = _l4_census(live=[L4_LAUNCHER, L4_ROOT],
                        classified=[L4_INIT, L4_KTHREADD, L4_SUBREAPER, L4_AGENT, (901, 150, 150, 150, 2001)])
    if case == "cycle":  # 200 -> 300 -> 200, each link "older" by a contradictory record
        census.topology[200] = {"pid": 200, "parent_pid": LAUNCHER, "process_group": 200,
                                "session_id": 200, "start_ticks": "100", "kind": "live"}
        census[LAUNCHER] = process_group._ProcessInfo(LAUNCHER, 200, LAUNCHER, _l4_birth(50),
                                                      uid=1000, session=LAUNCHER)
        census.topology[LAUNCHER]["start_ticks"] = "50"
    elif case == "unknown-link":
        census.unknown = {200: "Linux process incarnation or topology changed across census"}
        census.status = "partial"
    elif case == "missing-link":
        del census.topology[200]
        del census.identity_unavailable[200]
    assert not _l4_complete(census)


def test_l4_launch_records_the_real_launcher_chain_before_spawning():
    if not sys.platform.startswith("linux"):
        assert process_group._record_launch_ancestors is not None
        return
    recorded = process_group._record_launch_ancestors()
    if recorded is not None:  # a partial host census may leave it unproven, which only refuses more
        assert recorded["chain"][0][0] == os.getpid() and recorded["chain"][-1][0] == 1


def test_l4_tree_coverage_reads_the_record_from_the_launch(monkeypatch):
    seen = {}
    custody = object.__new__(custody_broker.ProcessCustody)
    process = SimpleNamespace(pid=ROOT, _astrid_process_birth=_l4_birth(LAUNCH_TICKS),
                              _astrid_custody=custody, _astrid_launch_ancestors=L4_RECORDED)
    custody.process, custody._handles = process, {ROOT: (_l4_birth(LAUNCH_TICKS), object())}
    monkeypatch.setattr(process_group, "_scoped_linux_census_complete",
                        lambda *args, **kwargs: seen.update(kwargs) or False)
    census = _l4_census(live=[L4_LAUNCHER, L4_ROOT], classified=[L4_INIT, (901, 150, 150, 150, 2001)])
    assert not process_group._tree_census_complete(process, census)
    assert seen["launch_ancestors"] is L4_RECORDED


def test_l4_current_chain_and_init_are_adopters_even_when_unrecorded(l4):
    orphan = [L4_INIT, L4_SUBREAPER, (911, 200, 911, 911, 2011)]
    census = _l4_census(live=[L4_LAUNCHER, L4_ROOT], classified=orphan)
    assert not _l4_complete(census, recorded={"scope": (L4_BOOT, L4_PIDNS), "chain": ((LAUNCHER, 500),)})
    # A launcher chain ending outside the namespace (200 -> 0): init still adopts.
    census = _l4_census(live=[L4_LAUNCHER, L4_ROOT],
                        classified=[L4_INIT, (200, 0, 200, 200, 100), (912, 1, 912, 912, 2012)])
    assert not _l4_complete(census, recorded={"scope": (L4_BOOT, L4_PIDNS),
                                              "chain": ((LAUNCHER, 500), (200, 100))})


def test_l4_launch_record_needs_the_census_scope(l4):
    from astrid.core.execution import platform_helpers

    census = _l4_census(live=[L4_LAUNCHER, L4_ROOT], classified=[L4_INIT, L4_SUBREAPER])
    assert platform_helpers._linux_record_launch_ancestors(census) == L4_RECORDED
    census.topology_scope = None
    assert platform_helpers._linux_record_launch_ancestors(census) is None


def test_l4_owned_launch_records_its_adopters_before_the_tree_exists(monkeypatch):
    events = []
    monkeypatch.setattr(process_group, "_record_launch_ancestors",
                        lambda: events.append("recorded") or L4_RECORDED)
    spawn = process_group.platform.spawn_tree

    def spawning(*args, **kwargs):
        events.append("spawned")
        return spawn(*args, **kwargs)

    monkeypatch.setattr(process_group.platform, "spawn_tree", spawning)
    process = process_group.popen_owned_group([sys.executable, "-c", "pass"], _delegate_inventory=False)
    try:
        assert process._astrid_launch_ancestors is (L4_RECORDED if sys.platform.startswith("linux") else None)
        assert events[:2] == (["recorded", "spawned"] if sys.platform.startswith("linux") else ["spawned"])
    finally:
        process.wait(timeout=10)
        process._astrid_custody.release_pidfds()


# --- 38-LR5: every owned launch path records its adopters; refusals say why ---

def test_l5_engine_launch_records_adopters_before_its_spawn():
    import inspect
    from astrid.core.execution import generic_host

    source = inspect.getsource(generic_host)
    start = source.index("custody_module.custody_wrapper_argv(profile")
    source = source[source.rindex("\n    def ", 0, start):source.index("\n    def ", start)]
    record = source.index("launch_ancestors = _record_launch_ancestors()")
    assert record < source.index("self.process = platform.spawn_tree(") < source.index(
        "self.process._astrid_launch_ancestors = launch_ancestors")


def test_l5_launch_coverage_refusal_names_the_blocking_row(l4):
    from astrid.core.execution import platform_helpers

    census = _l4_census(live=[L4_LAUNCHER, L4_ROOT],
                        classified=[L4_INIT, L4_KTHREADD, L4_SUBREAPER, L4_AGENT, (910, 1, 910, 910, 2010)])
    births = {(ROOT, _l4_birth(LAUNCH_TICKS))}
    assert not platform_helpers._scoped_linux_census_complete(
        census, births, {(ROOT, _l4_birth(LAUNCH_TICKS)): dict(L4_CLOCK)},
        groups={ROOT}, sessions={ROOT}, launch_ancestors=L4_RECORDED)
    assert census.coverage_detail.startswith("row 910 ") and "chain 910<-1@2010" in census.coverage_detail
    message = process_group._census_message("owned tree absence is unproved by incomplete census", census)
    assert message.endswith("coverage: " + census.coverage_detail)
    census.unknown = {911: "process appeared during census"}
    census.status = "partial"
    census.failure = "Linux proc census partial: 1 unknown rows"
    assert not platform_helpers._scoped_linux_census_complete(
        census, births, {(ROOT, _l4_birth(LAUNCH_TICKS)): dict(L4_CLOCK)},
        groups={ROOT}, sessions={ROOT}, launch_ancestors=L4_RECORDED)
    assert census.coverage_detail.startswith(("row 911: no topology (process appeared during census)",
                                              "row 910 "))  # the first blocking row, in set order


def test_l5_observer_classification_records_no_diagnostic(l4):
    from astrid.core.execution import platform_helpers

    census = _l4_census(live=[L4_LAUNCHER, L4_ROOT], classified=[L4_INIT, (901, 150, 150, 150, 2001)])
    births = {(ROOT, _l4_birth(LAUNCH_TICKS))}
    clocks = {(ROOT, _l4_birth(LAUNCH_TICKS)): dict(L4_CLOCK)}
    assert not platform_helpers._scoped_linux_rows_excludable(census, births, clocks, {901})
    assert not hasattr(census, "coverage_detail")


def test_l5_tree_coverage_names_a_missing_custody(monkeypatch):
    census = _l4_census(live=[L4_LAUNCHER, L4_ROOT], classified=[L4_INIT, (901, 150, 150, 150, 2001)])
    process = SimpleNamespace(pid=ROOT, _astrid_process_birth=_l4_birth(LAUNCH_TICKS), _astrid_custody=None)
    assert not process_group._tree_census_complete(process, census)
    assert census.coverage_detail == "no retained ProcessCustody for this launch"


def test_l5_coverage_without_a_launch_record_still_names_the_row(l4):
    census = _l4_census(live=[L4_LAUNCHER, L4_ROOT],
                        classified=[L4_INIT, L4_KTHREADD, L4_SUBREAPER, L4_AGENT, (901, 150, 150, 150, 2001)])
    assert not _l4_complete(census, recorded=None)
    assert census.coverage_detail.startswith("row 901 ") and "launcher adopter chain unknown" in census.coverage_detail


def test_l5_launcher_chain_accepts_a_same_tick_parent_only_on_a_verified_edge(l4):
    from astrid.core.execution import platform_helpers

    # CI: a step shell forks pytest in the same tick; both live rows, edge verified.
    shell = (200, 1, 200, 200, 500)
    census = _l4_census(live=[L4_LAUNCHER, L4_ROOT, shell], classified=[L4_INIT])
    assert platform_helpers._linux_ancestor_chain(census, LAUNCHER) == [(LAUNCHER, 500), (200, 500), (1, 2)]
    flagged = _l4_census(live=[L4_LAUNCHER, L4_ROOT, shell], classified=[L4_INIT], edges=[LAUNCHER])
    assert platform_helpers._linux_ancestor_chain(flagged, LAUNCHER) is None  # the producer did not verify it
    classified = _l4_census(live=[L4_LAUNCHER, L4_ROOT], classified=[L4_INIT, shell])
    assert platform_helpers._linux_ancestor_chain(classified, LAUNCHER) is None  # parent not a live identity
    younger = _l4_census(live=[L4_LAUNCHER, L4_ROOT, (200, 1, 200, 200, 501)], classified=[L4_INIT])
    assert platform_helpers._linux_ancestor_chain(younger, LAUNCHER) is None  # a younger parent never
    via_classified = _l4_census(live=[(LAUNCHER, 210, LAUNCHER, LAUNCHER, 500), L4_ROOT, (220, 1, 220, 220, 400)],
                                classified=[L4_INIT, (210, 220, 210, 210, 400)])
    assert platform_helpers._linux_ancestor_chain(via_classified, LAUNCHER) is None  # child not a live identity

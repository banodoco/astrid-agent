"""Plan 55 LS-15: VibeComfy's local execution keeps process-wide state per job.

A retained session serves several jobs in one interpreter, so the process
environment and the process stop handlers must belong to the job that set them:
applied for that job, restored exactly when it ends, and never observable by
another job in the same interpreter.
"""
from __future__ import annotations

import os
import signal
import threading
import time

import pytest

from astrid.packs.vibecomfy.job_state import (
    JobStateError,
    install_stop_handlers,
    pin_environment,
)


def test_environment_pin_restores_every_key_it_touched(monkeypatch):
    monkeypatch.setenv("LS15_PRESENT", "before")
    monkeypatch.delenv("LS15_ABSENT", raising=False)

    pin = pin_environment({"LS15_PRESENT": "during", "LS15_ABSENT": "added"})
    pin.apply()
    assert os.environ["LS15_PRESENT"] == "during"
    assert os.environ["LS15_ABSENT"] == "added"
    pin.restore()

    assert os.environ["LS15_PRESENT"] == "before"
    assert "LS15_ABSENT" not in os.environ


def test_environment_pin_restores_after_a_failed_job(monkeypatch):
    monkeypatch.setenv("LS15_PRESENT", "before")

    pin = pin_environment({"LS15_PRESENT": "during"})
    with pytest.raises(RuntimeError):
        pin.apply()
        try:
            raise RuntimeError("job failed")
        finally:
            pin.restore()

    assert os.environ["LS15_PRESENT"] == "before"


def test_environment_pin_restore_is_idempotent(monkeypatch):
    monkeypatch.setenv("LS15_PRESENT", "before")
    pin = pin_environment({"LS15_PRESENT": "during"})
    pin.apply()
    pin.restore()
    os.environ["LS15_PRESENT"] = "after"
    pin.restore()
    assert os.environ["LS15_PRESENT"] == "after"


def test_two_jobs_in_one_interpreter_never_observe_each_others_environment():
    """No job may read another job's values, however the two are interleaved."""
    key = "LS15_SHARED"
    assert key not in os.environ
    observed: list[tuple[str, str | None]] = []
    started = threading.Barrier(2, timeout=30)

    def job(name: str) -> None:
        started.wait()
        for _ in range(25):
            pin = pin_environment({key: name})
            pin.apply()
            try:
                observed.append((name, os.environ.get(key)))
                time.sleep(0.001)
                observed.append((name, os.environ.get(key)))
            finally:
                pin.restore()

    threads = [threading.Thread(target=job, args=(name,)) for name in ("job-a", "job-b")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
        assert not thread.is_alive()

    assert observed
    for name, value in observed:
        assert value == name
    assert key not in os.environ


def test_nested_scopes_inside_one_job_keep_their_own_values():
    outer = pin_environment({"LS15_NESTED": "outer"})
    outer.apply()
    try:
        inner = pin_environment({"LS15_NESTED": "inner"})
        inner.apply()
        try:
            assert os.environ["LS15_NESTED"] == "inner"
        finally:
            inner.restore()
        assert os.environ["LS15_NESTED"] == "outer"
    finally:
        outer.restore()
    assert "LS15_NESTED" not in os.environ


def test_stop_handlers_are_installed_for_the_job_and_restored():
    previous = signal.getsignal(signal.SIGTERM)

    def stop(_signum, _frame):  # pragma: no cover - the handler is never delivered here
        raise SystemExit(1)

    handlers = install_stop_handlers(stop)
    handlers.install()
    assert signal.getsignal(signal.SIGTERM) is stop
    assert signal.getsignal(signal.SIGINT) is stop
    handlers.restore()
    assert signal.getsignal(signal.SIGTERM) == previous


def test_stop_handlers_are_restored_after_a_failed_job():
    previous = signal.getsignal(signal.SIGTERM)

    def stop(_signum, _frame):  # pragma: no cover - the handler is never delivered here
        raise SystemExit(1)

    handlers = install_stop_handlers(stop)
    with pytest.raises(RuntimeError):
        handlers.install()
        try:
            raise RuntimeError("job failed")
        finally:
            handlers.restore()

    assert signal.getsignal(signal.SIGTERM) == previous


def test_stop_handlers_refuse_a_job_off_the_main_thread():
    previous = signal.getsignal(signal.SIGTERM)
    failures: list[BaseException] = []

    def job() -> None:
        try:
            install_stop_handlers(lambda _signum, _frame: None).install()
        except BaseException as exc:  # noqa: BLE001 - the refusal is the assertion
            failures.append(exc)

    thread = threading.Thread(target=job)
    thread.start()
    thread.join(timeout=30)

    assert len(failures) == 1 and isinstance(failures[0], JobStateError)
    assert signal.getsignal(signal.SIGTERM) == previous

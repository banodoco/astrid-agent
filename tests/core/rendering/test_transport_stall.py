"""Stall watchdog: a render fails on lack of liveness, never on elapsed time."""

from __future__ import annotations

import json
import os
import sys
import textwrap
import time
from pathlib import Path

import pytest
import yaml

from astrid.core.rendering import RenderResult, transport as transport_module
from astrid.core.rendering.contracts import RendererManifest
from astrid.core.rendering.errors import RendererProtocolError, RendererTimeoutError
from astrid.core.rendering.transport import CommandTransport

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "v1"
BACKEND = "acme.visual"

# Fake renderer; request JSON picks the mode: progress | stderr | silent | hang_after_progress | quiet_then_done
RENDERER = textwrap.dedent(
    """
    import json, os, shutil, subprocess, sys, time
    args = sys.argv[1:]
    result = args[args.index("--result") + 1]
    cfg = json.load(open(args[args.index("--request") + 1]))
    mode = cfg["mode"]
    secs = float(cfg.get("seconds", 3))
    progress = os.environ.get("ASTRID_PROGRESS_PATH")
    if cfg.get("child_pid"):
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        open(cfg["child_pid"], "w").write(str(child.pid))
    end = time.monotonic() + secs
    n = 0
    while time.monotonic() < end:
        n += 1
        if mode == "progress":
            open(progress, "w").write('{"phase":"render","percent":%d}' % (10 + n))
        elif mode == "stderr":
            print("tick", n, file=sys.stderr, flush=True)
        elif mode == "hang_after_progress":
            if n == 1:
                open(progress, "w").write('{"phase":"render","percent":10}')
            else:
                time.sleep(60)
        elif mode == "silent":
            time.sleep(60)
        time.sleep(0.2)
    shutil.copy(cfg["result"], result)
    """
)


def _run(tmp_path: Path, monkeypatch, mode: str, **kwargs):
    script = tmp_path / "renderer.py"
    script.write_text(RENDERER, encoding="utf-8")
    request = tmp_path / "request.json"
    extra = kwargs.pop("env", {})
    request.write_text(json.dumps({"mode": mode, "result": str(FIXTURES / "result.json"), **extra}))
    monkeypatch.setenv("ASTRID_INTERNAL_INVOCATION", "1")
    monkeypatch.setenv("ASTRID_PROGRESS_PATH", str(tmp_path / ".astrid-progress.json"))
    started = time.monotonic()
    try:
        value = CommandTransport(BACKEND, termination_grace=0.15).run(
            "render", [sys.executable, script], request_path=request,
            result_path=tmp_path / "result.json", cwd=tmp_path, **kwargs)
    finally:
        elapsed = time.monotonic() - started
    return value, elapsed


def _pid_gone(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    return False


@pytest.mark.parametrize("mode", ["progress", "stderr"])
def test_long_render_with_liveness_survives_beyond_stall_window(tmp_path, monkeypatch, mode):
    value, elapsed = _run(tmp_path, monkeypatch, mode, stall_timeout=1.0,
                          env={"seconds": 3})
    assert isinstance(value, RenderResult)
    assert elapsed > 2.5  # ran well past the 1 s stall window, no wall cap


def test_silent_renderer_fails_fast_and_kills_process_group(tmp_path, monkeypatch):
    pid_file = tmp_path / "child.pid"
    with pytest.raises(RendererTimeoutError) as caught:
        _run(tmp_path, monkeypatch, "silent", stall_timeout=1.0,
             env={"seconds": 30, "child_pid": str(pid_file)})
    error = caught.value.error
    assert error.kind == "timeout"
    assert error.details["kind"] == "stall"
    assert "no progress for 1 seconds" in error.message
    pid = int(pid_file.read_text())
    deadline = time.monotonic() + 3
    while not _pid_gone(pid) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert _pid_gone(pid)


def test_stall_fires_quickly_after_last_progress(tmp_path, monkeypatch):
    started = time.monotonic()
    with pytest.raises(RendererTimeoutError) as caught:
        _run(tmp_path, monkeypatch, "hang_after_progress", stall_timeout=1.0,
             env={"seconds": 30})
    assert time.monotonic() - started < 5
    assert caught.value.error.details["kind"] == "stall"


def test_hard_cap_still_honoured_while_progressing(tmp_path, monkeypatch):
    with pytest.raises(RendererTimeoutError) as caught:
        _run(tmp_path, monkeypatch, "progress", timeout=1.0, stall_timeout=30.0,
             env={"seconds": 30})
    assert caught.value.error.details["kind"] == "wall_clock"
    assert "timed out after 1 seconds" in caught.value.error.message


def test_default_stall_window_is_900_seconds() -> None:
    assert transport_module.DEFAULT_STALL_TIMEOUT_SECONDS == 900


def test_invalid_stall_timeout_is_rejected(tmp_path, monkeypatch):
    with pytest.raises(RendererProtocolError):
        _run(tmp_path, monkeypatch, "progress", stall_timeout=-1)


def _manifest(**extra) -> dict:
    return {"schema_version": 1, "id": BACKEND, "name": "Acme", "version": "1.0.0",
            "protocol_version": 1, "command": ["python3", "run.py"],
            "operations": ["render"], **extra}


def test_manifest_stall_timeout_loaded_and_validated() -> None:
    manifest = RendererManifest.from_dict(_manifest(stall_timeout_seconds=120))
    assert manifest.stall_timeout_seconds == 120
    assert manifest.timeout_seconds is None
    assert manifest.to_dict()["stall_timeout_seconds"] == 120
    assert RendererManifest.from_dict(_manifest(timeout_seconds=30)).timeout_seconds == 30
    for bad in (0, -5, "10", True, 1.5):
        with pytest.raises(Exception):
            RendererManifest.from_dict(_manifest(stall_timeout_seconds=bad))


def test_builtin_render_manifests_declare_no_wall_clock_cap() -> None:
    root = Path(__file__).resolve().parents[3] / "astrid/packs/rendering/rendering/renderers"
    manifests = sorted(root.glob("*/renderer.yaml"))
    assert manifests
    for path in manifests:
        loaded = RendererManifest.from_dict(yaml.safe_load(path.read_text(encoding="utf-8")))
        assert loaded.timeout_seconds is None, path

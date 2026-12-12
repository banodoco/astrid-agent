"""Pure ownership and path-budget checks for managed Remotion scratch."""

import hashlib
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

from astrid.core.execution.generic_host import (
    StorageEnvelopeError,
    _assert_live_storage_envelope,
    _cleanup_ephemeral_attempt,
)
from astrid.packs.rendering.rendering.renderers.remotion.root_preparation import (
    _accounted_attempt_root,
)


def _attempt_fixture() -> tuple[tempfile.TemporaryDirectory[str], Path, Path, Path]:
    holder = tempfile.TemporaryDirectory(prefix="tl-", dir="/tmp")
    base = Path(holder.name)
    attempt = base / "astrid-attempt-a1b2c3"
    staging = attempt / ".render-service-a1"
    output = staging / "outputs" / "render.mp4"
    output.parent.mkdir(parents=True)
    attempt.chmod(0o700)
    progress = attempt / ".astrid-progress.json"
    progress.touch()
    return holder, attempt, staging, output


def test_ephemeral_attempt_name_keeps_reclaim_prefix_without_task_identity(
    tmp_path: Path, monkeypatch,
) -> None:
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    from astrid.core.execution.generic_host import GenericPackHost

    host = GenericPackHost(pack_roots=[tmp_path])
    attempt = host._allocate_attempt_root("task-with-a-long-identity", "attempt-with-a-long-identity")
    try:
        assert attempt.name.startswith("astrid-attempt-")
        assert "task-with-a-long-identity" not in attempt.name
        assert attempt.stat().st_mode & 0o077 == 0
    finally:
        _cleanup_ephemeral_attempt(attempt)


def test_accounted_attempt_scratch_stays_in_owner_root_and_under_socket_limit(
    monkeypatch,
) -> None:
    holder, attempt, staging, output = _attempt_fixture()
    try:
        monkeypatch.setenv("ASTRID_INTERNAL_INVOCATION", "1")
        monkeypatch.setenv("ASTRID_PROGRESS_PATH", str(attempt / ".astrid-progress.json"))

        assert _accounted_attempt_root(staging, output) == attempt
        socket_path = (
            attempt / ".r-9x9u2k0m" / "com.google.Chrome.F0OceF" / "SingletonSocket"
        )
        assert len(os.fsencode(socket_path)) < 108
    finally:
        holder.cleanup()


def test_foreign_progress_root_is_refused(monkeypatch) -> None:
    holder, attempt, staging, output = _attempt_fixture()
    try:
        foreign = Path(holder.name) / "foreign"
        foreign.mkdir()
        (foreign / ".astrid-progress.json").touch()
        monkeypatch.setenv("ASTRID_INTERNAL_INVOCATION", "1")
        monkeypatch.setenv("ASTRID_PROGRESS_PATH", str(foreign / ".astrid-progress.json"))

        assert _accounted_attempt_root(staging, output) is None
    finally:
        holder.cleanup()


def test_symlinked_staging_root_is_refused(monkeypatch) -> None:
    holder, attempt, staging, output = _attempt_fixture()
    try:
        alias = Path(holder.name) / "staging-alias"
        alias.symlink_to(staging, target_is_directory=True)
        monkeypatch.setenv("ASTRID_INTERNAL_INVOCATION", "1")
        monkeypatch.setenv("ASTRID_PROGRESS_PATH", str(attempt / ".astrid-progress.json"))

        assert _accounted_attempt_root(alias, output) is None
    finally:
        holder.cleanup()


def test_attempt_root_scratch_is_charged_by_existing_live_envelope(tmp_path: Path) -> None:
    attempt = tmp_path / "attempt"
    output = attempt / "outputs"
    scratch = attempt / ".r-abc" / "com.google.Chrome"
    output.mkdir(parents=True)
    scratch.mkdir(parents=True)
    (scratch / "SingletonSocket").write_bytes(b"x")

    try:
        _assert_live_storage_envelope(
            {"scratch_bytes": 0, "output_bytes": 0}, attempt, output,
        )
    except StorageEnvelopeError as exc:
        assert exc.diagnostic["category"] == "scratch_overrun"
        assert exc.diagnostic["observed_scratch_bytes"] == 1
    else:
        raise AssertionError("attempt-root browser scratch escaped live accounting")


@pytest.mark.linux_native
@pytest.mark.non_root
@pytest.mark.node
@pytest.mark.ffmpeg
@pytest.mark.timeout(600)
def test_sweep_122_i3_long_data_root(
    tmp_path: Path, monkeypatch, renderer_execution_environment,
) -> None:
    """The same real full-Chromium render works under short and long owned roots."""
    from PIL import Image

    from astrid.core import timeline
    from astrid.core.execution.generic_host import (
        _attempt_tree_bytes,
        _storage_envelope_measurement,
    )
    from astrid.packs.rendering.rendering.renderers.remotion import run as remotion
    from tests.helpers.remotion_runtime import REMOTION, remotion_install_problems
    from tests.helpers.remotion_validation import issue_remotion_launch_validation

    assert not remotion_install_problems(), remotion_install_problems()
    # Hosted Ubuntu supplies full Google Chrome. Prefer its actual ELF over
    # the shell launcher; never download or substitute chrome-headless-shell.
    configured = os.environ.get("ASTRID_REMOTION_BROWSER_EXECUTABLE")
    candidates = [
        configured,
        "/opt/google/chrome/chrome",
        "/usr/lib/chromium/chromium",
        shutil.which("google-chrome"),
        shutil.which("chromium"),
    ]
    browser = next((Path(p).resolve() for p in candidates
                    if p and Path(p).is_file() and os.access(p, os.X_OK)), None)
    assert browser is not None, "I3 requires an installed full Chromium browser"
    version = subprocess.run([str(browser), "--version"], check=True,
                             capture_output=True, text=True, timeout=20).stdout.strip()
    assert "headless" not in str(browser).lower() + version.lower()
    assert version.startswith(("Google Chrome ", "Chromium ")), (browser, version)
    print(f"I3 browser executable={browser} version={version}", flush=True)
    monkeypatch.setenv("ASTRID_REMOTION_BROWSER_EXECUTABLE", str(browser))
    issue_remotion_launch_validation(tmp_path, monkeypatch)

    real_run = subprocess.run
    with tempfile.TemporaryDirectory(prefix="i3-", dir="/tmp") as directory:
        root = Path(directory)
        width, height = 320, 180
        color = (32, 144, 216)
        plate = root / "plate.png"
        Image.new("RGB", (width, height), color).save(plate)
        timeline_path, assets_path = root / "test.timeline.json", root / "test.assets.json"
        timeline.save_timeline({
            "theme": "banodoco-default",
            "theme_overrides": {"visual": {"canvas": {
                "width": width, "height": height, "fps": 24,
            }}},
            "tracks": [{"id": "visual", "kind": "visual", "label": "Visual"}],
            "clips": [{"id": "plate", "track": "visual", "clipType": "image",
                       "asset": "plate", "at": 0, "hold": 0.25}],
        }, timeline_path)
        timeline.save_registry({"assets": {"plate": {
            "media_id": "plate-object", "content_sha256": hashlib.sha256(plate.read_bytes()).hexdigest(),
            "type": "image/png", "resolution": f"{width}x{height}",
        }}}, assets_path)

        frames = []
        # The short control runs first. The deliberately long data-root
        # component alone exceeds sockaddr_un's path budget; it is not the
        # red assertion. Only the real render's return and pixels decide.
        for label, data_root in (
            ("short", root / "s"),
            ("long", root / ("data-" + "x" * 120)),
        ):
            attempt = data_root / "attempts" / "astrid-attempt-a1b2c3"
            staging = attempt / ".render-service-a1"
            output = staging / "outputs" / "render.mp4"
            output.parent.mkdir(parents=True)
            attempt.chmod(0o700)
            progress = attempt / ".astrid-progress.json"
            progress.touch()
            launches = []

            def observe_run(command, *args, **kwargs):
                if not (isinstance(command, (list, tuple)) and len(command) > 2
                        and Path(command[1]).name == "remotion-cli.js"
                        and command[2] == "render"):
                    return real_run(command, *args, **kwargs)
                env = kwargs["env"]
                assert env["ASTRID_REMOTION_BROWSER_EXECUTABLE"] == str(browser)
                assert env["TMPDIR"] == env["TMP"] == env["TEMP"]
                scratch = Path(env["TMPDIR"]).resolve(strict=True)
                assert scratch.is_relative_to(attempt) and scratch != attempt
                launches.append(scratch)
                print(f"I3 {label} attempt={attempt} TMPDIR={env['TMPDIR']} "
                      f"resolved={scratch} bytes={len(os.fsencode(env['TMPDIR']))}", flush=True)
                completed = real_run(command, *args, **kwargs)
                print(f"I3 {label} remotion exit={completed.returncode}", flush=True)
                if completed.returncode:
                    # Keep the actual Chromium diagnostic, even if the
                    # production backend only forwards its stderr tail.
                    log = scratch / "frame-progress.log"
                    diagnostic = (completed.stderr or "") + (
                        log.read_text(errors="replace") if log.is_file() else "")
                    print(diagnostic, flush=True)
                    for path in re.findall(r"Socket path too long:\s*([^\r\n]*?SingletonSocket)", diagnostic):
                        print(f"I3 observed SingletonSocket={path} bytes={len(os.fsencode(path))}", flush=True)
                else:
                    # Sample real renderer-created scratch before its owning
                    # ExitStack cleans it. No fabricated accounting payload.
                    scratch_bytes = _attempt_tree_bytes(scratch)
                    measurement = _storage_envelope_measurement(attempt, output.parent)
                    print(f"I3 {label} renderer scratch={scratch_bytes} measurement={measurement}", flush=True)
                    assert scratch_bytes > 0
                    assert measurement["observed_scratch_bytes"] >= scratch_bytes
                    assert measurement["path_classes"]["renderer_workspace"]["bytes"] >= scratch_bytes
                return completed

            try:
                with monkeypatch.context() as invocation:
                    invocation.setenv("ASTRID_INTERNAL_INVOCATION", "1")
                    invocation.setenv("ASTRID_PROGRESS_PATH", str(progress))
                    assert _accounted_attempt_root(staging, output) == attempt
                    invocation.setattr(remotion.subprocess, "run", observe_run)
                    remotion._execute_remotion(
                        timeline_path, assets_path, output,
                        provenance_out_path=output, project_dir=REMOTION,
                        composition_id=remotion.DEFAULT_COMPOSITION_ID, theme_path=None,
                        min_free_gb=None, materialized_root=root,
                        materialized_objects={"plate-object": str(plate)},
                        staging_parent=staging,
                    )
                assert len(launches) == 1, (label, launches)
                assert output.is_file() and output.stat().st_size > 0
                frame = real_run([
                    "ffmpeg", "-v", "error", "-i", str(output), "-frames:v", "1",
                    "-f", "rawvideo", "-pix_fmt", "rgb24", "-",
                ], check=True, capture_output=True, timeout=30).stdout
                assert len(frame) == width * height * 3
                image = Image.frombytes("RGB", (width, height), frame)
                pixel = image.getpixel((width // 2, height // 2))
                print(f"I3 {label} output bytes={output.stat().st_size} center={pixel}", flush=True)
                assert max(abs(a - b) for a, b in zip(pixel, color)) <= 8, (label, pixel)
                frames.append(frame)
            finally:
                try:
                    assert all(not scratch.exists() for scratch in launches), (label, launches)
                    assert not list(attempt.glob(".r-*")), label
                finally:
                    _cleanup_ephemeral_attempt(attempt)
                assert not attempt.exists(), label
        assert frames[0] == frames[1], "the two roots changed rendered pixels"

"""Plan 32/133 · Bug #2: on macOS ``/var`` is a symlink, so ``TMPDIR`` is not canonical.

The host stages its own inputs under ``tempfile.gettempdir()``; the strict "no component
is a symlink" checks must not refuse those paths, while every child a caller wrote stays
exactly as written for those checks.
"""

from __future__ import annotations

import shutil
import tempfile
from pathlib import Path

import pytest

from astrid.core.generation.job_inputs import read_archive, trusted_temp_path, write_archive


@pytest.fixture
def macOS_temp(tmp_path, monkeypatch):
    """``TMPDIR`` reached through a symlink, exactly as ``/var`` -> ``/private/var`` is on macOS."""
    (tmp_path / "private" / "var" / "folders").mkdir(parents=True)
    (tmp_path / "var").symlink_to(tmp_path / "private" / "var")
    monkeypatch.setenv("TMPDIR", str(tmp_path / "var" / "folders"))
    monkeypatch.setattr(tempfile, "tempdir", None)  # let the caller's own TMPDIR apply
    staged = Path(tempfile.gettempdir())
    assert staged != staged.resolve()  # the symlinked root is what the host would be handed
    return staged


def test_only_the_trusted_root_is_canonicalized(macOS_temp, tmp_path):
    assert trusted_temp_path(macOS_temp / "astrid-job-1") == macOS_temp.resolve() / "astrid-job-1"
    # Child components stay exactly as written, so a smuggled symlink is still visible.
    assert trusted_temp_path(macOS_temp / "innocent" / "a.txt") == macOS_temp.resolve() / "innocent" / "a.txt"
    # A path outside the trusted temp root is never rewritten.
    outside = tmp_path / "elsewhere" / "a.txt"
    assert trusted_temp_path(outside) == outside
    assert trusted_temp_path(Path("relative.txt")) == Path("relative.txt")


def test_a_staging_path_the_host_chose_is_accepted(macOS_temp, tmp_path):
    """Before the fix every macOS staging path was refused as if the host had smuggled it."""
    source = macOS_temp / "source.txt"
    source.write_text("pixels", encoding="utf-8")
    archive = write_archive(tmp_path / "inputs.zip", {"image": str(source), "prompt": "a cube"},
                            [{"name": "image", "type": "file"}])
    values = read_archive(archive, macOS_temp / "job-1")
    assert values["prompt"] == "a cube"
    assert Path(values["image"]).parent == (macOS_temp / "job-1").resolve() / "files"


def test_a_symlinked_child_is_still_refused(macOS_temp, tmp_path):
    real = macOS_temp / "real.txt"
    real.write_text("secret", encoding="utf-8")
    (macOS_temp / "innocent.txt").symlink_to(real)
    with pytest.raises(ValueError, match="not a regular file"):
        write_archive(tmp_path / "inputs.zip", {"image": str(macOS_temp / "innocent.txt")},
                      [{"name": "image", "type": "file"}])


def test_a_symlinked_directory_child_is_still_refused(macOS_temp, tmp_path):
    (tmp_path / "elsewhere").mkdir()
    (tmp_path / "elsewhere" / "f.txt").write_text("x", encoding="utf-8")
    (macOS_temp / "looks-real").symlink_to(tmp_path / "elsewhere")
    with pytest.raises(ValueError, match="not a regular file"):
        write_archive(tmp_path / "inputs.zip", {"image": str(macOS_temp / "looks-real" / "f.txt")},
                      [{"name": "image", "type": "file"}])


def test_a_symlinked_destination_is_still_refused(macOS_temp, tmp_path):
    source = macOS_temp / "source.txt"
    source.write_text("pixels", encoding="utf-8")
    archive = write_archive(tmp_path / "inputs.zip", {"image": str(source)},
                            [{"name": "image", "type": "file"}])
    (tmp_path / "elsewhere").mkdir()
    (macOS_temp / "job-2").symlink_to(tmp_path / "elsewhere")
    with pytest.raises(ValueError, match="destination must not be a symlink"):
        read_archive(archive, macOS_temp / "job-2")
    assert not list((tmp_path / "elsewhere").iterdir())


def test_pending_machine_inputs_stage_under_a_canonical_root(macOS_temp, tmp_path):
    from astrid.sdk.generation import _PendingMachineInputs

    source = tmp_path / "clip.mp4"
    source.write_bytes(b"frames")
    job_dirs: list[Path] = []
    pending = _PendingMachineInputs(job_dirs)
    try:
        assert pending.root.parent == macOS_temp.resolve()
        assert job_dirs == [pending.root]
        descriptor = pending.stage(source)
        staged = pending.path(descriptor)
        assert staged.read_bytes() == b"frames"
        assert staged.parent.parent == pending.root
        assert descriptor["bytes"] == len(b"frames")
    finally:
        shutil.rmtree(pending.root, ignore_errors=True)

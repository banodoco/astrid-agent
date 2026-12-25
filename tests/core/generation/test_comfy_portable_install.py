"""CPU-only proof of consent, resumability and Portable install custody."""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from dataclasses import FrozenInstanceError
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from filelock import FileLock

from astrid.core.generation import comfy_portable as portable
from tests.core.generation.environment_states import (
    clean_machine,
    fake_disk_usage,
    fake_gpu,
    foreign_destination,
    snapshot,
)


class FakeSteps:
    """Tiny local files, with failures at the same boundaries as real steps."""

    archive_bytes = b"verified fake archive"

    def __init__(self):
        self.download_calls = 0
        self.extract_calls = 0
        self.fail_download_once = False
        self.fail_extract_once = False
        self.omit_files = set()
        self.parts_seen = []
        self.staging_seen = []
        self.steps = portable.Steps(self.download, self.extract, self.missing)

    @property
    def work_calls(self):
        return self.download_calls, self.extract_calls

    def download(self, pin, archive_path, part_path, progress):
        self.download_calls += 1
        archive_path, part_path = Path(archive_path), Path(part_path)
        self.parts_seen.append(part_path.read_bytes() if part_path.exists() else b"")
        archive_path.parent.mkdir(parents=True, exist_ok=True)
        if self.fail_download_once:
            self.fail_download_once = False
            part_path.write_bytes(self.archive_bytes[:6])
            raise InterruptedError("download interrupted")
        part_path.write_bytes(self.archive_bytes)
        archive_path.write_bytes(self.archive_bytes)
        if progress is not None:
            progress("download", len(self.archive_bytes), len(self.archive_bytes))

    def extract(self, archive_path, staging_dir, pin):
        self.extract_calls += 1
        assert Path(archive_path).read_bytes() == self.archive_bytes
        staging_dir = Path(staging_dir)
        self.staging_seen.append(snapshot(staging_dir))
        root = staging_dir / pin["release"]["inner_directory"]
        for relative in pin["release"]["required_files"]:
            if relative in self.omit_files:
                continue
            path = root / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(f"installed {relative}".encode())
        if self.fail_extract_once:
            self.fail_extract_once = False
            raise InterruptedError("extract interrupted")

    def missing(self, root, pin):
        return [
            relative for relative in pin["release"]["required_files"]
            if not (Path(root) / relative).is_file()
        ]


@pytest.fixture
def case(tmp_path):
    machine = clean_machine(tmp_path)
    pin = {
        "schema": "astrid.comfy-portable-pin.v1",
        "platform": "win32",
        "supported_gpu_patterns": [r"RTX (20|30|40|50)\d\d"],
        "note": "Synthetic unit test metadata, not an actual release.",
        "release": {
            "tag": "test-release",
            "url": "https://example.invalid/portable.zip",
            "archive_name": "portable.zip",
            "archive_format": "zip",
            "archive_bytes": len(FakeSteps.archive_bytes),
            "archive_sha256": hashlib.sha256(FakeSteps.archive_bytes).hexdigest(),
            "extracted_bytes": 300,
            "estimated_minutes": 1,
            "inner_directory": "ComfyUI_windows_portable",
            "required_files": ["python_embeded/python.exe", "ComfyUI/main.py"],
            "start_script": "run_nvidia_gpu.bat",
            "launch_args": ["--listen", "127.0.0.1"],
        },
    }
    kwargs = {
        "pin": pin,
        "platform": "win32",
        "gpu": fake_gpu("rtx4090"),
        "disk_usage": fake_disk_usage(30_000_000_000),
        "environ": machine.environ,
    }
    offer = portable.build_offer(machine.destination, **kwargs)
    fake = FakeSteps()
    metadata = machine.destination / ".astrid-install"
    return SimpleNamespace(
        machine=machine,
        pin=pin,
        kwargs=kwargs,
        fake=fake,
        consent=offer["offer_sha256"],
        destination=machine.destination,
        metadata=metadata,
        journal=metadata / "journal.json",
        root=machine.destination / pin["release"]["inner_directory"],
        archive=metadata / "archive" / pin["release"]["archive_name"],
        part=metadata / "archive" / (pin["release"]["archive_name"] + ".part"),
        staging=metadata / "staging",
    )


def apply(case, **overrides):
    kwargs = {**case.kwargs, "steps": case.fake.steps}
    kwargs.update(overrides)
    return portable.install_portable(case.destination, case.consent, **kwargs)


def read_journal(case):
    return json.loads(case.journal.read_text(encoding="utf-8"))


def interrupt_extract(case):
    case.fake.fail_extract_once = True
    with pytest.raises(InterruptedError, match="extract interrupted"):
        apply(case)
    assert read_journal(case)["phase"] == "downloaded"
    assert case.archive.is_file()


def test_steps_are_frozen(case):
    with pytest.raises(FrozenInstanceError):
        case.fake.steps.download = lambda *_: None


@pytest.mark.parametrize(
    ("consent", "code"),
    [(None, "consent_required"), ("wrong", "consent_mismatch"),
     (1, "consent_mismatch"), (True, "consent_mismatch")],
)
def test_consent_refusals_write_nothing(tmp_path, case, consent, code):
    before = snapshot(tmp_path)
    with pytest.raises(portable.PortableError) as caught:
        portable.install_portable(
            case.destination, consent, steps=case.fake.steps, **case.kwargs
        )
    assert caught.value.code == code
    assert snapshot(tmp_path) == before
    assert not case.destination.exists()
    assert case.fake.work_calls == (0, 0)


@pytest.mark.parametrize("reason", ["space", "gpu", "foreign"])
def test_refused_offer_writes_nothing(tmp_path, case, reason):
    kwargs = dict(case.kwargs)
    destination = case.destination
    if reason == "space":
        kwargs["disk_usage"] = fake_disk_usage(1)
        code = "insufficient_space"
    elif reason == "gpu":
        kwargs["gpu"] = fake_gpu("gtx1060")
        code = "unsupported_gpu"
    else:
        destination = foreign_destination(tmp_path)
        code = "destination_occupied"
    offer = portable.build_offer(destination, **kwargs)
    before = snapshot(tmp_path)
    with pytest.raises(portable.PortableError) as caught:
        portable.install_portable(
            destination, offer["offer_sha256"], steps=case.fake.steps, **kwargs
        )
    assert caught.value.code == code
    assert snapshot(tmp_path) == before
    assert not case.destination.exists()
    assert case.fake.work_calls == (0, 0)
    if reason == "foreign":
        assert (destination / "notes.txt").read_text(encoding="utf-8") == "My personal notes.\n"


def test_changed_destination_needs_fresh_consent_before_any_write(tmp_path, case):
    other = case.destination.parent / "Another Portable"
    before = snapshot(tmp_path)
    offer = portable.build_offer(other, **case.kwargs)
    assert offer["status"] == "offered"
    assert offer["offer_sha256"] != case.consent
    with pytest.raises(portable.PortableError) as error:
        portable.install_portable(other, case.consent, steps=case.fake.steps, **case.kwargs)
    assert error.value.code == "consent_mismatch"
    assert snapshot(tmp_path) == before
    assert case.fake.work_calls == (0, 0)


def test_missing_release_refusal_independent_of_production_pin(tmp_path, case):
    # This negative must remain executable after a real production pin lands.
    missing = {**case.pin, "release": None}
    before = snapshot(tmp_path)
    offer = portable.build_offer(case.destination, **{**case.kwargs, "pin": missing})
    assert offer["status"] == "refused"
    assert offer["refusal"]["code"] == "no_verified_release"
    with pytest.raises(portable.PortableError) as error:
        portable.install_portable(
            case.destination, offer["offer_sha256"], steps=case.fake.steps,
            **{**case.kwargs, "pin": missing},
        )
    assert error.value.code == "no_verified_release"
    assert snapshot(tmp_path) == before
    assert case.fake.work_calls == (0, 0)


def test_full_install_has_receipt_correct_paths_and_no_archive(case):
    progress = []
    result = apply(case, progress=lambda *event: progress.append(event))
    assert result == {
        "status": "installed",
        "resumed_from": None,
        "root": str(case.root),
        "comfy_dir": str(case.root / "ComfyUI"),
        "python": str(case.root / "python_embeded" / "python.exe"),
        "release": case.pin["release"]["tag"],
        "kept_previous": None,
    }
    journal = read_journal(case)
    assert journal["schema"] == "astrid.comfy-install-journal.v1"
    assert journal["offer_sha256"] == case.consent
    assert journal["release"] == case.pin["release"]
    assert set(journal) == {"schema", "offer_sha256", "release", "phase", "renaming"}
    assert journal["phase"] == "complete"
    assert journal["renaming"] is False
    receipt = json.loads((case.metadata / "receipt.json").read_text(encoding="utf-8"))
    assert receipt["release"] == result["release"]
    assert receipt["root"] == result["root"]
    assert receipt["python"] == result["python"]
    assert datetime.fromisoformat(receipt["installed_at"]).utcoffset() == timedelta(0)
    assert case.fake.missing(case.root, case.pin) == []
    assert not case.archive.exists()
    assert not case.part.exists()
    assert case.fake.work_calls == (1, 1)
    assert ("download", len(case.fake.archive_bytes), len(case.fake.archive_bytes)) in progress
    assert all(len(event) == 3 for event in progress)


@pytest.mark.parametrize("free_bytes", [30_000_000_000, 0])
def test_complete_install_is_a_no_write_noop(tmp_path, case, free_bytes):
    apply(case)
    kwargs = {**case.kwargs, "disk_usage": fake_disk_usage(free_bytes)}
    before = snapshot(tmp_path)
    offer = portable.build_offer(case.destination, **kwargs)
    assert offer["status"] == "offered"
    assert offer["state"] == "complete"
    assert offer["offer_sha256"] == case.consent
    assert offer["refusal"] is None
    fresh_steps = FakeSteps()
    result = portable.install_portable(
        case.destination, case.consent, steps=fresh_steps.steps, **kwargs
    )
    assert result["status"] == "already_installed"
    assert result["resumed_from"] == "complete"
    assert result["kept_previous"] is None
    assert fresh_steps.work_calls == (0, 0)
    assert snapshot(tmp_path) == before


def test_interrupted_extract_resumes_without_downloading(case):
    interrupt_extract(case)
    assert case.fake.work_calls == (1, 1)
    assert (case.staging / case.pin["release"]["inner_directory"]).is_dir()
    result = apply(case)
    assert result["status"] == "installed"
    assert result["resumed_from"] == "downloaded"
    assert case.fake.work_calls == (1, 2)
    assert read_journal(case)["phase"] == "complete"


def test_interrupted_download_resumes_the_existing_part(case):
    case.fake.fail_download_once = True
    with pytest.raises(InterruptedError, match="download interrupted"):
        apply(case)
    assert read_journal(case)["phase"] == "started"
    assert case.part.read_bytes() == case.fake.archive_bytes[:6]
    assert case.fake.work_calls == (1, 0)
    offer = portable.build_offer(case.destination, **case.kwargs)
    assert offer["resume"] == {"phase": "started", "done_bytes": 0}
    assert offer["peak_bytes"] == portable.peak_bytes(case.pin["release"])
    events = []
    result = apply(case, progress=lambda *event: events.append(event))
    release = case.pin["release"]
    assert events[0] == ("resume_download", 6, release["archive_bytes"] + release["extracted_bytes"])
    assert result["resumed_from"] == "started"
    assert case.fake.work_calls == (2, 1)
    assert case.fake.parts_seen == [b"", case.fake.archive_bytes[:6]]
    assert read_journal(case)["phase"] == "complete"


def test_stale_staging_is_replaced_but_other_destination_files_are_kept(case):
    interrupt_extract(case)
    stale = case.staging / "stale" / "unrelated.txt"
    stale.parent.mkdir()
    stale.write_text("partial extraction", encoding="utf-8")
    personal = case.destination / "my-notes.txt"
    personal.write_text("keep this", encoding="utf-8")
    personal_stat = personal.stat()
    apply(case)
    assert case.fake.staging_seen == [{}, {}]
    assert not stale.exists()
    assert personal.read_text(encoding="utf-8") == "keep this"
    assert personal.stat().st_mtime_ns == personal_stat.st_mtime_ns


def test_incomplete_archive_is_not_promoted_and_archive_is_kept(case):
    case.fake.omit_files = {"python_embeded/python.exe"}
    with pytest.raises(portable.PortableError) as caught:
        apply(case)
    assert caught.value.code == "archive_incomplete"
    assert read_journal(case)["phase"] == "downloaded"
    assert case.archive.read_bytes() == case.fake.archive_bytes
    assert not case.root.exists()
    case.fake.omit_files.clear()
    assert apply(case)["resumed_from"] == "downloaded"
    assert case.fake.work_calls == (1, 2)


def test_crash_after_rename_recovers_without_extracting_again(case, monkeypatch):
    original = portable._write_journal

    def crash_before_extracted(path, record):
        if record["phase"] == "extracted":
            raise InterruptedError("crashed after rename")
        return original(path, record)

    with monkeypatch.context() as patch:
        patch.setattr(portable, "_write_journal", crash_before_extracted)
        with pytest.raises(InterruptedError, match="crashed after rename"):
            apply(case)
    assert read_journal(case)["phase"] == "downloaded"
    assert read_journal(case)["renaming"] is True
    assert case.fake.missing(case.root, case.pin) == []
    assert not (case.staging / case.pin["release"]["inner_directory"]).exists()
    result = apply(case)
    assert result["status"] == "installed"
    assert result["resumed_from"] == "downloaded"
    assert case.fake.work_calls == (1, 1)
    assert read_journal(case)["phase"] == "complete"


def _interrupt_initial_install(destination, pin, gpu, environ, consent, boundary):
    """Run in a fresh process: os._exit deliberately bypasses every finally."""
    destination = Path(destination)
    metadata = destination / ".astrid-install"

    def stop():
        os._exit(73)

    with pytest.MonkeyPatch.context() as patch:
        if boundary == "destination_created":
            mkdir = Path.mkdir

            def interrupt(path, *args, **kwargs):
                mkdir(path, *args, **kwargs)
                if path == destination:
                    stop()

            patch.setattr(Path, "mkdir", interrupt)
        elif boundary == "staging_created":
            mkdtemp = portable.tempfile.mkdtemp

            def interrupt(*args, **kwargs):
                name = mkdtemp(*args, **kwargs)
                if kwargs.get("prefix") == ".astrid-install-init-":
                    stop()
                return name

            patch.setattr(portable.tempfile, "mkdtemp", interrupt)
        elif boundary == "journal_temp_created":
            mkstemp = portable.tempfile.mkstemp

            def interrupt(*args, **kwargs):
                fd, name = mkstemp(*args, **kwargs)
                if kwargs.get("prefix") == ".journal.json.":
                    stop()
                return fd, name

            patch.setattr(portable.tempfile, "mkstemp", interrupt)
        elif boundary in ("before_journal_publish", "after_journal_publish"):
            replace = os.replace

            def interrupt(src, dst, *args, **kwargs):
                journal = Path(dst).name == "journal.json"
                if journal and boundary == "before_journal_publish":
                    stop()
                replace(src, dst, *args, **kwargs)
                if journal:
                    stop()

            patch.setattr(os, "replace", interrupt)
        elif boundary in ("before_metadata_publish", "metadata_published"):
            rename = os.rename

            def interrupt(src, dst, *args, **kwargs):
                publishing = Path(dst) == metadata
                if publishing and boundary == "before_metadata_publish":
                    stop()
                rename(src, dst, *args, **kwargs)
                if publishing:
                    stop()

            patch.setattr(os, "rename", interrupt)
        elif boundary == "lock_file_created":
            open_file = os.open

            def interrupt(path, flags, *args, **kwargs):
                fd = open_file(path, flags, *args, **kwargs)
                if (flags & os.O_CREAT and isinstance(path, (str, os.PathLike))
                        and Path(path) == metadata / "lock"):
                    stop()
                return fd

            patch.setattr(os, "open", interrupt)
        elif boundary == "lock_acquired":
            acquire = FileLock.acquire

            def interrupt(lock, *args, **kwargs):
                acquired = acquire(lock, *args, **kwargs)
                if Path(lock.lock_file) == metadata / "lock":
                    stop()
                return acquired

            patch.setattr(FileLock, "acquire", interrupt)
        else:
            raise AssertionError(f"Unknown interruption: {boundary}")

        def unexpected(*args):
            raise AssertionError("Initial publication must precede all transfer work.")

        portable.install_portable(
            destination, consent, pin=pin, gpu=gpu, environ=environ,
            platform="win32", disk_usage=fake_disk_usage(30_000_000_000),
            steps=portable.Steps(unexpected, unexpected, FakeSteps().missing),
        )
    raise AssertionError(f"Interruption not reached: {boundary}")


@pytest.mark.parametrize(
    "boundary",
    ["destination_created", "staging_created", "journal_temp_created",
     "before_journal_publish", "after_journal_publish", "before_metadata_publish",
     "metadata_published", "lock_file_created", "lock_acquired"],
)
def test_initial_transaction_survives_process_exit(tmp_path, case, boundary):
    personal = case.machine.localappdata / "personal.txt"
    personal.write_bytes(b"keep me")
    payload = [str(case.destination), case.pin, case.kwargs["gpu"],
               case.kwargs["environ"], case.consent, boundary]
    child = subprocess.run(
        [sys.executable, "-c",
         "import json, sys; "
         "from tests.core.generation.test_comfy_portable_install "
         "import _interrupt_initial_install; "
         "_interrupt_initial_install(*json.loads(sys.stdin.read()))"],
        input=json.dumps(payload), text=True, capture_output=True, timeout=60,
        cwd=Path(__file__).resolve().parents[3],
    )
    assert child.returncode == 73, (child.stdout, child.stderr)

    published = boundary in ("metadata_published", "lock_file_created", "lock_acquired")
    assert case.destination.is_dir()
    assert not case.root.exists()
    assert not case.archive.exists()
    assert not case.staging.exists()
    assert case.metadata.exists() == published
    if published:
        assert read_journal(case) == {
            "schema": "astrid.comfy-install-journal.v1",
            "offer_sha256": case.consent, "release": case.pin["release"],
            "phase": "started", "renaming": False,
        }
    else:
        assert not list(case.destination.iterdir())
    if boundary in ("lock_file_created", "lock_acquired"):
        assert (case.metadata / "lock").is_file()
    else:
        assert not (case.metadata / "lock").exists()

    # Pre-publication remnants are separate from the destination. They are
    # never used as authority or cleaned by the next transaction.
    remnants = list(case.destination.parent.glob(".astrid-install-init-*"))
    assert len(remnants) == (0 if published or boundary == "destination_created" else 1)
    retained = {path: snapshot(path) for path in remnants}
    before = snapshot(tmp_path)
    offer = portable.build_offer(case.destination, **case.kwargs)
    assert offer["status"] == "offered"
    assert offer["state"] == ("ours" if published else "empty")
    assert offer["offer_sha256"] == case.consent
    assert offer["peak_bytes"] == portable.peak_bytes(case.pin["release"])
    if published:
        assert offer["resume"] == {"phase": "started", "done_bytes": 0}
    assert snapshot(tmp_path) == before

    result = apply(case)
    assert result["status"] == "installed"
    assert result["resumed_from"] == ("started" if published else None)
    assert read_journal(case)["phase"] == "complete"
    assert read_journal(case)["offer_sha256"] == case.consent
    assert case.fake.work_calls == (1, 1)
    assert case.fake.missing(case.root, case.pin) == []
    assert personal.read_bytes() == b"keep me"
    assert list(case.destination.parent.glob(".astrid-install-init-*")) == remnants
    for path, contents in retained.items():
        assert path.is_dir()
        assert snapshot(path) == contents
    before = snapshot(tmp_path)
    assert apply(case)["status"] == "already_installed"
    assert case.fake.work_calls == (1, 1)
    assert snapshot(tmp_path) == before


@pytest.mark.parametrize("contents", ["empty", "lock_only", "unpublished_journal", "foreign_journal"])
def test_unclaimed_initial_metadata_is_never_adopted(tmp_path, case, monkeypatch, contents):
    case.metadata.mkdir(parents=True)
    if contents == "lock_only":
        (case.metadata / "lock").write_bytes(b"foreign lock")
    elif contents == "unpublished_journal":
        # Even a complete-looking temporary record is not a published journal.
        (case.metadata / ".journal.json.foreign.tmp").write_text(json.dumps({
            "schema": "astrid.comfy-install-journal.v1",
            "offer_sha256": case.consent, "release": case.pin["release"],
            "phase": "started", "renaming": False,
        }), encoding="utf-8")
    elif contents == "foreign_journal":
        case.journal.write_text(json.dumps({"schema": "foreign"}), encoding="utf-8")
    before = snapshot(tmp_path)

    def unexpected(*args, **kwargs):
        pytest.fail("A foreign directory must not acquire a lock or publish a journal.")

    monkeypatch.setattr(portable, "FileLock", unexpected)
    monkeypatch.setattr(portable, "_write_journal", unexpected)
    offer = portable.build_offer(case.destination, **case.kwargs)
    assert offer["status"] == "refused"
    assert offer["state"] == "foreign"
    assert offer["refusal"]["code"] == "destination_occupied"
    assert offer["offer_sha256"] == case.consent
    with pytest.raises(portable.PortableError) as caught:
        apply(case)
    assert caught.value.code == "destination_occupied"
    assert snapshot(tmp_path) == before
    assert case.fake.work_calls == (0, 0)


@pytest.mark.parametrize("foreign", ["empty_metadata", "personal_file"])
def test_foreign_content_appearing_during_initial_publication_is_preserved(
    tmp_path, case, monkeypatch, foreign,
):
    write = portable._write_journal

    def introduce_foreign(path, record):
        write(path, record)
        if foreign == "empty_metadata":
            case.metadata.mkdir()
        else:
            (case.destination / "personal.txt").write_bytes(b"foreign contents")

    monkeypatch.setattr(portable, "_write_journal", introduce_foreign)
    with pytest.raises(portable.PortableError) as caught:
        apply(case)
    assert caught.value.code == "destination_changed"
    assert not case.journal.exists()
    assert not (case.metadata / "lock").exists()
    assert not case.root.exists()
    assert case.fake.work_calls == (0, 0)
    if foreign == "empty_metadata":
        assert case.metadata.is_dir()
        assert not list(case.metadata.iterdir())
    else:
        assert (case.destination / "personal.txt").read_bytes() == b"foreign contents"
        assert not case.metadata.exists()
    assert portable.destination_state(case.destination) == "foreign"
    before = snapshot(tmp_path)
    with pytest.raises(portable.PortableError) as caught:
        apply(case)
    assert caught.value.code == "destination_occupied"
    assert snapshot(tmp_path) == before
    assert case.fake.work_calls == (0, 0)


def test_held_filelock_refuses_another_installer(case):
    case.fake.fail_download_once = True
    with pytest.raises(InterruptedError):
        apply(case)
    with FileLock(str(case.metadata / "lock"), timeout=0):
        with pytest.raises(portable.PortableError) as caught:
            apply(case)
    assert caught.value.code == "install_in_progress"
    assert case.fake.work_calls == (1, 0)
    assert read_journal(case)["phase"] == "started"


def test_journal_with_another_offer_digest_changes_nothing(tmp_path, case):
    interrupt_extract(case)
    journal = read_journal(case)
    journal["offer_sha256"] = "b" * 64
    case.journal.write_text(json.dumps(journal), encoding="utf-8")
    before = snapshot(tmp_path)
    with pytest.raises(portable.PortableError) as caught:
        apply(case)
    assert caught.value.code == "consent_mismatch"
    assert snapshot(tmp_path) == before
    assert case.fake.work_calls == (1, 1)


@pytest.mark.parametrize(
    "state", ["absent", "started", "downloaded", "renaming", "extracted", "complete", "broken_complete"],
)
def test_old_consent_identity_cannot_authorize_or_mutate(tmp_path, case, monkeypatch, state):
    # Reconstruct the exact retired identity independently of product code.
    release = case.pin["release"]
    old_identity = {
        "destination": str(case.destination),
        "release": release["tag"],
        "archive_sha256": release["archive_sha256"],
        "platform": "win32",
        "peak_bytes": max(2 * release["archive_bytes"],
                          release["archive_bytes"] + release["extracted_bytes"]) + (1 << 30),
        "gpu_devices": case.kwargs["gpu"]["devices"],
    }
    old_digest = hashlib.sha256(
        json.dumps(old_identity, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    assert old_digest != case.consent

    if state == "started":
        case.fake.fail_download_once = True
        with pytest.raises(InterruptedError, match="download interrupted"):
            apply(case)
    elif state == "downloaded":
        interrupt_extract(case)
    elif state in ("renaming", "extracted"):
        write = portable._write_journal
        interrupted_phase = "extracted" if state == "renaming" else "complete"

        def interrupt(path, record):
            if record["phase"] == interrupted_phase:
                raise InterruptedError("interrupted journal advance")
            return write(path, record)

        with monkeypatch.context() as patch:
            patch.setattr(portable, "_write_journal", interrupt)
            with pytest.raises(InterruptedError, match="interrupted journal advance"):
                apply(case)
    elif state != "absent":
        apply(case)
        if state == "broken_complete":
            (case.root / "python_embeded" / "python.exe").unlink()

    if state != "absent":
        journal = read_journal(case)
        expected_phase = {"renaming": "downloaded", "broken_complete": "complete"}.get(state, state)
        assert journal["phase"] == expected_phase
        assert journal["renaming"] is (state == "renaming")
        assert journal["release"] == release
        journal["offer_sha256"] = old_digest
        case.journal.write_text(json.dumps(journal), encoding="utf-8")
        personal = case.destination / "personal.txt"
        personal.write_text("keep this", encoding="utf-8")
        journal_before = case.journal.read_bytes()
    before = snapshot(tmp_path)
    calls_before = case.fake.work_calls

    def assert_unchanged():
        assert snapshot(tmp_path) == before
        assert case.fake.work_calls == calls_before
        if state == "absent":
            assert not case.destination.exists()
        else:
            assert case.journal.read_bytes() == journal_before
            assert personal.read_text(encoding="utf-8") == "keep this"

    def unexpected(*args, **kwargs):
        pytest.fail("A retired consent identity must not probe disk or acquire an install lock.")

    monkeypatch.setattr(portable, "FileLock", unexpected)
    kwargs = {**case.kwargs, "disk_usage": unexpected}
    # The retired token itself can never authorize apply, even on a fresh destination.
    with pytest.raises(portable.PortableError) as caught:
        portable.install_portable(case.destination, old_digest, steps=case.fake.steps, **kwargs)
    assert caught.value.code == "consent_mismatch"
    assert_unchanged()

    if state != "absent":
        # A current offer cannot admit an old journal or credit its partial work.
        offer = portable.build_offer(case.destination, **kwargs)
        assert offer["offer_sha256"] == case.consent
        assert offer["status"] == "refused"
        assert offer["refusal"]["code"] == "consent_mismatch"
        assert "resume" not in offer
        assert offer["free_bytes"] is None
        assert offer["peak_bytes"] == portable.peak_bytes(release)
        assert_unchanged()

        # Even fresh, valid v2 consent cannot renew the journal or mutate its tree.
        with pytest.raises(portable.PortableError) as caught:
            portable.install_portable(
                case.destination, case.consent, steps=case.fake.steps, **kwargs,
            )
        assert caught.value.code == "consent_mismatch"
        assert_unchanged()


@pytest.mark.parametrize("situation", ["not_renaming", "still_staged", "incomplete_final"])
def test_unowned_final_root_is_not_replaced(tmp_path, case, situation):
    interrupt_extract(case)
    journal = read_journal(case)
    journal["renaming"] = situation != "not_renaming"
    case.journal.write_text(json.dumps(journal), encoding="utf-8")
    case.root.mkdir()
    (case.root / "personal.txt").write_text("do not move", encoding="utf-8")
    if situation == "incomplete_final":
        shutil.rmtree(case.staging)
    else:
        for relative in case.pin["release"]["required_files"]:
            path = case.root / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("a different installation", encoding="utf-8")
    before = snapshot(tmp_path)
    with pytest.raises(portable.PortableError) as caught:
        apply(case)
    assert caught.value.code == "destination_changed"
    assert snapshot(tmp_path) == before
    assert case.fake.work_calls == (1, 1)


def test_broken_complete_install_is_kept_with_all_remaining_contents(case):
    apply(case)
    (case.root / "python_embeded" / "python.exe").unlink()
    (case.root / "personal.txt").write_text("saved by the person", encoding="utf-8")
    before = snapshot(case.root)
    result = apply(case)
    assert result["status"] == "installed"
    assert result["resumed_from"] == "complete"
    kept = Path(result["kept_previous"])
    assert kept.parent == case.destination
    assert re.fullmatch(re.escape(case.root.name) + r"\.broken-\d{8}T\d{6}", kept.name)
    assert snapshot(kept) == before
    assert (kept / "personal.txt").read_text(encoding="utf-8") == "saved by the person"
    assert not (kept / "python_embeded" / "python.exe").exists()
    assert case.fake.missing(case.root, case.pin) == []
    assert case.fake.work_calls == (2, 2)
    assert read_journal(case)["phase"] == "complete"
    assert read_journal(case)["offer_sha256"] == case.consent


@pytest.mark.parametrize("damage", ["missing", "empty"])
@pytest.mark.parametrize("space", ["zero", "one_below"])
def test_broken_complete_low_space_refuses_before_any_write(tmp_path, case, monkeypatch, damage, space):
    apply(case)
    executable = case.root / "python_embeded" / "python.exe"
    if damage == "missing":
        executable.unlink()
    else:
        executable.write_bytes(b"")
    personal = case.root / "personal.txt"
    personal.write_text("saved by the person", encoding="utf-8")
    # Even a matching archive cannot reduce the peak of a fresh repair.
    case.archive.write_bytes(case.fake.archive_bytes)
    case.part.write_bytes(case.fake.archive_bytes)
    stale = case.staging / "foreign.txt"
    stale.write_bytes(b"unverified staging")
    needed = portable.peak_bytes(case.pin["release"])
    free = 0 if space == "zero" else needed - 1
    kwargs = {**case.kwargs, "disk_usage": fake_disk_usage(free)}
    before = snapshot(tmp_path)
    journal_before = case.journal.read_bytes()
    receipt_before = (case.metadata / "receipt.json").read_bytes()
    calls_before = case.fake.work_calls
    offer = portable.build_offer(case.destination, **kwargs)
    assert offer["status"] == "refused"
    assert offer["refusal"]["code"] == "insufficient_space"
    assert offer["state"] == "ours"
    assert offer["resume"] == {"phase": "complete", "done_bytes": 0}
    assert offer["peak_bytes"] == needed
    assert offer["offer_sha256"] == case.consent

    def unexpected(*args, **kwargs):
        pytest.fail("Insufficient repair space must refuse before any write.")

    monkeypatch.setattr(portable, "FileLock", unexpected)
    monkeypatch.setattr(portable, "_write_journal", unexpected)
    monkeypatch.setattr(portable, "_preserve_broken", unexpected)
    steps = portable.Steps(case.fake.download, case.fake.extract, portable.missing_files)
    with pytest.raises(portable.PortableError) as caught:
        portable.install_portable(case.destination, case.consent, steps=steps, **kwargs)
    assert caught.value.code == "insufficient_space"
    assert case.fake.work_calls == calls_before
    assert case.root.is_dir()
    assert not list(case.destination.glob(case.root.name + ".broken-*"))
    assert case.journal.read_bytes() == journal_before
    assert (case.metadata / "receipt.json").read_bytes() == receipt_before
    assert personal.read_text(encoding="utf-8") == "saved by the person"
    assert case.archive.read_bytes() == case.fake.archive_bytes
    assert snapshot(tmp_path) == before


def test_empty_complete_file_repaired_with_adequate_space(case):
    apply(case)
    executable = case.root / "python_embeded" / "python.exe"
    executable.write_bytes(b"")
    needed = portable.peak_bytes(case.pin["release"])
    steps = portable.Steps(case.fake.download, case.fake.extract, portable.missing_files)
    result = apply(case, steps=steps, disk_usage=fake_disk_usage(needed))
    assert result["status"] == "installed"
    assert result["resumed_from"] == "complete"
    assert (Path(result["kept_previous"]) / "python_embeded" / "python.exe").read_bytes() == b""
    assert not portable.missing_files(case.root, case.pin)
    assert case.fake.work_calls == (2, 2)


@pytest.mark.parametrize("retained", ["started", "absent", "wrong_size", "wrong_hash"])
def test_unverified_retained_allocations_do_not_reduce_peak(tmp_path, case, monkeypatch, retained):
    if retained == "started":
        case.fake.fail_download_once = True
        with pytest.raises(InterruptedError, match="download interrupted"):
            apply(case)
    else:
        interrupt_extract(case)
        if retained == "absent":
            case.archive.unlink()
        elif retained == "wrong_size":
            case.archive.write_bytes(case.fake.archive_bytes + b"x")
        else:
            case.archive.write_bytes(b"x" + case.fake.archive_bytes[1:])
    # All of these logical lengths are unrelated or unverified allocations.
    (case.archive.parent / "foreign.zip").write_bytes(case.fake.archive_bytes)
    case.part.write_bytes(case.fake.archive_bytes)
    case.staging.mkdir(exist_ok=True)
    with (case.staging / "unverified").open("wb") as stream:
        stream.truncate(4096)
    needed = portable.peak_bytes(case.pin["release"])
    kwargs = {**case.kwargs, "disk_usage": fake_disk_usage(needed - 1)}
    before = snapshot(tmp_path)
    calls_before = case.fake.work_calls
    journal_before = case.journal.read_bytes()
    offer = portable.build_offer(case.destination, **kwargs)
    assert offer["refusal"]["code"] == "insufficient_space"
    assert offer["resume"] == {"phase": "started" if retained == "started" else "downloaded",
                               "done_bytes": 0}
    assert offer["peak_bytes"] == needed
    assert offer["offer_sha256"] == case.consent

    def unexpected(*args, **kwargs):
        pytest.fail("Unverified bytes must not admit writes below the full peak.")

    monkeypatch.setattr(portable, "FileLock", unexpected)
    with pytest.raises(portable.PortableError) as caught:
        portable.install_portable(case.destination, case.consent, steps=case.fake.steps, **kwargs)
    assert caught.value.code == "insufficient_space"
    assert case.fake.work_calls == calls_before
    assert case.journal.read_bytes() == journal_before
    assert snapshot(tmp_path) == before


@pytest.mark.parametrize("validation", ["valid", "empty", "step_missing"])
def test_extracted_resume_budgets_only_validated_promoted_work(tmp_path, case, monkeypatch, validation):
    original = portable._write_journal

    def interrupt_completion(path, record):
        if record["phase"] == "complete":
            raise InterruptedError("before complete journal")
        return original(path, record)

    with monkeypatch.context() as patch:
        patch.setattr(portable, "_write_journal", interrupt_completion)
        with pytest.raises(InterruptedError, match="before complete journal"):
            apply(case)
    assert read_journal(case)["phase"] == "extracted"
    if validation == "empty":
        (case.root / "python_embeded" / "python.exe").write_bytes(b"")
    steps = case.fake.steps
    if validation == "step_missing":
        steps = portable.Steps(case.fake.download, case.fake.extract, lambda *_: ["step missing"])
    kwargs = {**case.kwargs, "disk_usage": fake_disk_usage(portable.MARGIN_BYTES)}
    before = snapshot(tmp_path)
    journal_before = case.journal.read_bytes()
    offer = portable.build_offer(case.destination, **kwargs)
    if validation == "empty":
        assert offer["refusal"]["code"] == "insufficient_space"
        assert offer["resume"]["done_bytes"] == 0
        assert offer["peak_bytes"] == portable.peak_bytes(case.pin["release"])
    else:
        assert offer["status"] == "offered"
        assert offer["resume"] == {"phase": "extracted", "done_bytes": case.pin["release"]["extracted_bytes"]}
        assert offer["peak_bytes"] == portable.MARGIN_BYTES
    assert snapshot(tmp_path) == before
    if validation == "valid":
        refused = portable.build_offer(
            case.destination, **{**kwargs, "disk_usage": fake_disk_usage(portable.MARGIN_BYTES - 1)}
        )
        assert refused["refusal"]["code"] == "insufficient_space"
        assert snapshot(tmp_path) == before
        result = portable.install_portable(case.destination, case.consent, steps=steps, **kwargs)
        assert result["resumed_from"] == "extracted"
        assert read_journal(case)["phase"] == "complete"
    else:
        def unexpected(*args, **kwargs):
            pytest.fail("Unvalidated promoted work must not admit writes.")

        monkeypatch.setattr(portable, "FileLock", unexpected)
        with pytest.raises(portable.PortableError) as caught:
            portable.install_portable(case.destination, case.consent, steps=steps, **kwargs)
        assert caught.value.code == "insufficient_space"
        assert case.journal.read_bytes() == journal_before
        assert snapshot(tmp_path) == before
    assert case.fake.work_calls == (1, 1)


def test_locked_recheck_refuses_when_verified_archive_changes(tmp_path, case):
    interrupt_extract(case)
    needed = case.pin["release"]["extracted_bytes"] + portable.MARGIN_BYTES
    journal_before = case.journal.read_bytes()
    staged_before = snapshot(case.staging)
    calls_before = case.fake.work_calls
    checked = []

    def usage(path):
        checked.append(path)
        if len(checked) == 1:
            # External change after the preview's verification but before custody.
            case.archive.write_bytes(b"x" + case.fake.archive_bytes[1:])
        return fake_disk_usage(needed)(path)

    with pytest.raises(portable.PortableError) as caught:
        apply(case, disk_usage=usage)
    assert caught.value.code == "insufficient_space"
    assert len(checked) == 2
    assert case.journal.read_bytes() == journal_before
    assert snapshot(case.staging) == staged_before
    assert case.fake.work_calls == calls_before
    assert not case.root.exists()


def test_resume_offer_counts_existing_bytes_without_changing_consent(tmp_path, case):
    original = portable.build_offer(case.destination, **case.kwargs)
    interrupt_extract(case)
    # The verified archive is reusable; the part and interrupted staging
    # are not. The remaining peak is the full extraction budget plus margin.
    release = case.pin["release"]
    done = release["archive_bytes"]
    assert case.archive.stat().st_size == done
    assert hashlib.sha256(case.archive.read_bytes()).hexdigest() == release["archive_sha256"]
    assert done > 0
    needed = release["extracted_bytes"] + portable.MARGIN_BYTES
    before = snapshot(tmp_path)
    offer = portable.build_offer(
        case.destination, **{**case.kwargs, "disk_usage": fake_disk_usage(needed)}
    )
    assert offer["status"] == "offered"
    assert offer["state"] == "ours"
    assert offer["resume"] == {"phase": "downloaded", "done_bytes": done}
    assert offer["peak_bytes"] == needed
    assert offer["offer_sha256"] == original["offer_sha256"]
    refused = portable.build_offer(
        case.destination, **{**case.kwargs, "disk_usage": fake_disk_usage(needed - 1)}
    )
    assert refused["refusal"]["code"] == "insufficient_space"
    assert refused["offer_sha256"] == original["offer_sha256"]
    assert snapshot(tmp_path) == before


@pytest.mark.parametrize("phase", ["downloaded", "complete"])
@pytest.mark.parametrize("field", ["inner_directory", "archive_name"])
def test_changed_pin_cannot_claim_other_install_paths(tmp_path, case, phase, field):
    if phase == "complete":
        apply(case)
    else:
        interrupt_extract(case)
        # Recreate the exact window after promotion and before its journal write.
        (case.staging / case.pin["release"]["inner_directory"]).rename(case.root)
        journal = read_journal(case)
        journal["renaming"] = True
        case.journal.write_text(json.dumps(journal), encoding="utf-8")
    changed_pin = copy.deepcopy(case.pin)
    if field == "inner_directory":
        changed_pin["release"][field] = "personal"
        personal = case.destination / "personal"
        personal.mkdir()
        (personal / "notes.txt").write_text("do not rename me", encoding="utf-8")
        # A lookalike tree must not be admitted as recovered either.
        if phase == "downloaded":
            for relative in case.pin["release"]["required_files"]:
                path = personal / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b"belongs to the person")
    else:
        changed_pin["release"][field] = "personal.zip"
        personal = case.archive.parent / "personal.zip"
        personal.write_bytes(b"never downloaded by this install")
    changed_kwargs = {**case.kwargs, "pin": changed_pin}
    before = snapshot(tmp_path)
    journal_before = case.journal.read_bytes()
    calls_before = case.fake.work_calls
    personal_files = (
        [path for path in personal.rglob("*") if path.is_file()]
        if personal.is_dir() else [personal]
    )
    personal_before = {path: path.read_bytes() for path in personal_files}

    def assert_unchanged():
        assert snapshot(tmp_path) == before
        assert case.journal.read_bytes() == journal_before
        assert case.fake.work_calls == calls_before
        assert personal.exists()
        assert {path: path.read_bytes() for path in personal_files} == personal_before

    preview = portable.build_offer(case.destination, **changed_kwargs)
    assert_unchanged()
    current_digest = preview["offer_sha256"]
    assert current_digest != case.consent
    assert preview["status"] == "refused"
    assert preview["refusal"]["code"] == "destination_changed"

    with pytest.raises(portable.PortableError) as caught:
        apply(case, pin=changed_pin)
    assert caught.value.code == "consent_mismatch"
    assert_unchanged()

    # A refused preview exposes identity, not permission to install.
    with pytest.raises(portable.PortableError) as caught:
        portable.install_portable(
            case.destination, current_digest, steps=case.fake.steps, **changed_kwargs
        )
    assert caught.value.code == "destination_changed"
    assert_unchanged()


@pytest.mark.parametrize("location", ["metadata", "archive", "staging", "root"])
def test_redirected_install_path_refuses_without_touching_either_tree(tmp_path, case, location):
    interrupt_extract(case)
    outside = tmp_path / "personal"
    outside.mkdir()
    (outside / "notes.txt").write_text("keep me", encoding="utf-8")
    path = {
        "metadata": case.metadata, "archive": case.archive.parent,
        "staging": case.staging, "root": case.root,
    }[location]
    if path.exists():
        path.rename(path.with_name(path.name + ".saved"))
    if location == "metadata":
        # Even a matching journal reached through a link is not owned here.
        original = case.destination / ".astrid-install.saved" / "journal.json"
        (outside / "journal.json").write_bytes(original.read_bytes())
    try:
        path.symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("creating directory symlinks is unavailable on this host")
    before = snapshot(tmp_path)
    with pytest.raises(portable.PortableError) as caught:
        apply(case)
    assert caught.value.code == "destination_changed"
    assert snapshot(tmp_path) == before
    assert (outside / "notes.txt").read_text(encoding="utf-8") == "keep me"
    assert case.fake.work_calls == (1, 1)

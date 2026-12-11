"""Portable installation CLI, with real consent/custody and fake transfer steps."""

from __future__ import annotations

import hashlib
import json
import re
import shlex
import sys
from types import SimpleNamespace

import pytest

from astrid.core.generation import cli, comfy_portable as portable, gpu_environment, targets
from tests.core.generation.environment_states import fake_disk_usage, fake_gpu, foreign_destination, snapshot
from tests.core.generation.test_comfy_portable_install import case  # noqa: F401


@pytest.fixture
def command(case, monkeypatch, capsys):
    for key, value in case.machine.environ.items():
        monkeypatch.setenv(key, value)
    # Do not change the process-wide platform (pytest and pathlib use it).
    monkeypatch.setattr(portable, "sys", SimpleNamespace(platform="win32", stderr=sys.stderr))
    monkeypatch.setattr(portable, "load_pin", lambda: case.pin)
    monkeypatch.setattr(gpu_environment, "detect_nvidia", lambda: fake_gpu("rtx4090"))
    monkeypatch.setattr(portable.shutil, "disk_usage", fake_disk_usage(30_000_000_000))
    monkeypatch.setattr(portable, "default_steps", lambda: case.fake.steps)

    def unexpected(*args, **kwargs):
        pytest.fail("Portable setup must not enter the generation facade or open its client.")

    monkeypatch.setattr(cli, "_open_client", unexpected)
    monkeypatch.setattr(cli, "_generate_facade", unexpected)

    def run(*args):
        return cli.main(["install-comfyui", *args])

    return run


def test_help_and_flags(command, case, capsys, tmp_path):
    before = snapshot(tmp_path)
    with pytest.raises(SystemExit) as caught:
        cli.main(["--help"])
    assert caught.value.code == 0
    assert "install-comfyui" in capsys.readouterr().out
    with pytest.raises(SystemExit) as caught:
        command("--help")
    assert caught.value.code == 0
    help_text = capsys.readouterr().out
    assert "no cost" in help_text
    assert "--destination" in help_text
    assert "--apply OFFER_SHA256" in help_text
    assert "--json" in help_text
    assert "--url" not in help_text and "--archive" not in help_text
    for option in ("--url", "--comfy-url", "--archive"):
        with pytest.raises(SystemExit) as caught:
            command(option, "https://example.invalid/elsewhere.zip")
        assert caught.value.code == 2
        capsys.readouterr()
    existing = cli._parser().parse_args(["fetch-models", "entry", "mode", "--comfy-url",
                                       "http://127.0.0.1:8188"])
    assert (existing.entry, existing.mode, existing.comfy_url) == (
        "entry", "mode", "http://127.0.0.1:8188"
    )
    assert snapshot(tmp_path) == before
    assert case.fake.work_calls == (0, 0)


def test_offer_and_decline_write_nothing(command, case, capsys, tmp_path):
    before = snapshot(tmp_path)
    assert command() == 0
    text = capsys.readouterr()
    assert "no cost" in text.out
    assert case.consent in text.out
    assert str(case.destination) in text.out
    assert text.err == ""
    assert command("--destination", str(case.destination), "--json") == 0
    output = capsys.readouterr()
    offer = json.loads(output.out)
    assert offer["status"] == "offered"
    assert offer["offer_sha256"] == case.consent
    assert offer["destination"] == str(case.destination)
    assert offer["cost_usd"] == 0
    assert output.err == ""
    assert snapshot(tmp_path) == before
    assert case.fake.work_calls == (0, 0)
    assert targets.read_target() is None


@pytest.mark.parametrize("name", ["Comfy UI", "O'Brien", "O'Brien Comfy UI"],
                         ids=["spaces", "apostrophe", "both"])
@pytest.mark.parametrize("shell", ["powershell", "posix"])
def test_printed_confirmation_round_trip(command, case, capsys, tmp_path, monkeypatch, name, shell):
    destination = case.destination.parent / name
    before = snapshot(tmp_path)
    assert command("--destination", str(destination), "--json") == 0
    output = capsys.readouterr()
    offer = json.loads(output.out)
    assert output.err == ""
    assert offer["status"] == "offered"
    assert offer["destination"] == str(destination)
    assert offer["offer_sha256"] == portable.build_offer(destination, **case.kwargs)["offer_sha256"]

    # Exercise Windows rendering on the CPU runner without changing pathlib's
    # or the process's platform. Only the renderer checks portable.os.name.
    with monkeypatch.context() as patch:
        patch.setattr(portable, "os", SimpleNamespace(
            **{**vars(portable.os), "name": "nt" if shell == "powershell" else "posix"}
        ))
        assert command("--destination", str(destination)) == 0
    output = capsys.readouterr()
    assert output.err == ""
    assert str(destination) in output.out
    confirmation = output.out.split("To confirm: ", 1)[1].strip()
    if shell == "powershell":
        # Decode PowerShell's single-quoted literal grammar independently:
        # only a doubled apostrophe represents an apostrophe in the value.
        match = re.fullmatch(
            r"astrid generate install-comfyui --destination '((?:[^']|'')*)' --apply ([0-9a-f]{64})",
            confirmation,
        )
        assert match is not None
        argv = ["astrid", "generate", "install-comfyui", "--destination",
                match[1].replace("''", "'"), "--apply", match[2]]
    else:
        argv = shlex.split(confirmation)
    assert argv == ["astrid", "generate", "install-comfyui", "--destination",
                    str(destination), "--apply", offer["offer_sha256"]]
    assert snapshot(tmp_path) == before
    assert case.fake.work_calls == (0, 0)
    assert targets.read_target() is None

    # Feed the decoded command to the real CLI and fake transfer steps:
    # the exact preview digest must admit exactly the requested destination.
    assert command(*argv[3:], "--json") == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "installed"
    assert payload["root"] == str(destination / case.pin["release"]["inner_directory"])
    assert case.fake.work_calls == (1, 1)


@pytest.mark.parametrize(("reason", "message"), [
    ("unsupported_platform", "Windows install"),
    ("no_gpu", "No usable NVIDIA GPU"),
    ("unsupported_gpu", "Unsupported NVIDIA GPU"),
    ("no_verified_release", "No verified official"),
    ("destination_invalid", "absolute folder path"),
    ("destination_occupied", "A different folder is already there"),
    ("insufficient_space", "bytes are free"),
])
def test_refusals_are_read_only(command, case, capsys, tmp_path, monkeypatch, reason, message):
    destination = case.destination
    if reason == "unsupported_platform":
        monkeypatch.setattr(portable.sys, "platform", "linux")
    elif reason == "no_gpu":
        monkeypatch.setattr(gpu_environment, "detect_nvidia", lambda: fake_gpu("none"))
    elif reason == "unsupported_gpu":
        monkeypatch.setattr(gpu_environment, "detect_nvidia", lambda: fake_gpu("gtx1060"))
    elif reason == "no_verified_release":
        monkeypatch.setattr(portable, "load_pin", lambda: {**case.pin, "release": None})
    elif reason == "destination_invalid":
        destination = "relative"
    elif reason == "destination_occupied":
        destination = foreign_destination(tmp_path)
    elif reason == "insufficient_space":
        monkeypatch.setattr(portable.shutil, "disk_usage", fake_disk_usage(1))
    before = snapshot(tmp_path)
    args = ("--destination", str(destination))
    assert command(*args) == 2
    output = capsys.readouterr()
    assert message in output.out
    assert "Nothing was written." in output.out
    assert output.err == ""
    assert command(*args, "--json") == 2
    output = capsys.readouterr()
    offer = json.loads(output.out)
    assert offer["status"] == "refused"
    assert offer["refusal"]["code"] == reason
    assert message in offer["refusal"]["message"]
    assert snapshot(tmp_path) == before
    assert case.fake.work_calls == (0, 0)
    assert targets.read_target() is None


def test_confirm_attaches_and_second_apply_is_safe(command, case, capsys, tmp_path):
    previous = targets.TargetRecord(layout="desktop", endpoint="http://127.0.0.1:8190",
                                    root=str(tmp_path / "old"))
    targets.save_target(previous)
    assert command("--json") == 0
    consent = json.loads(capsys.readouterr().out)["offer_sha256"]
    args = ("--destination", str(case.destination), "--apply", consent, "--json")
    assert command(*args) == 0
    output = capsys.readouterr()
    script = case.root / case.pin["release"]["start_script"]
    payload = json.loads(output.out)
    assert payload == {
        "status": "installed",
        "root": str(case.root),
        "python": str(case.root / "python_embeded" / "python.exe"),
        "endpoint": "http://127.0.0.1:8188",
        "kept_previous": None,
        "previous_target": previous.as_dict(),
        "undo": payload["undo"],
        "next_action": {"who": "person",
                        "text": f"Start ComfyUI by opening {script}. Then ask me to check again."},
        "then": "astrid generate targets --json",
    }
    assert "Downloading ComfyUI:" in output.err
    assert "Unpacking ComfyUI" in output.err
    assert "Checking the install" in output.err
    record = targets.read_target()
    assert record.endpoint == payload["endpoint"]
    assert record.layout == "portable"
    assert record.python == payload["python"]
    from astrid.core.generation import settings
    assert settings.placement_default() == {"kind": "attached", "endpoint": payload["endpoint"]}
    before = snapshot(tmp_path)
    version = settings.read().version
    assert command(*args) == 0
    again = capsys.readouterr()
    assert json.loads(again.out) == {**payload, "status": "already_installed"}
    assert "Downloading ComfyUI:" not in again.err
    assert "Unpacking ComfyUI" not in again.err
    assert snapshot(tmp_path) == before
    assert settings.read().version == version
    assert case.fake.work_calls == (1, 1)
    undo = shlex.split(payload["undo"])
    assert undo[:2] == ["astrid", "generate"]
    assert cli.main(undo[2:]) == 0
    assert targets.read_target() == previous
    assert settings.placement_default() == {}
    assert case.root.is_dir()


def test_unrelated_settings_changed_during_install_do_not_block_attachment(
    command, case, capsys, monkeypatch,
):
    from astrid.core.generation import settings

    def extract(archive_path, staging_dir, pin):
        case.fake.extract(archive_path, staging_dir, pin)
        targets.update_config(lambda doc: doc.update(library={"path": "during-install"}))
        settings.update(lambda doc: doc.update(models={"trust_unchanged": False}))

    monkeypatch.setattr(portable, "default_steps", lambda: portable.Steps(
        case.fake.download, extract, case.fake.missing,
    ))
    assert command("--apply", case.consent, "--json") == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "installed"
    assert targets.read_target().layout == "portable"
    assert settings.placement_default() == {"kind": "attached", "endpoint": payload["endpoint"]}
    assert targets.read_config()["library"] == {"path": "during-install"}
    assert settings.read().content["models"] == {"trust_unchanged": False}
    assert cli.main(shlex.split(payload["undo"])[2:]) == 0
    assert targets.read_target() is None
    assert settings.placement_default() == {}
    assert targets.read_config()["library"] == {"path": "during-install"}
    assert settings.read().content["models"] == {"trust_unchanged": False}
    assert case.fake.work_calls == (1, 1)


def test_runtime_unavailable_at_confirmation_does_not_authorize_later_attachment(
    command, case, capsys, monkeypatch,
):
    from astrid.core.generation import settings

    store = settings.current_store

    def download(pin, archive_path, part_path, progress):
        # Runtime becomes reachable while the confirmed install is in progress.
        monkeypatch.setattr(settings, "current_store", store)
        case.fake.download(pin, archive_path, part_path, progress)

    monkeypatch.setattr(settings, "current_store", lambda client=None: None)
    monkeypatch.setattr(portable, "default_steps", lambda: portable.Steps(
        download, case.fake.extract, case.fake.missing,
    ))
    assert command("--apply", case.consent, "--json") == 1
    output = capsys.readouterr()
    assert output.out == ""
    error = json.loads(output.err.splitlines()[-1])["error"]
    assert error["code"] == "attachment_unavailable"
    assert "Confirm attachment again" in error["message"]
    assert case.root.is_dir()
    assert json.loads(case.journal.read_text())["phase"] == "complete"
    assert not (case.metadata / "attachment.json").exists()
    assert targets.read_target() is None
    assert settings.placement_default() == {}
    assert case.fake.work_calls == (1, 1)

    # A new explicitly confirmed invocation may attach the retained install.
    assert command("--apply", case.consent, "--json") == 0
    assert json.loads(capsys.readouterr().out)["status"] == "already_installed"
    assert targets.read_target().layout == "portable"
    assert case.fake.work_calls == (1, 1)


def test_wrong_digest_reports_new_offer_and_writes_nothing(command, case, capsys, tmp_path):
    before = snapshot(tmp_path)
    assert command("--apply", "wrong", "--json") == 1
    output = capsys.readouterr()
    assert output.out == ""
    error, offer = output.err.split("\n", 1)
    assert json.loads(error)["error"]["code"] == "consent_mismatch"
    assert case.consent in offer and "To confirm:" in offer
    assert snapshot(tmp_path) == before
    assert case.fake.work_calls == (0, 0)
    assert targets.read_target() is None


def test_step_error_and_resume_progress(command, case, capsys, monkeypatch):
    # Keep this witness's original 100-byte download + 300-byte extraction
    # setup, but supply real matching bytes and a hash for RS1.1 verification.
    # Do not change the shared fixture or the retained progress assertion.
    case.fake.archive_bytes = case.fake.archive_bytes.ljust(100, b"\0")
    release = case.pin["release"]
    release["archive_bytes"] = len(case.fake.archive_bytes)
    release["archive_sha256"] = hashlib.sha256(case.fake.archive_bytes).hexdigest()
    case.consent = portable.build_offer(case.destination, **case.kwargs)["offer_sha256"]

    def interrupted(pin, archive_path, part_path, progress):
        part_path.write_bytes(case.fake.archive_bytes[:6])
        raise portable.PortableError("download_interrupted", "Try again.")

    monkeypatch.setattr(portable, "default_steps", lambda: portable.Steps(
        interrupted, case.fake.extract, case.fake.missing,
    ))
    assert command("--apply", case.consent, "--json") == 1
    output = capsys.readouterr()
    assert output.out == ""
    assert json.loads(output.err)["error"] == {
        "code": "download_interrupted", "message": "Try again.",
    }
    assert targets.read_target() is None
    monkeypatch.setattr(portable, "default_steps", lambda: case.fake.steps)
    assert command("--apply", case.consent) == 0
    output = capsys.readouterr()
    assert "Picking up where we left off: 6 of 400 done." in output.err
    assert "ComfyUI is installed." in output.out
    assert "Start ComfyUI by opening" in output.out
    assert "astrid generate targets --json" in output.out

from __future__ import annotations

import hashlib
import json
import os
import socket
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from astrid.core.execution import _child_import_receipt as receipt
from astrid.core.execution.generic_host import GenericPackHost

_AGENT_ROOT = Path(__file__).resolve().parents[3]
_PACK_ROOT = _AGENT_ROOT / "astrid" / "packs"


def _send(channel, packet):
    channel.sendall(len(packet).to_bytes(4, "big") + packet)


@pytest.fixture
def leaf_cleanup(monkeypatch):
    """These offline commands spawn no descendants; reap their real leader.

    Production custody is covered by its own tests. A full Darwin census is
    unavailable in this test sandbox, and is unrelated to import observation.
    """
    from astrid.core.execution import generic_host

    monkeypatch.setattr(generic_host, "_terminate_process_group", lambda process: process.wait(timeout=5))


def _host(tmp_path: Path) -> GenericPackHost:
    host = GenericPackHost(pack_roots=[_PACK_ROOT], attempt_root=tmp_path / "attempts")
    (tmp_path / "support").mkdir()
    host.evidence_status_path = tmp_path / "support" / "evidence-status.json"
    return host






def _invoke(host: GenericPackHost, capability_id: str, inputs: dict[str, object],
            tmp_path: Path, *, bridge=None):
    host.discover()
    attempt = tmp_path / "attempt"
    output = attempt / "outputs"
    output.mkdir(parents=True)
    return host._run_command_definition(
        host.capabilities[capability_id], inputs, output, attempt,
        child_bridge=bridge,
        import_binding={
            "task_id": "task-local", "run_id": "run-local", "attempt_id": "attempt-local",
            "fence": 1, "runtime_epoch": 1, "operation_id": "operation-local",
            "submission_id": "submission-local",
        },
    )


class _SocketBridge:
    """Minimal inherited bridge transport; the validator makes no bridge calls."""

    def __init__(self) -> None:
        self.host_socket, self.child_socket = socket.socketpair()

    def inherited_fd(self) -> int:
        return self.child_socket.fileno()

    def launched(self) -> None:
        self.child_socket.close()

    def close(self) -> None:
        self.child_socket.close()
        self.host_socket.close()


def _validate_inputs(tmp_path: Path) -> dict[str, object]:
    workflow = tmp_path / "workflow.json"
    workflow.write_text('{"nodes": [{"id": 1, "type": "Integer", "widgets_values": [7]}], "links": []}', encoding="utf-8")
    return {"workflow": str(workflow)}


def test_direct_validator_subprocess_records_action_entry_and_host_binding(tmp_path: Path, leaf_cleanup, monkeypatch) -> None:
    monkeypatch.setenv("PYTHONPATH", str(tmp_path / "launcher-only-source"))
    host = _host(tmp_path)
    result = _invoke(host, "vibecomfy.validate", _validate_inputs(tmp_path), tmp_path)
    ref = _reference(result.payload["child_import_receipt"])
    assert ref["observation"] == "recorded"
    path = host.evidence_status_path.parent / "child-import-receipts" / f"{ref['launch_id']}.json"
    stored = json.loads(path.read_bytes())
    assert stored["binding"]["task_id"] == "task-local"
    assert stored["binding"]["attempt_id"] == "attempt-local"
    action = next(row for row in stored["observations"] if row["phase"] == "action_entry")
    validate = next(row for row in action["modules"] if row["module_name"] == "__main__")
    assert validate["status"] == "loaded"
    assert Path(validate["resolved_path"]).resolve() == (
        _PACK_ROOT / "vibecomfy" / "actions" / "validate" / "run.py"
    ).resolve()
    assert all(row["status"] == "not_loaded" for row in action["modules"]
               if row["module_name"] in {"astrid.core.execution.generic_host",
                                          "astrid.core.execution._child_bridge"})


def test_bridge_wrapped_validator_records_worker_and_action_entry(tmp_path: Path, leaf_cleanup) -> None:
    host = _host(tmp_path)
    bridge = _SocketBridge()
    try:
        result = _invoke(
            host, "vibecomfy.validate", _validate_inputs(tmp_path), tmp_path, bridge=bridge,
        )
    finally:
        bridge.close()
    ref = _reference(result.payload["child_import_receipt"])
    assert ref["observation"] == "recorded"
    path = host.evidence_status_path.parent / "child-import-receipts" / f"{ref['launch_id']}.json"
    stored = json.loads(path.read_bytes())
    assert [row["phase"] for row in stored["observations"]] == ["worker_entry", "action_entry"]
    assert stored["child"]["pid"] != os.getpid()
    worker = stored["observations"][0]
    assert worker["modules"][0]["spec_name"] == "astrid.core.execution.generic_host_worker"
    assert worker["modules"][0]["sha256"] == hashlib.sha256(Path(worker["modules"][0]["resolved_path"]).read_bytes()).hexdigest()
    assert worker["pid"] == stored["child"]["pid"]
    assert worker["process_birth_id"] == stored["child"]["process_birth_id"]




def _reference(value: object) -> dict[str, object]:
    assert isinstance(value, dict)
    assert set(value) == {
        "schema_version", "launch_id", "sha256", "observation", "persistence",
    }
    assert value["schema_version"] == 1
    assert isinstance(value["launch_id"], str) and len(value["launch_id"]) == 32
    assert value["observation"] in {"recorded", "unavailable", "invalid"}
    assert value["persistence"] in {"recorded", "failed"}
    digest = value["sha256"]
    assert digest == "unavailable" or (
        isinstance(digest, str) and len(digest) == 64
        and all(char in "0123456789abcdef" for char in digest)
    )
    return value


def test_action_entry_snapshot_uses_only_current_modules_and_hashes_loaded_files() -> None:
    observed = receipt._snapshot("action_entry")
    assert set(observed) == {"pid", "process_birth_id", "observed_at_utc", "phase", "modules"}
    assert observed["pid"] == os.getpid()
    assert observed["process_birth_id"] == receipt._birth(os.getpid())
    assert observed["phase"] == "action_entry"
    assert isinstance(observed["observed_at_utc"], str) and observed["observed_at_utc"]
    modules = observed["modules"]
    assert isinstance(modules, list) and len(modules) == len(receipt._MODULES)
    names = {row["module_name"] for row in modules}
    assert "__main__" in names
    for row in modules:
        assert set(row) == {
            "module_name", "status", "actual_file", "resolved_path", "sha256",
            "spec_name", "import_mode",
        }
        assert row["status"] in {"loaded", "not_loaded", "unavailable"}
        if row["status"] == "loaded":
            path = Path(row["resolved_path"])
            assert path.is_absolute()
            assert row["sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()
        else:
            assert row["sha256"] == "unavailable"


def test_host_binds_receipt_to_owned_child_and_persists_private_bounded_record(tmp_path: Path) -> None:
    host = _host(tmp_path)
    binding = {
        "task_id": "task-1", "run_id": "run-1", "attempt_id": "attempt-1",
        "fence": 3, "runtime_epoch": 4, "parent_task_id": "parent-task",
        "parent_attempt_id": "parent-attempt", "operation_id": "op-1",
        "submission_id": "submission-1",
    }
    receipt_writer = receipt.ChildImportReceipt(
        host, capability_id="vibecomfy.validate", binding=binding,
    )
    try:
        env: dict[str, str] = {}
        (fd,) = receipt_writer.prepare(env)
        assert env == {"_ASTRID_CHILD_IMPORT_FD": str(fd)}
        child_socket = socket.socket(fileno=os.dup(fd))
        main = sys.modules["__main__"]
        old_spec = main.__spec__
        main.__spec__ = SimpleNamespace(name="astrid.packs.vibecomfy.actions.validate.run")
        try:
            _send(child_socket, json.dumps(receipt._snapshot("action_entry"), separators=(",", ":")).encode())
        finally:
            main.__spec__ = old_spec
        child_socket.close()

        process = SimpleNamespace(pid=os.getpid())
        receipt_writer.launched(process)
        ref = _reference(receipt_writer.finish())
    finally:
        receipt_writer.close()

    assert ref["observation"] == "recorded"
    assert ref["persistence"] == "recorded"
    path = host.evidence_status_path.parent / "child-import-receipts" / f"{ref['launch_id']}.json"
    assert path.exists()
    assert path.stat().st_mode & 0o777 == 0o600
    assert path.parent.stat().st_mode & 0o777 == 0o700
    raw = path.read_bytes()
    assert len(raw) <= 64 * 1024
    assert hashlib.sha256(raw).hexdigest() == ref["sha256"]
    stored = json.loads(raw)
    assert stored["binding"] == binding
    assert stored["capability_id"] == "vibecomfy.validate"
    assert stored["child"] == {
        "pid": os.getpid(), "process_birth_id": receipt._birth(os.getpid()),
    }


def test_receipt_does_not_accept_child_supplied_host_or_task_identity(tmp_path: Path) -> None:
    host = _host(tmp_path)
    writer = receipt.ChildImportReceipt(
        host, capability_id="h3_av.transform",
        binding={"task_id": "host-task", "attempt_id": "host-attempt", "fence": 2},
    )
    try:
        env: dict[str, str] = {}
        (fd,) = writer.prepare(env)
        child_socket = socket.socket(fileno=os.dup(fd))
        _send(child_socket, json.dumps({
            "host": {"pid": -1, "birth_id": "forged"},
            "binding": {"task_id": "forged-task", "attempt_id": "forged-attempt", "fence": 99},
            "observations": [],
        }, separators=(",", ":")).encode())
        child_socket.close()
        writer.launched(SimpleNamespace(pid=os.getpid()))
        ref = _reference(writer.finish())
    finally:
        writer.close()

    assert ref["observation"] in {"invalid", "unavailable"}
    assert ref["persistence"] == "recorded"
    path = host.evidence_status_path.parent / "child-import-receipts" / f"{ref['launch_id']}.json"
    stored = json.loads(path.read_bytes())
    assert stored["binding"]["task_id"] == "host-task"
    assert stored["binding"]["attempt_id"] == "host-attempt"
    assert stored["host"]["pid"] == os.getpid()
    assert stored["host"]["process_birth_id"] == receipt._birth(os.getpid())


def test_receipt_marks_missing_child_observation_and_persistence_failure(tmp_path: Path, monkeypatch) -> None:
    host = _host(tmp_path)
    writer = receipt.ChildImportReceipt(host, capability_id="vibecomfy.validate")
    try:
        env: dict[str, str] = {}
        writer.prepare(env)
        writer.launched(SimpleNamespace(pid=os.getpid()))
        monkeypatch.setattr(receipt.Path, "mkdir", lambda *args, **kwargs: (_ for _ in ()).throw(OSError("disk unavailable")))
        ref = _reference(writer.finish())
    finally:
        writer.close()
    assert ref["observation"] == "unavailable"
    assert ref["persistence"] == "failed"
    assert ref["sha256"] == "unavailable"


def test_child_receipt_rejects_oversized_packet(tmp_path: Path) -> None:
    host = _host(tmp_path)
    writer = receipt.ChildImportReceipt(host, capability_id="vibecomfy.validate")
    try:
        env: dict[str, str] = {}
        (fd,) = writer.prepare(env)
        child_socket = socket.socket(fileno=os.dup(fd))
        _send(child_socket, b"x" * 30000)
        child_socket.close()
        writer.launched(SimpleNamespace(pid=os.getpid()))
        ref = _reference(writer.finish())
    finally:
        writer.close()
    assert ref["observation"] == "invalid"




@pytest.mark.parametrize("file_value", [None, "/missing/module.py", "x" * 1025])
def test_loaded_module_with_unavailable_file_is_explicit(tmp_path, monkeypatch, file_value):
    from types import ModuleType

    name = "astrid.packs.vibecomfy.actions.validate.run"
    monkeypatch.delitem(sys.modules, name, raising=False)
    absent = receipt._module(name)
    assert absent["status"] == "not_loaded"
    assert name not in sys.modules
    module = ModuleType(name)
    module.__file__ = file_value
    monkeypatch.setitem(sys.modules, name, module)
    observed = receipt._module(name)
    assert observed["status"] == "unavailable"
    assert observed["sha256"] == "unavailable"
    assert observed["import_mode"] == "already_loaded"


def test_launcher_configuration_and_host_hashes_cannot_replace_child_observation(tmp_path):
    host = _host(tmp_path)
    host._child_import_host_context = {"source_checkout": "/launcher/candidate", "source_closure_digest": "f" * 64}
    writer = receipt.ChildImportReceipt(host, "vibecomfy.validate", {"task_id": "owned-task"})
    env = {"PYTHONPATH": "/launcher/candidate", "_ASTRID_CHILD_IMPORT_FD": "123456"}
    writer.prepare(env)
    writer.launched(SimpleNamespace(pid=os.getpid()))
    reference = writer.finish()
    assert reference["observation"] == "unavailable"
    path = host.evidence_status_path.parent / "child-import-receipts" / (reference["launch_id"] + ".json")
    assert json.loads(path.read_bytes())["observations"] == []
    assert "/launcher" not in json.dumps(reference)


@pytest.mark.parametrize("workload_fails", [False, True])
def test_receipt_write_failure_preserves_actual_child_outcome(tmp_path, monkeypatch, leaf_cleanup, caplog, workload_fails):
    from astrid.core.execution.generic_host import HostError

    host = _host(tmp_path)
    inputs = _validate_inputs(tmp_path)
    if workload_fails:
        Path(inputs["workflow"]).write_text('{"nodes":[],"links":[]}')

    def fail_write(*args):
        raise OSError("EVIDENCE_SECRET_EXCEPTION_TEXT")

    monkeypatch.setattr(receipt.ChildImportReceipt, "_persist", fail_write)
    if workload_fails:
        with pytest.raises(HostError, match="workflow validation reported errors") as failure:
            _invoke(host, "vibecomfy.validate", inputs, tmp_path)
        reference = failure.value.child_import_receipt
        assert "EVIDENCE_SECRET" not in str(failure.value)
    else:
        result = _invoke(host, "vibecomfy.validate", inputs, tmp_path)
        assert result.returncode == 0
        reference = result.payload["child_import_receipt"]
    assert _reference(reference)["persistence"] == "failed"
    assert reference["observation"] == "recorded"
    assert "child import receipt persistence failed" in caplog.text
    assert "EVIDENCE_SECRET" not in caplog.text + json.dumps(reference)


def _install_module(monkeypatch, name, file_value, spec_name=None):
    from types import ModuleType

    module = ModuleType(name)
    module.__file__ = file_value
    module.__spec__ = SimpleNamespace(name=spec_name or name)
    monkeypatch.setitem(sys.modules, name, module)
    return module


def test_host_launch_records_loaded_runtime_client_at_observation(tmp_path, monkeypatch) -> None:
    path = tmp_path / "astrid_runtime_client.py"
    path.write_bytes(b"client-v1\n")
    _install_module(monkeypatch, "astrid_runtime_client", str(path))
    first = receipt._snapshot("host_launch", modules=receipt._HOST_MODULES)
    row = first["modules"][-1]
    assert row["module_name"] == "astrid_runtime_client"
    assert row["status"] == "loaded"
    assert row["spec_name"] == "astrid_runtime_client"
    assert row["actual_file"] == str(path)
    assert row["resolved_path"] == str(path.resolve())
    assert row["sha256"] == hashlib.sha256(b"client-v1\n").hexdigest()
    assert row["import_mode"] == "already_loaded"
    path.write_bytes(b"client-v2\n")
    host = _host(tmp_path)
    writer = receipt.ChildImportReceipt(host, "vibecomfy.validate")
    assert writer.host_observation["phase"] == "host_launch"
    assert writer.host_observation["pid"] == os.getpid()
    assert writer.host_observation["process_birth_id"] == receipt._birth(os.getpid())
    assert [r["module_name"] for r in writer.host_observation["modules"]] == [
        *receipt._MODULES, "astrid_runtime_client",
    ]
    assert "astrid_runtime_client" not in receipt._MODULES
    host_row = writer.host_observation["modules"][-1]
    assert host_row["spec_name"] == "astrid_runtime_client"
    assert host_row["resolved_path"] == str(path.resolve())
    assert host_row["sha256"] == hashlib.sha256(b"client-v2\n").hexdigest()
    assert host_row["sha256"] != row["sha256"]
    writer.launched(SimpleNamespace(pid=os.getpid()))
    ref = _reference(writer.finish())
    writer.close()
    assert ref["persistence"] == "recorded"
    receipt_path = host.evidence_status_path.parent / "child-import-receipts" / f"{ref['launch_id']}.json"
    raw = receipt_path.read_bytes()
    assert receipt_path.stat().st_mode & 0o777 == 0o600
    assert receipt_path.parent.stat().st_mode & 0o777 == 0o700
    assert hashlib.sha256(raw).hexdigest() == ref["sha256"]
    stored = json.loads(raw)
    parent_row = stored["host_observation"]["modules"][-1]
    assert parent_row == host_row
    assert parent_row["module_name"] == "astrid_runtime_client"
    assert parent_row["status"] == "loaded"
    assert parent_row["spec_name"] == "astrid_runtime_client"
    assert parent_row["actual_file"] == str(path)
    assert parent_row["resolved_path"] == str(path.resolve())
    assert parent_row["sha256"] == hashlib.sha256(b"client-v2\n").hexdigest()
    assert parent_row["import_mode"] == "already_loaded"
    assert ref["sha256"] != parent_row["sha256"]
    assert "astrid_runtime_client" not in json.dumps(ref)
    assert str(path) not in json.dumps(ref)
    assert parent_row["sha256"] not in json.dumps(ref)


def test_host_launch_marks_unloaded_runtime_client_without_importing(monkeypatch) -> None:
    monkeypatch.delitem(sys.modules, "astrid_runtime_client", raising=False)
    observed = receipt._snapshot("host_launch", modules=receipt._HOST_MODULES)
    expected = {
        "module_name": "astrid_runtime_client", "status": "not_loaded",
        "actual_file": "unavailable", "resolved_path": "unavailable",
        "sha256": "unavailable", "spec_name": "unavailable", "import_mode": "not_loaded",
    }
    assert observed["modules"][-1] == expected
    assert receipt._module("astrid_runtime_client", modules=receipt._HOST_MODULES) == expected
    assert "astrid_runtime_client" not in sys.modules


@pytest.mark.parametrize("kind", ["missing", "oversized", "permission"])
def test_host_runtime_client_unavailable_when_unreadable_or_oversized(tmp_path, monkeypatch, kind) -> None:
    if kind == "oversized":
        file_path = tmp_path / "astrid_runtime_client.py"
        with file_path.open("wb") as stream:
            stream.seek(receipt._MAX_FILE)
            stream.write(b"x")
    elif kind == "permission":
        file_path = tmp_path / "astrid_runtime_client.py"
        file_path.write_bytes(b"client\n")
    else:
        file_path = tmp_path / "missing" / "astrid_runtime_client.py"
    _install_module(monkeypatch, "astrid_runtime_client", str(file_path))
    if kind == "permission":
        target = file_path.resolve()
        original_open = receipt.os.open

        def guarded_open(path_arg, flags, *args, **kwargs):
            try:
                candidate = Path(path_arg)
            except (TypeError, ValueError):
                candidate = None
            if candidate == target:
                raise PermissionError("fixture file permission denied")
            return original_open(path_arg, flags, *args, **kwargs)

        monkeypatch.setattr(receipt.os, "open", guarded_open)
    row = receipt._module("astrid_runtime_client", modules=receipt._HOST_MODULES)
    assert row["status"] == "unavailable"
    assert row["sha256"] == "unavailable"
    assert row["spec_name"] == "astrid_runtime_client"
    assert row["import_mode"] == "already_loaded"
    assert receipt._snapshot("host_launch", modules=receipt._HOST_MODULES)["modules"][-1] == row


_ORIGINAL_MODULE_NAMES = [
    "__main__", "astrid.core.execution.generic_host",
    "astrid.core.execution.generic_host_worker", "astrid.core.execution._child_bridge",
    "astrid.sdk._child_bridge", "astrid.packs.vibecomfy.actions.validate.run",
    "astrid.core.execution.orchestrator.runner",
]


def test_child_snapshot_keeps_original_schema_and_module_names() -> None:
    assert list(receipt._MODULES) == _ORIGINAL_MODULE_NAMES
    for phase in ("worker_entry", "action_entry"):
        observed = receipt._snapshot(phase)
        assert set(observed) == {"phase", "pid", "process_birth_id", "observed_at_utc", "modules"}
        assert observed["phase"] == phase
        assert [row["module_name"] for row in observed["modules"]] == _ORIGINAL_MODULE_NAMES
        assert all(set(row) == {
            "module_name", "status", "actual_file", "resolved_path", "sha256",
            "spec_name", "import_mode",
        } for row in observed["modules"])


def test_child_packet_rejects_runtime_client_spec_and_row() -> None:
    observed = receipt._snapshot("action_entry")
    packet = receipt._encode(observed)
    pid, birth = observed["pid"], observed["process_birth_id"]
    assert receipt._validate(packet, pid, birth)["phase"] == "action_entry"
    forged_spec = json.loads(packet)
    forged_spec["modules"][0]["spec_name"] = "astrid_runtime_client"
    with pytest.raises(ValueError):
        receipt._validate(receipt._encode(forged_spec), pid, birth)
    forged_row = json.loads(packet)
    forged_row["modules"].append({
        "module_name": "astrid_runtime_client", "status": "not_loaded",
        "actual_file": "unavailable", "resolved_path": "unavailable",
        "sha256": "unavailable", "spec_name": "astrid_runtime_client", "import_mode": "not_loaded",
    })
    with pytest.raises(ValueError):
        receipt._validate(receipt._encode(forged_row), pid, birth)


def test_child_packet_over_24kib_is_invalid(tmp_path: Path) -> None:
    assert receipt._MAX_PACKET == 24 * 1024
    observed = receipt._snapshot("worker_entry")
    packet = receipt._encode(observed)
    padded = packet + b" " * ((receipt._MAX_PACKET + 1) - len(packet))
    assert len(padded) == receipt._MAX_PACKET + 1 == 24577
    assert receipt._validate(padded, observed["pid"], observed["process_birth_id"])["phase"] == "worker_entry"
    host = _host(tmp_path)
    writer = receipt.ChildImportReceipt(host, capability_id="vibecomfy.validate")
    try:
        env: dict[str, str] = {}
        (fd,) = writer.prepare(env)
        child_socket = socket.socket(fileno=os.dup(fd))
        _send(child_socket, padded)
        child_socket.close()
        writer.launched(SimpleNamespace(pid=observed["pid"]))
        ref = _reference(writer.finish())
    finally:
        writer.close()
    assert ref["observation"] == "invalid"
    assert ref["persistence"] == "recorded"
    path = host.evidence_status_path.parent / "child-import-receipts" / f"{ref['launch_id']}.json"
    assert json.loads(path.read_bytes())["observations"] == []


def test_receipt_over_64kib_is_not_persisted(tmp_path: Path, monkeypatch) -> None:
    host = _host(tmp_path)
    writer = receipt.ChildImportReceipt(host, capability_id="vibecomfy.validate")
    try:
        env: dict[str, str] = {}
        writer.prepare(env)
        writer.launched(SimpleNamespace(pid=os.getpid()))
        monkeypatch.setattr(receipt, "_encode", lambda value: b"x" * (64 * 1024 + 1))
        ref = _reference(writer.finish())
    finally:
        writer.close()
    assert ref["persistence"] == "failed"
    assert ref["sha256"] == "unavailable"
    path = host.evidence_status_path.parent / "child-import-receipts" / f"{ref['launch_id']}.json"
    assert not path.exists()


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux SCM_CREDENTIALS sender check")
def test_receipt_rejects_mismatched_linux_sender(tmp_path: Path) -> None:
    host = _host(tmp_path)
    writer = receipt.ChildImportReceipt(host, capability_id="vibecomfy.validate")
    try:
        env: dict[str, str] = {}
        (fd,) = writer.prepare(env)
        child_socket = socket.socket(fileno=os.dup(fd))
        writer.launched(SimpleNamespace(pid=os.getpid()))
        observed_birth = writer.birth
        fake_pid = os.getpid() + 1000000
        writer.pid = fake_pid
        writer.birth = observed_birth
        observed = receipt._snapshot("worker_entry")
        observed["pid"] = fake_pid
        observed["process_birth_id"] = observed_birth
        packet = receipt._encode(observed)
        # Only the SCM_CREDENTIALS sender pid mismatches; the packet validates.
        assert receipt._validate(packet, fake_pid, observed_birth)["phase"] == "worker_entry"
        _send(child_socket, packet)
        child_socket.close()
        ref = _reference(writer.finish())
    finally:
        writer.close()
    assert ref["observation"] == "invalid"
    assert ref["persistence"] == "recorded"
    path = host.evidence_status_path.parent / "child-import-receipts" / f"{ref['launch_id']}.json"
    assert json.loads(path.read_bytes())["observations"] == []

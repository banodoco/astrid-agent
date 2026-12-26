"""Installed folder commands use the pack selected by Runtime, not the executor folder."""

import json
import sys
import tempfile
import os
import shutil
from types import SimpleNamespace

import pytest

from astrid.core.execution import generic_host as host_module
from astrid.core.execution import generic_host_worker as worker
from astrid.core.pack import imports


def test_installed_folder_command_matches_runtime_selection(tmp_path, monkeypatch):
    root = tmp_path / "packs" / "granted"
    executor = root / "executors" / "echo"
    executor.mkdir(parents=True)
    (root / "pack.yaml").write_text(
        'schema_version: 3\nid: granted\nname: Granted\nversion: 1.0.0\npack_api: "2.3"\n'
        'documentation: {kind: none, reason: Custody fixture.}\n'
    )
    (executor / "executor.yaml").write_text(json.dumps({
        "schema_version": 1, "id": "granted.echo", "name": "Echo", "kind": "external", "version": "1.0",
        "command": {"argv": ["{python_exec}", "-c", "pass"]},
        "metadata": {"resource_keys": ["cpu"], "estimated_scratch_bytes": 1},
    }))
    host = host_module.GenericPackHost(pack_roots=[root])
    record = next(item for item in host.discover() if item.id == "granted.echo")
    assert record.source_root == executor and record.captured_from is None
    selected = {"source": {"root": str(root)}, "definition": {"capability_id": record.id}}
    custody = SimpleNamespace(descriptor=lambda record: tempfile.TemporaryFile())
    monkeypatch.setattr(host_module, "_runtime_external_sources", custody)
    monkeypatch.setattr(host, "_child_environment", lambda *args, **kwargs: ({}, {}))

    class LaunchCaptured(Exception):
        pass

    def capture(argv, **kwargs):
        raise LaunchCaptured(argv[argv.index("--pack-command") + 1])

    monkeypatch.setattr(host_module, "spawn_task_scope", capture)
    attempt = tmp_path / "attempt"
    (attempt / "outputs").mkdir(parents=True)
    with pytest.raises(LaunchCaptured) as launch:
        host._run_command_definition(record, {}, attempt / "outputs", attempt)
    encoded = launch.value.args[0]
    control = json.loads(encoded)
    assert control["root"] == selected["source"]["root"]
    assert control["pack_id"] == "granted"

    # Exercise canonical path comparison without installing process-wide pack imports.
    selected["source"]["root"] = str(root / "executors" / "..")
    assert json.loads(worker.captured_pack_command(selected, control["argv"])) == control
    monkeypatch.setattr(imports, "install_pack_imports", lambda *args, **kwargs: None)
    monkeypatch.setattr(sys, "argv", [])
    assert worker._run_pack_command(encoded, selected=selected) == 0

    snapshot = tmp_path / "host-copy"
    root.rename(snapshot)
    selected["snapshot_root"] = str(snapshot)
    captured = worker.captured_pack_command(selected, control["argv"])
    assert json.loads(captured)["pack_id"] == "granted"
    assert worker._run_pack_command(captured, selected=selected) == 0


def test_runtime_snapshot_command_carries_its_verified_relocation(tmp_path, monkeypatch):
    """A Runtime-custodied snapshot must reach the pack namespace as a relocation.

    On hosts whose capture copies bytes (macOS) the snapshot is a second
    collection, so the child sees the snapshot and the installed collection both
    owning the pack id.  Without the relocation the namespace refuses a genuine
    relocation as an id collision.
    """
    import astrid.packs as packs_namespace
    from runtime_protocol import platform as runtime_platform

    home = tmp_path / "home"
    installed = home / "Astrid" / "packs" / "granted"
    installed.mkdir(parents=True)
    (installed / "pack.yaml").write_text(
        'schema_version: 3\nid: granted\nname: Granted\nversion: 1.0.0\npack_api: "2.3"\n'
        'documentation: {kind: none, reason: Custody fixture.}\n'
    )
    data_root = tmp_path / "runtime-data"
    area = data_root / "runtime" / "pack-captures"
    capture = area / "b4c9f0d1e2a35476b8c7d6e5f4031221"
    snapshot = capture / "granted"
    snapshot.mkdir(parents=True)
    shutil.copytree(installed, snapshot, dirs_exist_ok=True)
    for directory in (data_root, data_root / "runtime", area, capture, snapshot):
        os.chmod(directory, 0o700)
        assert runtime_platform.is_owner_only(directory, directory=True), directory

    # `install_pack_imports` writes the selected-pack environment straight into
    # os.environ and inserts a source finder into sys.meta_path; every later test
    # in this process would inherit them, and any child that imports astrid.packs
    # then fails on these fixture paths. Restore both when this test ends.
    environ = os.environ.copy()
    meta_path = list(sys.meta_path)
    try:
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setenv("ASTRID_RUNTIME_DATA_ROOT", str(data_root))
        monkeypatch.setattr(packs_namespace, "_PERSONAL_ROOT", home / "Astrid" / "packs")
        monkeypatch.setattr(sys, "argv", [])
        selected = {"source": {"root": str(installed)}, "snapshot_root": str(snapshot),
                    "definition": {"capability_id": "granted.echo"}}
        control = json.loads(worker.captured_pack_command(selected, ["-c", "pass"]))
        assert control["root"] == str(snapshot)
        assert "map" not in control
        assert worker._run_pack_command(json.dumps(control), selected=selected) == 0
        # The snapshot is a relocation of the installed pack, never a second collection:
        # without the relocation this names the capture directory instead, so discovery
        # sees the installed collection and the capture collection both owning the id.
        assert os.environ["ASTRID_PACKS_PATH"] == str(installed.parent)
        assert json.loads(os.environ["ASTRID_VERIFIED_PACK_RELOCATIONS"]) == {
            "granted": {"original_root": str(installed), "root": str(snapshot),
                        "source_digest": control["source_digest"]}}
    finally:
        sys.meta_path[:] = meta_path
        os.environ.clear()
        os.environ.update(environ)

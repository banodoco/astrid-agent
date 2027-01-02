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

    def descriptor(record):
        # The folder command is encoded from the Runtime selection the worker inherits.
        channel = tempfile.TemporaryFile()
        channel.write(json.dumps(selected).encode())
        channel.seek(0)
        return channel

    custody = SimpleNamespace(descriptor=descriptor)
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
        # The control itself carries the relocation: a --pack-command child may not be
        # given the inherited descriptor that would otherwise prove it.
        entry = {"root": str(snapshot), "source_digest": control["source_digest"]}
        assert control["map"] == {"granted": entry}
        assert control["verified_relocations"] == {"granted": {"original_root": str(installed), **entry}}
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


ACTION_MANIFEST = (
    'schema_version: 3\nid: granted\nname: Granted\nversion: 1.0.0\npack_api: "2.3"\n'
    'documentation: {kind: none, reason: Custody fixture.}\n'
    "actions:\n  echo:\n    name: Echo\n    version: '1.0'\n    description: Echo.\n"
    "    inputs: []\n    outputs: []\n"
    "    invocation:\n      kind: command\n      command:\n        argv: ['{python_exec}', '-c', 'pass']\n"
)


class LaunchCaptured(Exception):
    """Raised by the captured launcher instead of spawning the worker."""


def _byte_copy_layout(tmp_path):
    """Install ``granted`` and copy it into the capture area, as macOS captures do.

    Returns ``(installed, collection, snapshot)`` with every capture directory
    owner-only, which is the custody ``validate_selected_pack_map`` re-checks.
    """
    from runtime_protocol import platform as runtime_platform

    collection = tmp_path / "home" / "Astrid" / "packs"
    installed = collection / "granted"
    installed.mkdir(parents=True)
    (installed / "pack.yaml").write_text(ACTION_MANIFEST)
    data_root = tmp_path / "runtime-data"
    area = data_root / "runtime" / "pack-captures"
    capture = area / "b4c9f0d1e2a35476b8c7d6e5f4031221"
    snapshot = capture / "granted"
    snapshot.mkdir(parents=True)
    shutil.copytree(installed, snapshot, dirs_exist_ok=True)
    for directory in (data_root, data_root / "runtime", area, capture, snapshot):
        os.chmod(directory, 0o700)
        assert runtime_platform.is_owner_only(directory, directory=True), directory
    return installed, collection, snapshot


def test_pack_command_without_a_descriptor_still_names_its_captured_relocation(tmp_path, monkeypatch):
    """A byte-copy capture relocates the installed pack on every ``--pack-command`` route.

    The host captured these bytes itself, so the control it hands the worker must
    name the snapshot as a relocation of the installed pack even though no
    ``--external-source-fd`` was inherited.  Without it the child namespace names
    the capture directory as the pack's collection, so the installed collection
    and the capture collection both own the pack id and the spawn is refused.
    """
    import astrid.packs as packs_namespace

    installed, collection, snapshot = _byte_copy_layout(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("ASTRID_RUNTIME_DATA_ROOT", str(tmp_path / "runtime-data"))
    monkeypatch.setattr(packs_namespace, "_PERSONAL_ROOT", collection)
    monkeypatch.setattr(host_module, "_runtime_external_sources", None)
    host = host_module.GenericPackHost(pack_roots=[collection])
    record = next(item for item in host.discover() if item.id == "granted.echo")
    assert host_module._is_selected_command(record)
    # The host's own capture, exactly as `_capture_render_packs` binds it: the
    # snapshot becomes the record's source and the installed root is retained.
    relocated = host_module._relocate_pack_record(record, record.source_root, snapshot)
    assert relocated.captured_from is not None

    launched = {}

    def capture_argv(argv, **kwargs):
        launched["argv"] = argv
        raise LaunchCaptured(argv)

    monkeypatch.setattr(host_module, "spawn_task_scope", capture_argv)
    monkeypatch.setattr(host, "_child_environment", lambda *args, **kwargs: ({}, {}))
    attempt = tmp_path / "attempt"
    (attempt / "outputs").mkdir(parents=True)
    with pytest.raises(LaunchCaptured):
        host._run_command_definition(relocated, {}, attempt / "outputs", attempt)
    argv = launched["argv"]
    assert "--external-source-fd" not in argv
    control = json.loads(argv[argv.index("--pack-command") + 1])
    assert control["root"] == str(snapshot)
    assert control["verified_relocations"] == {
        "granted": {"original_root": str(installed), "root": str(snapshot),
                    "source_digest": control["source_digest"]}}

    environ, meta_path = os.environ.copy(), list(sys.meta_path)
    try:
        monkeypatch.setattr(sys, "argv", [])
        # Without the relocation the namespace refuses the capture directory as a
        # second collection owning 'granted'.
        assert worker._run_pack_command(json.dumps(control)) == 0
        assert os.environ["ASTRID_PACKS_PATH"] == str(collection)
        assert json.loads(os.environ["ASTRID_VERIFIED_PACK_RELOCATIONS"]) == control["verified_relocations"]
    finally:
        sys.meta_path[:] = meta_path
        os.environ.clear()
        os.environ.update(environ)


def test_pack_command_child_names_the_capture_area_in_its_launch_environment(tmp_path, monkeypatch):
    """The host names its support root in a relocated worker's environment.

    The worker re-checks a verified relocation's custody from its own
    ``resolve_runtime_data_root()``, but it is launched with the host's
    narrowed environment, which carries no support root. Without the host
    naming the same root it captured the snapshot under, the child resolves
    another one and refuses a genuine relocation.
    """
    import astrid.packs as packs_namespace

    installed, collection, snapshot = _byte_copy_layout(tmp_path)
    data_root = tmp_path / "runtime-data"
    capture_area = data_root / "runtime" / "pack-captures"
    assert snapshot.parent.parent == capture_area
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("ASTRID_RUNTIME_DATA_ROOT", str(data_root))
    monkeypatch.setattr(packs_namespace, "_PERSONAL_ROOT", collection)
    monkeypatch.setattr(host_module, "_runtime_external_sources", None)
    host = host_module.GenericPackHost(pack_roots=[collection])
    record = next(item for item in host.discover() if item.id == "granted.echo")
    relocated = host_module._relocate_pack_record(record, record.source_root, snapshot)
    assert relocated.captured_from is not None

    launched = {}

    def capture_launch(argv, **kwargs):
        launched["argv"] = argv
        launched.update(kwargs)
        raise LaunchCaptured(argv)

    monkeypatch.setattr(host_module, "spawn_task_scope", capture_launch)
    monkeypatch.setattr(host, "_child_environment", lambda *args, **kwargs: ({}, {}))
    attempt = tmp_path / "attempt"
    (attempt / "outputs").mkdir(parents=True)
    with pytest.raises(LaunchCaptured):
        host._run_command_definition(relocated, {}, attempt / "outputs", attempt)

    control = json.loads(launched["argv"][launched["argv"].index("--pack-command") + 1])
    assert control["verified_relocations"]
    # The child resolves the capture area from this environment; the host must
    # name the same support root it captured the snapshot under.
    assert launched["env"]["ASTRID_RUNTIME_DATA_ROOT"] == str(data_root)

    environ, meta_path = os.environ.copy(), list(sys.meta_path)
    try:
        monkeypatch.setattr(sys, "argv", [])
        # The worker refuses the relocation when it resolves any other root...
        monkeypatch.setenv("ASTRID_RUNTIME_DATA_ROOT", str(tmp_path / "other-data"))
        with pytest.raises(ValueError, match="private host custody"):
            worker._run_pack_command(json.dumps(control))
        # ...and accepts it when launched with the root the host named.
        os.environ["ASTRID_RUNTIME_DATA_ROOT"] = launched["env"]["ASTRID_RUNTIME_DATA_ROOT"]
        assert worker._run_pack_command(json.dumps(control)) == 0
        assert os.environ["ASTRID_PACKS_PATH"] == str(collection)
    finally:
        sys.meta_path[:] = meta_path
        os.environ.clear()
        os.environ.update(environ)


def test_selected_command_control_without_relocations_is_repaired_from_the_descriptor(tmp_path, monkeypatch):
    """A control map that names the snapshot is still relocated, not trusted.

    The selected-command branch sends the ``map`` its admission carries; when that
    admission holds no host capture output the inherited Runtime descriptor is the
    remaining custody proof, so the worker must derive the relocation from it
    rather than accept the snapshot as a second collection.
    """
    import astrid.packs as packs_namespace
    from astrid.core.pack.identity import pack_digest

    installed, collection, snapshot = _byte_copy_layout(tmp_path)
    digest = pack_digest(snapshot)
    control = {"pack_id": "granted", "root": str(snapshot), "source_digest": digest,
               "argv": ["-c", "pass"],
               "map": {"granted": {"root": str(snapshot), "source_digest": digest}},
               "verified_relocations": {}}
    selected = {"source": {"root": str(installed)}, "snapshot_root": str(snapshot),
                "definition": {"capability_id": "granted.echo"}}
    environ, meta_path = os.environ.copy(), list(sys.meta_path)
    try:
        monkeypatch.setenv("HOME", str(tmp_path / "home"))
        monkeypatch.setenv("ASTRID_RUNTIME_DATA_ROOT", str(tmp_path / "runtime-data"))
        monkeypatch.setattr(packs_namespace, "_PERSONAL_ROOT", collection)
        monkeypatch.setattr(sys, "argv", [])
        assert worker._run_pack_command(json.dumps(control), selected=selected) == 0
        assert os.environ["ASTRID_PACKS_PATH"] == str(collection)
        assert json.loads(os.environ["ASTRID_VERIFIED_PACK_RELOCATIONS"]) == {
            "granted": {"original_root": str(installed), "root": str(snapshot), "source_digest": digest}}
    finally:
        sys.meta_path[:] = meta_path
        os.environ.clear()
        os.environ.update(environ)

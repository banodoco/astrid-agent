from __future__ import annotations

import base64
import hashlib
import json
import os
import subprocess
import sys

import pytest


def test_importing_worker_does_not_import_generic_host():
    env = os.environ.copy()
    repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "..", ".."))
    env["PYTHONPATH"] = os.pathsep.join(
        path for path in (repo_root, env.get("PYTHONPATH", "")) if path
    )
    result = subprocess.run(
        [sys.executable, "-c", (
            "import sys; import astrid.core.execution.generic_host_worker; "
            "assert 'astrid.core.execution.generic_host' not in sys.modules"
        )],
        cwd=repo_root,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("case, refusal", [
    ("captured", None),
    ("unverified", "external command differs from Runtime selection"),
    ("changed", "admitted capability source digest changed"),
    ("duplicate", "pack id 'rendering'"),
    ("wrong_area", "private host custody in the capture area"),
], ids=["captured", "unverified", "changed", "duplicate", "wrong_area"])
def test_captured_command_keeps_installed_pack_identity(tmp_path, case, refusal):
    from runtime_protocol import platform
    from runtime_protocol.verified_host_launch import canonical

    from astrid.core.execution.generic_host_worker import captured_pack_command

    home = (tmp_path / "command-home").resolve()
    original = home / "Astrid" / "packs" / "granted"
    original.mkdir(parents=True)
    runtime_root = (tmp_path / "realm").resolve()
    area = runtime_root / "runtime" / "pack-captures"
    private = area / "capture"
    platform.private_directory(area)
    platform.private_directory(private)
    snapshot = private / "granted"
    snapshot.mkdir()
    contents = {
        "__init__.py": b"",
        "helper.py": b"ANSWER = 'captured'\n",
        "emit.py": (b"import json\nfrom .helper import ANSWER\n"
                    b"print(json.dumps({'value': ANSWER, 'path': __file__}))\n"),
    }
    for name, data in contents.items():
        (original / name).write_bytes(data)
        (snapshot / name).write_bytes(data)
    definition = {"capability_id": "granted.echo"}
    selected = {
        "scope": {}, "selected_profile_digest": "0" * 64,
        "definition": definition, "snapshot_root": str(snapshot),
        "source": {
            "root": str(original), "definitions": [definition],
            "files": {name: hashlib.sha256(data).hexdigest() for name, data in contents.items()},
            "contents": {name: base64.b64encode(data).decode() for name, data in contents.items()},
        },
    }
    control = captured_pack_command(selected, ["-m", "astrid.packs.granted.emit"])
    # Discovery retains the installed owner, but executable imports must use
    # the captured bytes even if the original changes after the handoff.
    (original / "helper.py").write_text("ANSWER = 'changed installed source'\n")
    descriptor = selected
    if case == "unverified":
        stripped = json.loads(control)
        stripped.pop("map", None)
        stripped.pop("verified_relocations", None)
        control = json.dumps(stripped)
        # Neither the control nor the inherited descriptor names the snapshot as a
        # relocation of the installed pack, so it is a second collection owning the id.
        descriptor = {key: value for key, value in selected.items() if key != "snapshot_root"}
    if case == "duplicate":
        (original.parent / "rendering").mkdir()
    env = dict(os.environ, HOME=str(home), USERPROFILE=str(home),
               ASTRID_RUNTIME_DATA_ROOT=str(runtime_root if case != "wrong_area" else runtime_root / "other"),
               ASTRID_INTERNAL_INVOCATION="1")
    for name in ("ASTRID_PACKS_PATH", "ASTRID_SELECTED_PACK_MAP", "ASTRID_VERIFIED_PACK_RELOCATIONS"):
        env.pop(name, None)
    script = """
import os, sys, tempfile
from pathlib import Path
from astrid.core.execution import generic_host_worker as worker
with tempfile.TemporaryFile() as channel:
    channel.write(sys.argv[1].encode())
    channel.seek(0)
    selected, _contents = worker._read_captured_source(os.dup(channel.fileno()))
if sys.argv[3] == 'changed':
    (Path(selected['snapshot_root']) / 'helper.py').write_text("ANSWER = 'changed snapshot'\\n")
raise SystemExit(worker._run_pack_command(sys.argv[2], selected=selected))
"""
    result = subprocess.run(
        [sys.executable, "-c", script, canonical(descriptor).decode(), control, case],
        env=env, capture_output=True, text=True, timeout=30, check=False,
    )
    if refusal is not None:
        assert result.returncode != 0, result.stdout
        assert refusal in result.stderr, result.stderr
        assert result.stdout == ""
    else:
        assert result.returncode == 0, result.stderr
        assert json.loads(result.stdout) == {"value": "captured", "path": str(snapshot / "emit.py")}

"""The local App's launcher asks where Astrid lives: ``astrid.installer.installation --json``.

Every test runs under the suite's sandboxed home (conftest ``_sandboxed_home_and_projects``),
so the resolver reads this test's selection, never the developer's own installation.
"""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from astrid.installer import installation
from astrid.installer.core import Version, write_json
from astrid.installer.service import LABEL


def _installed(tmp_path, *, managed_by=None, release=19):
    """A direct install whose selected version keeps its interpreter at ``versions/<id>/py``."""
    root = tmp_path / "program"
    folder = root / "versions" / "old"
    python, profile = folder / "py" / "bin" / "python", folder / "profile.json"
    write_json(root / "install.json", {"owner": LABEL, "data_root": str(tmp_path / "workspace"),
                                       "managed_by": managed_by})
    write_json(folder / "version.json", Version(folder, python, profile, {}, release, managed_by).document())
    (root / "current").write_text("old\n", encoding="utf-8")
    return root, python


def _tree(root):
    return {str(path.relative_to(root)): path.read_bytes() for path in sorted(root.rglob("*")) if path.is_file()}


def _reply(capsys):
    return json.loads(capsys.readouterr().out)


@pytest.mark.parametrize("managed_by", [None, "pinokio"])
def test_json_entry_answers_the_selected_backend_of_the_interpreter_it_runs_under(
        tmp_path, monkeypatch, capsys, managed_by):
    root, python = _installed(tmp_path, managed_by=managed_by)
    before = _tree(tmp_path)
    monkeypatch.setattr(sys, "executable", str(python))
    assert installation.main(["--json"]) == 0
    assert _reply(capsys) == {
        "program_root": str(root), "version_root": str(root / "versions" / "old"), "python": str(python),
        "profile": str(root / "versions" / "old" / "profile.json"), "release": 19,
        "owner": LABEL, "managed_by": managed_by}
    assert _tree(tmp_path) == before  # Read, never write.


def test_json_entry_reads_an_older_records_release_from_its_immutable_manifest(tmp_path, monkeypatch, capsys):
    """Before identities were stamped, a version's release lived in its manifest: the Agent's own reading."""
    root, python = _installed(tmp_path)
    record_path = root / "versions" / "old" / "version.json"
    record = json.loads(record_path.read_text(encoding="utf-8"))
    del record["identity"]
    write_json(record_path, record)
    write_json(root / "versions" / "old" / "manifest.json", {"release": 19})
    monkeypatch.setattr(sys, "executable", str(python))
    assert installation.main(["--json"]) == 0
    assert _reply(capsys)["release"] == 19


@pytest.mark.parametrize("case", ["no installation", "another installer's directory", "nothing selected"])
def test_json_entry_refuses_an_interpreter_without_an_installed_backend(tmp_path, monkeypatch, capsys, case):
    python = tmp_path / "checkout" / ".venv" / "bin" / "python"
    if case == "another installer's directory":
        root = tmp_path / "program"
        write_json(root / "install.json", {"owner": "another.installer"})
        (root / "current").write_text("old\n", encoding="utf-8")
        python = root / "versions" / "old" / "py" / "bin" / "python"
    elif case == "nothing selected":
        # Removal can delete version metadata before the locked pointer is released.
        root, python = _installed(tmp_path)
        (root / "versions" / "old" / "version.json").unlink()
    monkeypatch.setattr(sys, "executable", str(python))
    assert installation.main(["--json"]) == 3
    reply = _reply(capsys)
    assert (reply["step"], reply["code"]) == ("select-backend", "source-checkout")
    # The ordinary refusal names the interpreter; an emptied program root says nothing is selected.
    assert (str(root) in reply["error"]) if case == "nothing selected" else (str(python) in reply["error"])


@pytest.mark.parametrize("case, reason", [
    ("invalid identity", "Invalid installation identity in version record"),
    ("legacy record with a malformed manifest", "install manifest release must be a nonnegative integer"),
    ("invalid pointer", "Invalid installation version identifier"),
    ("version outside the managed directory", "points outside the managed directory"),
    ("Python outside its version", "The selected installed Python is invalid"),
])
def test_json_entry_refuses_a_malformed_install_as_invalid_never_as_a_source_checkout(
        tmp_path, monkeypatch, capsys, case, reason):
    root, python = _installed(tmp_path)
    record_path = root / "versions" / "old" / "version.json"
    record = json.loads(record_path.read_text(encoding="utf-8"))
    if case == "invalid identity":
        record["identity"]["release"] = "19"
        write_json(record_path, record)
    elif case == "legacy record with a malformed manifest":
        del record["identity"]  # an older record: the release comes from the immutable manifest
        write_json(record_path, record)
        write_json(root / "versions" / "old" / "manifest.json", {"release": "nineteen"})
    elif case == "invalid pointer":
        (root / "current").write_text("old version!\n", encoding="utf-8")
    elif case == "version outside the managed directory":
        record["root"] = str(tmp_path / "elsewhere")
        write_json(record_path, record)
    else:
        record["python"] = str(tmp_path / "elsewhere" / "bin" / "python")
        write_json(record_path, record)
    monkeypatch.setattr(sys, "executable", str(python))
    assert installation.main(["--json"]) == 1
    reply = _reply(capsys)
    assert (reply["step"], reply["code"]) == ("select-backend", "invalid-backend")
    assert reason in reply["error"]


def _real_entry(python, home):
    """The launcher's own invocation, with this test's sandboxed home."""
    return subprocess.run([python, "-I", "-m", "astrid.installer.installation", "--json"], cwd=home,
                          env=dict(os.environ), capture_output=True, text=True, timeout=120)


def test_the_real_command_line_refuses_this_test_interpreter_as_a_source_checkout(tmp_path):
    home = tmp_path / "home"
    result = _real_entry(sys.executable, home)
    assert (result.returncode, result.stderr) == (3, "")
    reply = json.loads(result.stdout)
    assert (reply["step"], reply["code"]) == ("select-backend", "source-checkout")
    assert sys.executable in reply["error"]


@pytest.mark.skipif(sys.platform == "win32", reason="a POSIX venv interpreter is a link")
def test_the_real_command_line_follows_the_interpreter_path_not_its_link_target(tmp_path):
    """A venv interpreter links to the system Python; its own path under the program root names the install."""
    root = tmp_path / "program"
    environment = root / "versions" / "old" / "py"
    venv = Path(sys.prefix)
    (environment / "bin").mkdir(parents=True)
    if (venv / "pyvenv.cfg").is_file():  # a venv interpreter: the copy gets the same venv shape
        (environment / "pyvenv.cfg").write_bytes((venv / "pyvenv.cfg").read_bytes())
        (environment / "lib").symlink_to(venv / "lib", target_is_directory=True)
    python = environment / "bin" / "python"
    python.symlink_to(sys.executable)
    folder = environment.parent
    write_json(root / "install.json", {"owner": LABEL, "data_root": str(tmp_path / "workspace")})
    write_json(folder / "version.json", Version(folder, python, folder / "profile.json", {}, 19).document())
    (root / "current").write_text("old\n", encoding="utf-8")
    result = _real_entry(python, tmp_path / "home")
    assert (result.returncode, result.stderr) == (0, "")
    answer = json.loads(result.stdout)
    assert (answer["program_root"], answer["python"], answer["release"]) == (str(root), str(python), 19)

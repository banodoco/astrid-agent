"""Selected defaults through a real noneditable installed-manifest entry path.

Build the current Agent wheel, install it in genuine version-owned interpreters,
and acquire canonical v3 packs from a local Git repository. Only third-party
dependency acquisition is reused from the test environment. Manifest selection,
admission, publication, strict PIN checks and receipt recovery are production
code; no version, module, prefix, loader or transaction function is substituted.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import venv
import zipfile
from pathlib import Path

import pytest

from astrid.installer.core import Version, current, switch, write_json
from tests.core.pack.test_defaults import Repository
from tests.test_installer_sources import manifest as install_manifest

ROOT = Path(__file__).resolve().parents[1]
PRODUCT_FILES = (
    "astrid/installer/tools.py",
    "astrid/installer/default_packs.py",
    "astrid/core/pack/release_manifest.py",
    "astrid/core/pack/transaction.py",
)

# Observe calls without replacing any function, return value or admission check.
# run_module invokes the same public parser/main as python -m default_packs.
CLI = r"""
import hashlib, json, runpy, sys
from pathlib import Path
trace_path = Path(sys.argv[1])
sys.argv = ['astrid.installer.default_packs', *sys.argv[2:]]
calls = {}
def observe(frame, event, _arg):
    name = frame.f_code.co_name
    if event == 'call' and name in {'installed_release_manifest', '_matches_locked', '_validate_receipt'}:
        path = Path(frame.f_code.co_filename)
        assert path.is_relative_to(Path(sys.prefix)), path
        row = calls.setdefault(name, {'calls': 0, 'file': str(path),
                                     'sha256': hashlib.sha256(path.read_bytes()).hexdigest()})
        row['calls'] += 1
sys.setprofile(observe)
try:
    runpy.run_module('astrid.installer.default_packs', run_name='__main__')
finally:
    sys.setprofile(None)
    trace_path.write_text(json.dumps(calls, sort_keys=True))
"""

SNAPSHOT = r"""
import hashlib, json, sys
from pathlib import Path
from astrid.core.pack import loader
from astrid.core.pack.release_manifest import installed_release_manifest, verify_release_default
from astrid.core.pack.transaction import read_group
from astrid.installer.core import current
folder, manifest = installed_release_manifest()
assert folder / 'py' == Path(sys.prefix)
assert current(folder.parent.parent).root == folder
root = Path.home() / 'Astrid/packs'
group = read_group(root)
scan = loader.scan_configured_packs()
pins = {name: verify_release_default(path, manifest['packs'][name])
        for name, path in group.paths.items()}
for name, path in group.paths.items():
    assert hashlib.sha256((path / '.build/definitions.json').read_bytes()).hexdigest() == group.admissions[name]['definitionsDigest']
print(json.dumps({'folder': str(folder), 'paths': sorted(group.paths), 'pins': pins,
                  'transaction_id': group.transaction_id, 'revision': group.revision,
                  'removals': group.removals, 'requested': manifest['requested_packs'],
                  'loaded': sorted(p.id for p in scan.packs),
                  'quarantined': sorted(p.pack_id for p in scan.quarantined),
                  'payloads': {name: (path / 'payload.txt').read_text() for name, path in group.paths.items()}}))
"""


def _run(arguments, *, cwd, env=None):
    return subprocess.run(list(map(str, arguments)), cwd=cwd, env=env,
                          capture_output=True, text=True, timeout=90)


def _success(result):
    assert result.returncode == 0, result.stdout + result.stderr
    return json.loads(result.stdout)


@pytest.fixture(scope="module")
def subset_wheel(tmp_path_factory):
    folder = tmp_path_factory.mktemp("installed-subset-wheel")
    source = folder / "source"
    source.mkdir()
    for name in ("pyproject.toml", "LICENSE", "NOTICE", "README.md"):
        shutil.copy2(ROOT / name, source / name)
    for name in ("astrid", "astrid_runtime_client"):
        shutil.copytree(ROOT / name, source / name,
                        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    built = _run([sys.executable, "-m", "build", "--wheel", "--no-isolation",
                  "--outdir", folder / "dist"], cwd=source)
    (folder / "build.log").write_text(built.stdout + built.stderr)
    assert built.returncode == 0, built.stdout[-2000:] + built.stderr[-2000:]
    wheels = list((folder / "dist").glob("*.whl"))
    assert len(wheels) == 1
    with zipfile.ZipFile(wheels[0]) as archive:
        for name in PRODUCT_FILES:
            assert archive.read(name) == (ROOT / name).read_bytes()
    shutil.rmtree(source)
    return wheels[0]


class InstalledSubset:
    def __init__(self, folder, wheel):
        self.folder, self.wheel = folder, wheel
        self.program = folder / "program"
        self.home = folder / "installed-home"
        self.home.mkdir()
        self.root = self.home / "Astrid/packs"
        self.repo = Repository(folder / "repository")
        self.repo.write_pack("companion", "required default companion\n")
        host = self.repo.work / "default_one/pack.yaml"
        host.write_text(host.read_text() + "default_addons: [companion]\n")
        self.repo.publish()
        self.env = {name: os.environ[name] for name in ("PATH", "TMPDIR", "LANG", "SYSTEMROOT")
                    if name in os.environ}
        self.env.update(HOME=str(self.home), USERPROFILE=str(self.home),
                        PYTHONDONTWRITEBYTECODE="1", ASTRID_NO_BROWSER="1")
        self.traces = []

    def run(self, version, *arguments):
        return _run([version.python, "-I", *arguments], cwd=self.folder,
                    env={**self.env, **version.env})

    def candidate(self, name, roots):
        folder = self.program / "versions" / name
        folder.mkdir(parents=True, mode=0o700)
        environment = folder / "py"
        venv.EnvBuilder(with_pip=False).create(environment)
        python = environment / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        probe = _run([python, "-I", "-c", "import json,sysconfig; print(json.dumps(sysconfig.get_path('purelib')))"],
                     cwd=self.folder)
        site = Path(_success(probe))
        with zipfile.ZipFile(self.wheel) as archive:
            archive.extractall(site)
        # A plain .pth path does not execute the parent's editable-install hooks.
        dependencies = Path(pytest.__file__).resolve().parent.parent
        (site / "qualified-dependencies.pth").write_text(str(dependencies) + "\n")
        runtime = Path(os.environ["ASTRID_RUNTIME_CHECKOUT"])
        pin = json.loads((ROOT / "runtime.lock.json").read_text())["source_commit"]
        revision = _run(["git", "-C", runtime, "rev-parse", "HEAD"], cwd=self.folder)
        assert revision.returncode == 0 and revision.stdout.strip() == pin
        for package in ("runtime_protocol", "astrid_runtime"):
            shutil.copytree(runtime / package, site / package,
                            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        value = install_manifest()
        value.update(release=16, packs=self.repo.defaults_manifest(
            ("default_one", "default_two", "companion"))["packs"], requested_packs=list(roots))
        agent_revision = _run(["git", "rev-parse", "HEAD"], cwd=ROOT)
        assert agent_revision.returncode == 0
        value["agent"]["sha"] = agent_revision.stdout.strip()
        value["runtime"]["sha"] = pin
        write_json(folder / "manifest.json", value)
        profile = folder / "profile.json"
        write_json(profile, {})
        version = Version(folder, python, profile, {}, release=16)
        write_json(folder / "version.json", version.document())
        # Origin and bytes are checked before the first manifest operation: a
        # guard failure cannot be confused with falling back to the checkout.
        origins = _success(self.run(version, "-c", """
import hashlib, importlib, json, sys
from pathlib import Path
names = ('astrid.installer.tools', 'astrid.installer.default_packs',
         'astrid.core.pack.release_manifest', 'astrid.core.pack.transaction')
files = {name: Path(importlib.import_module(name).__file__) for name in names}
assert all(path.is_relative_to(Path(sys.prefix)) for path in files.values()), files
print(json.dumps({name: hashlib.sha256(path.read_bytes()).hexdigest() for name, path in files.items()}))
"""))
        assert origins == {name.removesuffix(".py").replace("/", "."):
                           hashlib.sha256((ROOT / name).read_bytes()).hexdigest()
                           for name in PRODUCT_FILES}
        return version

    def operation(self, version, name, previous=None, *, succeeds=True):
        trace = self.folder / f"trace-{len(self.traces)}.json"
        arguments = ["-c", CLI, str(trace), name]
        if previous is not None:
            arguments.extend(["--previous", str(previous.root)])
        result = self.run(version, *arguments)
        self.traces.append(json.loads(trace.read_text()))
        if succeeds:
            return _success(result)
        assert result.returncode != 0 and "PackInstallError" in result.stderr, result.stdout + result.stderr
        return result

    def activate(self, version, previous=None):
        self.operation(version, "prepare")
        self.operation(version, "apply", previous)
        assert current(self.program) == previous
        switch(self.program, version)
        return self.snapshot(version)

    def snapshot(self, version):
        value = _success(self.run(version, "-c", SNAPSHOT))
        assert set(value["paths"]) <= set(value["loaded"])
        assert not set(value["paths"]) & set(value["quarantined"])
        return value

    def assert_replay(self, version, previous=None):
        before = self.snapshot(version)
        assert self.operation(version, "needs-repair") == {"needed": False}
        assert self.traces[-1]["_matches_locked"]["calls"] > 0
        assert self.operation(version, "apply", previous)["status"] == "applied"
        trace = self.traces[-1]
        assert trace["_matches_locked"]["calls"] > 0
        assert trace["_validate_receipt"]["calls"] > 0
        assert self.snapshot(version) == before

    def interrupt(self, version, previous, phase):
        result = self.run(version, "-c", """
import os, sys
from pathlib import Path
from astrid.installer import default_packs as delivery
delivery.apply(previous=Path(sys.argv[1]),
               boundary=lambda phase: os._exit(73) if phase == sys.argv[2] else None)
""", str(previous.root), phase)
        assert result.returncode == 73, result.stdout + result.stderr


@pytest.fixture
def installed_subset(tmp_path, subset_wheel, record_property):
    installed = InstalledSubset(tmp_path, subset_wheel)
    record_property("agent_wheel_sha256", hashlib.sha256(subset_wheel.read_bytes()).hexdigest())
    try:
        yield installed
    finally:
        record_property("installed_entry_traces", json.dumps(installed.traces, sort_keys=True))
        # Each test owns these disposable interpreters; keep reports and traces.
        shutil.rmtree(installed.program, ignore_errors=True)


@pytest.mark.parametrize("remaining", [("default_one",), ()], ids=["strict-subset", "empty-selection"])
def test_installed_optional_pack_absent_selected_removed(installed_subset, remaining):
    installed = installed_subset
    absent = installed.candidate("absent", ("default_one",))
    first = installed.activate(absent)
    assert first["paths"] == ["companion", "default_one"]
    assert "default_two" not in first["loaded"]
    assert first["requested"] == ["default_one"]
    installed.assert_replay(absent)

    selected = installed.candidate("selected", ("default_one", "default_two"))
    second = installed.activate(selected, absent)
    assert second["paths"] == ["companion", "default_one", "default_two"]
    assert second["pins"]["default_two"]["commit"] == installed.repo.commit
    assert second["pins"]["default_two"]["digest"] == installed.repo.defaults_manifest()["packs"]["default_two"]["digest"]
    installed.assert_replay(selected, absent)

    removed = installed.candidate("removed", remaining)
    third = installed.activate(removed, selected)
    assert third["paths"] == (["companion", "default_one"] if remaining else [])
    assert "default_two" not in third["loaded"]
    assert third["removals"] == []
    receipt = json.loads((removed.root / "default-packs.json").read_text())
    assert receipt["publication"]["pins"]["default_two"] is None
    if not remaining:
        assert all(pin is None for pin in receipt["publication"]["pins"].values())
    installed.assert_replay(removed, selected)
    assert installed.operation(removed, "rollback", selected)["status"] == "rolled_back"
    switch(installed.program, selected)
    restored = installed.snapshot(selected)
    assert restored["paths"] == second["paths"]
    assert restored["pins"] == second["pins"]
    assert restored["payloads"] == second["payloads"]
    assert installed.operation(removed, "rollback", selected)["status"] == "rolled_back"


@pytest.mark.parametrize("phase", ["before_swap", "swapped"])
def test_installed_subset_recovers_interrupted_removal(installed_subset, phase):
    installed = installed_subset
    old = installed.candidate("selected", ("default_one", "default_two"))
    before = installed.activate(old)
    new = installed.candidate("removed", ("default_one",))
    installed.operation(new, "prepare")
    installed.interrupt(new, old, phase)
    receipt = json.loads((new.root / "default-packs.json").read_text())
    assert receipt["status"] == "prepared"
    assert receipt["publication"]["pins"]["default_two"] is None
    active = json.loads((installed.root / ".group.json").read_text())
    expected = before["transaction_id"] if phase == "before_swap" else receipt["publication"]["transaction_id"]
    assert active["transaction_id"] == expected
    assert current(installed.program) == old
    assert installed.operation(new, "apply", old)["status"] == "applied"
    assert installed.traces[-1]["_validate_receipt"]["calls"] > 0
    assert installed.traces[-1]["_matches_locked"]["calls"] > 0
    switch(installed.program, new)
    after = installed.snapshot(new)
    assert after["paths"] == ["companion", "default_one"]
    assert after["removals"] == []
    if phase == "swapped":
        assert after["transaction_id"] == receipt["publication"]["transaction_id"]
    installed.assert_replay(new, old)


@pytest.mark.parametrize("damage", ["pin", "bytes", "definitions", "admission", "receipt-pin", "receipt-null"])
def test_installed_subset_recovery_refuses_damaged_pin_and_receipt(installed_subset, damage):
    installed = installed_subset
    version = installed.candidate("selected", ("default_one", "default_two"))
    installed.activate(version)
    installed.assert_replay(version)
    pack = installed.root / "default_two"
    if damage == "pin":
        pin = json.loads((pack / "PIN").read_text())
        pin["commit"] = "0" * 40
        (pack / "PIN").write_text(json.dumps(pin) + "\n")
    elif damage == "bytes":
        (pack / "payload.txt").write_text("altered installed optional pack\n")
    elif damage == "definitions":
        (pack / ".build/definitions.json").write_text("{}")
    elif damage == "admission":
        group = json.loads((installed.root / ".group.json").read_text())
        group["admissions"].pop("default_two")
        (installed.root / ".group.json").write_text(json.dumps(group))
    else:
        path = version.root / "default-packs.json"
        receipt = json.loads(path.read_text())
        if damage == "receipt-pin":
            receipt["publication"]["pins"]["default_two"]["digest"] = "0" * 64
        else:
            receipt["publication"]["pins"]["default_two"] = None
        path.write_text(json.dumps(receipt))
    before = {path.relative_to(installed.root): path.read_bytes()
              for path in installed.root.rglob("*") if path.is_file()}
    if not damage.startswith("receipt-"):
        assert installed.operation(version, "needs-repair") == {"needed": True}
    installed.operation(version, "apply", succeeds=False)
    assert installed.traces[-1]["_validate_receipt"]["calls"] > 0
    assert current(installed.program) == version
    assert {path.relative_to(installed.root): path.read_bytes()
            for path in installed.root.rglob("*") if path.is_file()} == before

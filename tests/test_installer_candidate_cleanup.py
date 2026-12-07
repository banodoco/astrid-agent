"""A failed update must not leave its staged program version behind."""

import json
import subprocess
from types import SimpleNamespace

import pytest

from astrid.installer.backend import Backend
from astrid.installer.core import Installer, current, inspect_schema, write_json
from tests.test_installer_lifecycle import LifecycleBackend, _release_one


def _discarding(root, data, **overrides):
    class Backend_(LifecycleBackend):
        def run(self, argv, **_kwargs):
            return json.dumps({"identity": {"version": 33}, "target": 33})

        def discard_candidate(self, candidate, old=None):
            return Backend.discard_candidate(self, candidate, old)

        def prune_unreferenced_versions(self, old):
            return Backend.prune_unreferenced_versions(self, old)

        def start(self, version, data):
            super().start(version, data)
            if overrides.get("fail_start") and version != overrides["old"]:
                raise RuntimeError("the new release did not start")

        def validate_candidate(self, version, _data, _realm):
            if overrides.get("fail_validate"):
                raise ValueError("candidate rejected")

    backend = Backend_(root, data)
    backend.managed_by = None
    return backend


def test_candidate_removed_after_rollback(tmp_path):
    root, data, old = _release_one(tmp_path)
    backend = _discarding(root, data, fail_start=True, old=old)
    with pytest.raises(RuntimeError, match="did not start"):
        Installer(root, data, backend, say=lambda _l: None).run("update", {"release": 12})
    assert current(root) == old
    assert old.root.is_dir()
    assert not (root / "versions" / "candidate").exists()


def test_candidate_removed_when_validation_fails_before_stop(tmp_path):
    root, data, old = _release_one(tmp_path)
    backend = _discarding(root, data, fail_validate=True)
    with pytest.raises(ValueError, match="candidate rejected"):
        Installer(root, data, backend, say=lambda _l: None).run("update", {"release": 12})
    assert not (root / "versions" / "candidate").exists()
    assert current(root) == old and old.root.is_dir()
    assert not any(call[0] == "stop" for call in backend.calls)


def test_discard_never_removes_selected_or_old(tmp_path):
    root, data, old = _release_one(tmp_path)
    backend = _discarding(root, data)
    assert backend.discard_candidate(old, None) is False
    assert old.root.is_dir()
    other = root / "versions" / "other"
    other.mkdir()
    outside = SimpleNamespace(root=tmp_path / "elsewhere")
    assert backend.discard_candidate(outside, old) is False
    assert backend.discard_candidate(SimpleNamespace(root=other), old) is True
    assert not other.exists()


def test_prune_keeps_selected_old_and_journal_references(tmp_path):
    root, data, old = _release_one(tmp_path)
    for name in ("stale", "journaled"):
        (root / "versions" / name).mkdir()
    write_json(root / "update-transaction.json",
               {"old": {"root": str(old.root)}, "candidate": {"root": str(root / "versions" / "journaled")}})
    backend = _discarding(root, data)
    backend.managed_by = "pinokio"
    backend.prune_unreferenced_versions(old)
    assert sorted(p.name for p in (root / "versions").iterdir()) == ["installed", "journaled"]


def test_schema_check_against_live_runtime_says_to_stop_it(tmp_path):
    class Live:
        def run(self, *_a, **_k):
            raise subprocess.CalledProcessError(
                1, "python", output="ConflictError: realm SQLite files changed during preflight; retry while stopped")

    version = SimpleNamespace(python="python", env={})
    with pytest.raises(ValueError, match="astrid-runtime down --profile astrid"):
        inspect_schema(Live(), version, {"realm_root": "r", "realm_id": "i"})

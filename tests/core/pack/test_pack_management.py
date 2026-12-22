"""PK-9-agent: the fixed pack-management v1 operation behind the Runtime door.

The operation is owned by ``astrid.core.pack.pack_management`` and served by
``astrid.installer.pack_management``, the managed helper entry beside
``astrid/installer/update_job.py``. These cases prove view parity with PK-1, the
add/remove preview impact, stale-preview refusal, duplicate-retry receipt reuse,
decline forwarding and no state write on cancel, plus the helper entry the
Runtime dispatches to over the managed-helper pattern.
"""
from __future__ import annotations

import io
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from astrid.core.pack.identity import pack_digest
from astrid.core.pack.install import PackInstallError
from astrid.core.pack.release_manifest import install_release_manifest
from astrid.core.pack.transaction import install_group, read_group

ATTEMPT = "a" * 32


@pytest.fixture
def world(tmp_path: Path) -> SimpleNamespace:
    """A release whose host recommends nkd and ramp and requires core_dep."""
    from tests.core.pack.test_defaults import Repository

    repo = Repository(tmp_path / "source")
    repo.write_pack("host", "host v1\n")
    repo.write_pack("core_dep", "core\n")
    repo.write_pack("nkd", "nkd\n")
    repo.write_pack("ramp", "ramp\n")
    host = repo.work / "host" / "pack.yaml"
    host.write_text(host.read_text() + "default_addons: [nkd, ramp]\ndependencies: {packs: [core_dep]}\n",
                    encoding="utf-8")
    repo.publish()
    pins = {pack_id: {"repo": str(repo.bare), "commit": repo.commit, "digest_rule": "pack-tree-v1",
                      "digest": pack_digest(repo.work / pack_id)}
            for pack_id in ("host", "nkd", "ramp", "core_dep")}
    manifest = {"agent": {"sha": "fixture"}, "requested_packs": ["host"], "packs": pins}
    root = tmp_path / "Astrid" / "packs"
    # The host's required dependency is an ordinary independent install, not a companion.
    install_group(source=repo.bare, revision=repo.commit, packs={"core_dep": "core_dep"},
                  packs_root=root, python_packages={}, origin="user")
    install_release_manifest(manifest=manifest, packs_root=root, python_packages={})
    return SimpleNamespace(repo=repo, root=root, manifest=manifest, pins=pins)


def _call(world: SimpleNamespace, request: dict, **options) -> dict:
    from astrid.core.pack import pack_management

    return pack_management.handle(request, packs_root=world.root, manifest=world.manifest,
                                  python_packages={}, **options)


def _preview(world: SimpleNamespace, selected=(), declined=()) -> dict:
    revision = read_group(world.root).revision
    reply = _call(world, {"version": 1, "action": "preview", "revision": revision,
                          "selected": list(selected), "declined": list(declined)})
    return reply["preview"]


def _commit_request(preview: dict, attempt_id: str) -> dict:
    return {"version": 1, "action": "commit", "revision": preview["revision"],
            "selected": sorted(preview["kept"] + preview["add"]),
            "declined": sorted(preview["remove"]), "identities": preview["identities"],
            "attempt_id": attempt_id}


def _tree(root: Path) -> dict[str, bytes]:
    return {path.relative_to(root).as_posix(): path.read_bytes()
            for path in sorted(root.rglob("*")) if path.is_file()}


def test_view_is_the_pk1_projection(world: SimpleNamespace) -> None:
    from astrid.core.extensions.registry import ExtensionRegistry
    from astrid.core.pack import relationships

    registry = ExtensionRegistry().load()
    expected = relationships.build_relationship_view(registry=registry, packs_root=world.root)
    reply = _call(world, {"version": 1, "action": "view"}, registry=registry)
    assert reply == {"version": 1, "view": expected}
    assert reply["view"]["version"] == relationships.RELATIONSHIP_VIEW_VERSION
    assert reply["view"]["revision"] == read_group(world.root).revision


def test_preview_reports_the_add_remove_impact_without_writing(world: SimpleNamespace) -> None:
    before = read_group(world.root)
    plan = _preview(world, selected=["nkd"], declined=["ramp"])
    assert plan["offered"] == ["nkd", "ramp"]
    assert plan["kept"] == ["nkd"] and plan["add"] == [] and plan["remove"] == ["ramp"]
    assert set(plan["identities"]) == {"nkd", "ramp"}
    assert plan["revision"] == before.revision
    after = read_group(world.root)
    assert (after.revision, after.transaction_id) == (before.revision, before.transaction_id)


def test_preview_refuses_a_stale_view(world: SimpleNamespace) -> None:
    with pytest.raises(PackInstallError) as refusal:
        _call(world, {"version": 1, "action": "preview", "revision": 999, "selected": [], "declined": []})
    assert refusal.value.code == "stale_preview"


def test_commit_forwards_declines_and_reuses_the_receipt_on_an_identical_retry(world: SimpleNamespace) -> None:
    request = _commit_request(_preview(world, selected=["nkd"], declined=["ramp"]), ATTEMPT)
    first = _call(world, request)["receipt"]
    assert first["replayed"] is False

    snapshot = read_group(world.root)
    assert set(snapshot.paths) == {"core_dep", "host", "nkd"}
    assert snapshot.removals == ("ramp",)
    assert first["revision"] == snapshot.revision

    # The identical retry reuses the committed receipt instead of minting a new attempt.
    second = _call(world, request)["receipt"]
    assert second["replayed"] is True
    assert (second["transaction_id"], second["revision"]) == (first["transaction_id"], first["revision"])
    assert read_group(world.root).revision == snapshot.revision


def test_commit_refuses_a_stale_preview(world: SimpleNamespace) -> None:
    preview = _preview(world, selected=["nkd"], declined=["ramp"])
    before = read_group(world.root)
    request = _commit_request(preview, ATTEMPT)
    request["revision"] = preview["revision"] + 1
    with pytest.raises(PackInstallError) as refusal:
        _call(world, request)
    assert refusal.value.code == "stale_preview"
    after = read_group(world.root)
    assert (after.revision, after.transaction_id) == (before.revision, before.transaction_id)


def test_cancel_writes_nothing(world: SimpleNamespace) -> None:
    before = _tree(world.root.parent)
    reply = _call(world, {"version": 1, "action": "cancel", "attempt_id": ATTEMPT})
    assert reply == {"version": 1, "cancelled": True, "attempt_id": ATTEMPT}
    assert _tree(world.root.parent) == before


def test_managed_helper_entry_reads_stdin_and_refuses_cleanly(monkeypatch, capsys) -> None:
    from astrid.installer import pack_management as helper

    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(
        {"version": 1, "action": "cancel", "attempt_id": ATTEMPT})))
    helper.main()
    assert json.loads(capsys.readouterr().out) == {"version": 1, "cancelled": True, "attempt_id": ATTEMPT}

    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({"version": 1, "action": "nope"})))
    with pytest.raises(SystemExit) as exit_info:
        helper.main()
    assert exit_info.value.code == 1
    assert json.loads(capsys.readouterr().out)["reason"] == "invalid_request"


def test_managed_helper_entry_serves_the_view_as_the_runtime_dispatches_it(world: SimpleNamespace,
                                                                           tmp_path: Path) -> None:
    import runtime_protocol

    # The Runtime dispatches with the selected installation's Agent and Runtime
    # checkouts on the isolated interpreter's path (``sys.path[:0]=sys.argv[1:3]``).
    checkout = str(Path(__file__).resolve().parents[3])
    runtime = str(Path(runtime_protocol.__file__).resolve().parents[1])
    script = ("import sys; sys.path[:0]=sys.argv[1:3]; "
              "from astrid.installer.pack_management import main; main()")
    env = {key: value for key, value in os.environ.items()
           if key not in {"ASTRID_INSTALL_MANIFEST_URL", "PYTHONPATH", "PYTHONHOME"}}
    env["HOME"] = str(tmp_path)  # the helper resolves ~/Astrid/packs, the fixture collection
    result = subprocess.run([sys.executable, "-I", "-B", "-c", script, checkout, runtime],
                            input=json.dumps({"version": 1, "action": "view"}), text=True,
                            capture_output=True, env=env)
    assert result.returncode == 0, result.stderr
    reply = json.loads(result.stdout)
    assert reply["version"] == 1
    assert reply["view"]["version"] == 1
    assert reply["view"]["revision"] == read_group(world.root).revision

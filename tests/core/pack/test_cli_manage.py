"""Managed pack builder selection refuses untrusted implicit defaults."""
import json
import os
from pathlib import Path

import pytest

from astrid.core.pack import cli_manage
from astrid.core.pack.install import PackInstallError


def managed(tmp_path, monkeypatch):
    root = tmp_path / 'install'
    version = root / 'versions' / 'v1'
    prefix = version / 'py'
    module = prefix / 'lib' / 'astrid' / 'core' / 'pack' / 'cli_manage.py'
    module.parent.mkdir(parents=True)
    module.write_text('')
    (version / 'pack-build').mkdir()
    descriptor = version / 'pack-build' / 'toolchain.json'
    descriptor.write_text('{}')
    (root / 'current').write_text('v1\n')
    (version / 'version.json').write_text(json.dumps({
        'root': str(version), 'python': str(prefix / 'bin' / 'python'),
        'profile': str(version / 'profile'), 'env': {},
        'identity': {'release': 1, 'managed_by': None},
    }))
    monkeypatch.setattr(cli_manage.sys, 'prefix', str(prefix))
    monkeypatch.setattr(cli_manage, '__file__', str(module))
    monkeypatch.delenv(cli_manage.TOOLCHAIN_ENV, raising=False)
    return root, version, descriptor


def test_selected_managed_descriptor_requires_exact_installed_context(tmp_path, monkeypatch):
    root, version, descriptor = managed(tmp_path, monkeypatch)
    assert cli_manage._managed_toolchain() == descriptor
    (root / 'current').write_text('other\n')
    assert cli_manage._managed_toolchain() is None
    (root / 'current').write_text('v1\n')
    monkeypatch.setattr(cli_manage, '__file__', str(tmp_path / 'foreign.py'))
    assert cli_manage._managed_toolchain() is None


@pytest.mark.skipif(os.name == 'nt', reason='POSIX mode and symlink checks')
def test_implicit_descriptor_refuses_writable_and_aliases(tmp_path, monkeypatch):
    root, version, descriptor = managed(tmp_path, monkeypatch)
    descriptor.chmod(0o666)
    assert cli_manage._managed_toolchain() is None
    descriptor.chmod(0o600)
    descriptor.unlink()
    (version / 'foreign.json').write_text('{}')
    descriptor.symlink_to(version / 'foreign.json')
    assert cli_manage._managed_toolchain() is None


def test_explicit_flag_then_environment_precede_managed(tmp_path, monkeypatch):
    _, _, descriptor = managed(tmp_path, monkeypatch)
    env = tmp_path / 'env.json'; env.write_text('{}')
    flag = tmp_path / 'flag.json'; flag.write_text('{}')
    monkeypatch.setenv(cli_manage.TOOLCHAIN_ENV, str(env))
    with pytest.raises(PackInstallError, match='flag.json'):
        cli_manage._toolchain(str(flag))
    with pytest.raises(PackInstallError, match='env.json'):
        cli_manage._toolchain(None)
    monkeypatch.delenv(cli_manage.TOOLCHAIN_ENV)
    with pytest.raises(PackInstallError, match='toolchain.json'):
        cli_manage._toolchain(None)


def test_managed_descriptor_keeps_binary_and_api_hash_checks(tmp_path, monkeypatch):
    import hashlib
    from types import SimpleNamespace
    from astrid import pack_build

    _, version, descriptor = managed(tmp_path, monkeypatch)
    node = version / 'node'; node.write_bytes(b'node')
    esbuild = version / 'esbuild' / 'bin' / 'esbuild'
    esbuild.parent.mkdir(parents=True); esbuild.write_bytes(b'esbuild')
    api = esbuild.parent.parent / 'lib' / 'main.js'; api.parent.mkdir(); api.write_bytes(b'api')
    shared = version / 'pack-build' / 'shared.json'
    shared.write_text(json.dumps({'shared_modules': {k: {} for k in pack_build._SINGLETONS}}))
    sha = lambda p: hashlib.sha256(p.read_bytes()).hexdigest()
    descriptor.write_text(json.dumps({'version': 1, 'node_path': str(node), 'node_version': '20.19.4',
        'node_sha256': sha(node), 'esbuild_path': str(esbuild), 'esbuild_version': '0.27.7',
        'esbuild_sha256': sha(esbuild), 'shared_modules_lock': str(shared)}))
    monkeypatch.setattr(pack_build, '_API_HASH', sha(api))
    monkeypatch.setattr(cli_manage.subprocess, 'run', lambda args, **kw: SimpleNamespace(
        stdout='v20.19.4' if args[0] == str(node) else '0.27.7'))
    assert cli_manage._toolchain(None)['node_path'] == str(node)
    esbuild.write_bytes(b'tampered')
    with pytest.raises(PackInstallError, match='pinned sha256'):
        cli_manage._toolchain(None)


def test_packs_add_with_a_pending_host_refresh_prints_the_one_availability_line(tmp_path, monkeypatch, capsys):
    """The outbox stays pending for the host's next start; no acknowledgment wording is shown."""
    import argparse
    from types import SimpleNamespace

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(cli_manage, "_build_inputs", lambda *a, **k: ({}, None))
    monkeypatch.setattr(cli_manage, "_validation_snapshot", lambda: ({}, {}))
    monkeypatch.setattr(cli_manage, "_core_root", lambda: tmp_path)
    monkeypatch.setattr(cli_manage, "_composition_roots", lambda *a, **k: ())
    seen: dict[str, object] = {}

    def install(**kwargs):
        seen.update(kwargs)
        return SimpleNamespace(paths={"demo": tmp_path / "Astrid" / "packs" / "demo"},
                               transaction_id="tx", refresh_pending=True)

    monkeypatch.setattr(cli_manage, "install_group", install)
    args = argparse.Namespace(pack_id="demo", subpath="demo", source=str(tmp_path / "src"), revision="a" * 40,
                              packs_root=None, toolchain=None, yes=True)

    assert cli_manage._handle_add(args) == 0

    captured = capsys.readouterr()
    assert "refresh" not in seen  # one registrar: the host acknowledges at its next start
    lines = captured.out.splitlines()
    assert lines[-1] == "The pack is installed. Host refresh is pending."
    assert lines.count(lines[-1]) == 1
    assert "Refresh acknowledgment" not in captured.out + captured.err
    assert "retry the committed transaction refresh" not in captured.out + captured.err


def test_pending_pack_add_reports_only_the_known_transaction_state(tmp_path, monkeypatch, capsys):
    import argparse
    from types import SimpleNamespace

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(cli_manage, "_build_inputs", lambda *a, **k: ({}, None))
    monkeypatch.setattr(cli_manage, "_validation_snapshot", lambda: ({}, {}))
    monkeypatch.setattr(cli_manage, "_core_root", lambda: tmp_path)
    monkeypatch.setattr(cli_manage, "_composition_roots", lambda *a, **k: ())
    monkeypatch.setattr(cli_manage, "install_group", lambda **kwargs: SimpleNamespace(
        paths={"demo": tmp_path / "packs" / "demo"}, transaction_id="tx", refresh_pending=True))
    args = argparse.Namespace(pack_id="demo", subpath="demo", source=str(tmp_path / "src"),
                              revision="a" * 40, packs_root=None, toolchain=None, yes=True)

    assert cli_manage._handle_add(args) == 0
    assert capsys.readouterr().out.splitlines()[-1] == "The pack is installed. Host refresh is pending."


def _run_add_with_install_result(tmp_path, monkeypatch, install_result):
    import argparse

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(cli_manage, "_build_inputs", lambda *a, **k: ({}, None))
    monkeypatch.setattr(cli_manage, "_validation_snapshot", lambda: ({}, {}))
    monkeypatch.setattr(cli_manage, "_core_root", lambda: tmp_path)
    monkeypatch.setattr(cli_manage, "_composition_roots", lambda *a, **k: ())
    monkeypatch.setattr(cli_manage, "install_group", lambda **kwargs: install_result)
    args = argparse.Namespace(pack_id="demo", subpath="demo", source=str(tmp_path / "src"),
                              revision="a" * 40, packs_root=None, toolchain=None, yes=True)
    assert cli_manage._handle_add(args) == 0


def test_packs_add_reports_refreshed_when_host_acknowledged(tmp_path, monkeypatch, capsys):
    from types import SimpleNamespace

    _run_add_with_install_result(tmp_path, monkeypatch, SimpleNamespace(
        paths={"demo": tmp_path / "packs" / "demo"}, transaction_id="tx", refresh_pending=False))

    out = capsys.readouterr().out
    lowered = out.lower()
    assert "pending" not in lowered
    assert "refreshed" in lowered or "acknowledged" in lowered


def test_packs_add_reports_pending_when_host_has_not_acknowledged(tmp_path, monkeypatch, capsys):
    from types import SimpleNamespace

    _run_add_with_install_result(tmp_path, monkeypatch, SimpleNamespace(
        paths={"demo": tmp_path / "packs" / "demo"}, transaction_id="tx", refresh_pending=True))

    out = capsys.readouterr().out
    assert "pending" in out.lower()
    assert out.splitlines()[-1] == "The pack is installed. Host refresh is pending."


def test_packs_add_reports_refreshed_when_acknowledged_after_install_returned(tmp_path, monkeypatch, capsys):
    """The host clears the outbox after install_group's snapshot; the report must not say pending."""
    import json
    from types import SimpleNamespace

    transaction_id = "a" * 32
    root = tmp_path / "Astrid" / "packs"
    root.mkdir(parents=True)
    (root / ".group.json").write_text(json.dumps({
        "version": 1, "revision": 1, "transaction_id": transaction_id,
        "removals": [], "admissions": {}, "refresh": None,
    }), encoding="utf-8")
    _run_add_with_install_result(tmp_path, monkeypatch, SimpleNamespace(
        paths={"demo": root / "demo"}, transaction_id=transaction_id, revision=1, refresh_pending=True))

    out = capsys.readouterr().out
    lowered = out.lower()
    assert "pending" not in lowered
    assert "refreshed" in lowered or "acknowledged" in lowered


@pytest.mark.parametrize("approval", ["approved", "legacy", "foreign", "other_commit", "absent", "declined"])
def test_explicit_add_reviews_exact_approved_companions(tmp_path, monkeypatch, capsys, approval):
    from astrid.core.pack.cli import main as packs_cli_main
    from astrid.core.pack.identity import pack_digest, read_pin
    from astrid.core.pack.transaction import read_group
    from tests.core.pack.test_defaults import Repository

    repo = Repository(tmp_path / "source")
    repo.write_pack("ordinary_host", "host")
    repo.write_pack("toolkit", "toolkit")
    host = repo.work / "ordinary_host" / "pack.yaml"
    host.write_text(host.read_text() + "default_addons: [toolkit]\n", encoding="utf-8")
    addon = repo.work / "toolkit" / "pack.yaml"
    addon.write_text(addon.read_text() + "dependencies: {packs: [ordinary_host]}\n"
                     "permissions: [{id: network, reason: Companion review marker.}]\n", encoding="utf-8")
    repo.publish()
    pin = repo.defaults_manifest(("toolkit",))["packs"]["toolkit"]
    digest = pin["digest"]
    if approval == "legacy":
        pin = {"commit": pin["commit"], "digest": digest}
    elif approval == "foreign":
        pin = {**pin, "repo": "https://example.invalid/never-fetch.git"}
    elif approval == "other_commit":
        pin = {**pin, "commit": "f" * 40}
    snapshot = tmp_path / "approved.json"
    snapshot.write_text(json.dumps({} if approval == "absent" else {"toolkit": pin}), encoding="utf-8")
    monkeypatch.setenv("ASTRID_RELEASE_PACK_PINS", str(snapshot))
    monkeypatch.setenv("ASTRID_PACKS_PATH", "")
    root = tmp_path / "Astrid" / "packs"
    prompts = []

    def confirm(prompt):
        prompts.append(prompt)
        output = capsys.readouterr().out
        assert "Pack: ordinary_host" in output
        if approval in {"approved", "declined"}:
            assert "Default companion: toolkit" in output
            assert digest in output
            assert "Companion review marker." in output
        else:
            assert "Optional companion toolkit for ordinary_host not selected:" in output
            reason = "different_source" if approval in {"foreign", "other_commit"} else "missing_approved_pin"
            assert reason in output
            assert "Default companion: toolkit" not in output
        return "no" if approval == "declined" else "yes"

    monkeypatch.setattr("builtins.input", confirm)
    status = packs_cli_main(["add", str(repo.bare), "--pack-id", "ordinary_host",
                             "--subpath", "ordinary_host", "--revision", repo.commit,
                             "--packs-root", str(root)])
    assert len(prompts) == 1
    if approval == "declined":
        # Preserve the pre-existing packs-add cancellation exit contract.
        assert status == 1
        assert "Pack installation cancelled." in capsys.readouterr().out
        assert not root.exists() or not list(root.iterdir())
    else:
        assert status == 0
        result = read_group(root)
        assert result.revision == 1
        assert set(result.paths) == ({"ordinary_host", "toolkit"} if approval == "approved" else {"ordinary_host"})
        if approval == "approved":
            assert read_pin(result.paths["toolkit"] / "PIN")["digest"] == digest


@pytest.mark.parametrize("with_pack", [True, False])
def test_managed_release_snapshot_preserves_exact_companion_pins(tmp_path, monkeypatch, with_pack):
    from astrid.core.pack import release_manifest

    pin = {"repo": "https://example.invalid/repo.git", "commit": "a" * 40,
           "digest_rule": "pack-tree-v1", "digest": "b" * 64}
    expected = {"toolkit": pin} if with_pack else {}
    monkeypatch.setattr(release_manifest, "installed_release_manifest",
                        lambda: (tmp_path, {"packs": expected}))
    # The selected release, even an empty one, takes precedence over local policy.
    monkeypatch.setenv("ASTRID_RELEASE_PACK_PINS", str(tmp_path / "missing.json"))
    _packages, pins = cli_manage._validation_snapshot()
    assert dict(pins) == expected
    if with_pack:
        assert cli_manage._exact_pin(pins["toolkit"])

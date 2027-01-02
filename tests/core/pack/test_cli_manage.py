"""Managed pack builder selection refuses untrusted implicit defaults."""
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from astrid.core.pack import cli_manage
from astrid.core.pack.identity import pack_digest
from astrid.core.pack.install import PackInstallError
from astrid.core.pack.transaction import install_group, read_group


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
        'esbuild_sha256': sha(esbuild), 'shared_modules_lock': str(shared),
        'shared_modules_lock_sha256': sha(shared)}))
    monkeypatch.setattr(pack_build, '_API_HASH', sha(api))
    monkeypatch.setattr(cli_manage.subprocess, 'run', lambda args, **kw: SimpleNamespace(
        stdout='v20.19.4' if args[0] == str(node) else '0.27.7'))
    assert cli_manage._toolchain(None)['node_path'] == str(node)
    esbuild.write_bytes(b'tampered')
    with pytest.raises(PackInstallError, match='pinned sha256'):
        cli_manage._toolchain(None)


def _prepared_toolchain(tmp_path, monkeypatch):
    """A descriptor the launcher prepared, with every tool and the shared-module lock in place."""
    import hashlib
    from astrid import pack_build

    node = tmp_path / 'node'; node.write_bytes(b'node')
    esbuild = tmp_path / 'esbuild' / 'bin' / 'esbuild'
    esbuild.parent.mkdir(parents=True); esbuild.write_bytes(b'esbuild')
    api = esbuild.parent.parent / 'lib' / 'main.js'; api.parent.mkdir(); api.write_bytes(b'api')
    shared = tmp_path / 'shared.json'
    shared.write_text(json.dumps({'shared_modules': {k: {'url': f'/{i}.js'} for i, k in enumerate(sorted(pack_build._SINGLETONS))}}))
    sha = lambda p: hashlib.sha256(p.read_bytes()).hexdigest()
    descriptor = tmp_path / 'toolchain.json'
    fields = {'version': 1, 'node_path': str(node), 'node_version': '20.19.4', 'node_sha256': sha(node),
              'esbuild_path': str(esbuild), 'esbuild_version': '0.27.7', 'esbuild_sha256': sha(esbuild),
              'shared_modules_lock': str(shared), 'shared_modules_lock_sha256': sha(shared)}
    descriptor.write_text(json.dumps(fields))
    monkeypatch.setattr(pack_build, '_API_HASH', sha(api))
    monkeypatch.setattr(cli_manage.subprocess, 'run', lambda args, **kw: SimpleNamespace(
        stdout='v20.19.4' if args[0] == str(node) else '0.27.7'))
    return descriptor, shared, fields


def test_a_shared_module_lock_that_changed_after_preparation_is_refused(tmp_path, monkeypatch):
    descriptor, shared, _ = _prepared_toolchain(tmp_path, monkeypatch)
    # The same host that was prepared against is accepted, and its lock digest is what the artifacts record.
    assert cli_manage._toolchain(str(descriptor))['lock_sha256'] == json.loads(descriptor.read_text())['shared_modules_lock_sha256']

    other = json.loads(shared.read_text())
    other['shared_modules']['react'] = {'url': '/other-react.js'}
    shared.write_text(json.dumps(other))

    with pytest.raises(PackInstallError, match='Restart the launcher') as refused:
        cli_manage._toolchain(str(descriptor))
    assert refused.value.code == 'toolchain_unavailable'
    assert 'Nothing was changed' in str(refused.value)


def test_a_descriptor_without_the_lock_digest_or_with_a_bad_one_is_refused(tmp_path, monkeypatch):
    descriptor, _, fields = _prepared_toolchain(tmp_path, monkeypatch)
    without = {k: v for k, v in fields.items() if k != 'shared_modules_lock_sha256'}
    descriptor.write_text(json.dumps(without))
    with pytest.raises(PackInstallError, match='must hold exactly'):
        cli_manage._toolchain(str(descriptor))
    descriptor.write_text(json.dumps({**fields, 'shared_modules_lock_sha256': 'not-a-digest'}))
    with pytest.raises(PackInstallError, match='sha256 digest'):
        cli_manage._toolchain(str(descriptor))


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


# ── PK-2: CLI inspection and individual companion selection ─────────────────


@pytest.fixture
def selection_world(tmp_path, monkeypatch):
    """A host with two recommended companions and one required dependency."""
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
    pins = {pack_id: {"repo": str(repo.bare), "commit": repo.commit,
                      "digest_rule": "pack-tree-v1", "digest": pack_digest(repo.work / pack_id)}
            for pack_id in ("nkd", "ramp", "core_dep")}
    snapshot = tmp_path / "approved.json"
    snapshot.write_text(json.dumps(pins), encoding="utf-8")
    monkeypatch.setenv("ASTRID_RELEASE_PACK_PINS", str(snapshot))
    monkeypatch.setenv("ASTRID_PACKS_PATH", "")
    root = tmp_path / "Astrid" / "packs"
    # The host's required dependency is an ordinary independent install, not a companion.
    install_group(source=repo.bare, revision=repo.commit, packs={"core_dep": "core_dep"},
                  packs_root=root, python_packages={}, origin="user")
    return SimpleNamespace(repo=repo, root=root, pins=pins)


def _add_args(world, *extra):
    return ["add", str(world.repo.bare), "--pack-id", "host", "--subpath", "host",
            "--revision", world.repo.commit, "--packs-root", str(world.root), *extra]


def test_add_selects_one_companion_and_declines_the_rest(selection_world, capsys):
    from astrid.core.pack.cli import main as packs_cli_main

    assert packs_cli_main(_add_args(selection_world, "--companion", "nkd", "--yes")) == 0
    snapshot = read_group(selection_world.root)
    assert set(snapshot.paths) == {"core_dep", "host", "nkd"}
    assert snapshot.removals == ("ramp",)
    output = capsys.readouterr().out
    assert "Selected companions: nkd" in output
    assert "Declined companions: ramp" in output
    assert "Optional companion ramp for host not selected: declined." in output


def test_add_declines_an_explicit_companion_and_keeps_the_others(selection_world, capsys):
    from astrid.core.pack.cli import main as packs_cli_main

    assert packs_cli_main(_add_args(selection_world, "--decline", "ramp", "--yes")) == 0
    snapshot = read_group(selection_world.root)
    assert set(snapshot.paths) == {"core_dep", "host", "nkd"}
    assert snapshot.removals == ("ramp",)
    assert "Selected companions: nkd" in capsys.readouterr().out


def test_add_host_only_takes_no_recommended_companion(selection_world, capsys):
    from astrid.core.pack.cli import main as packs_cli_main

    assert packs_cli_main(_add_args(selection_world, "--host-only", "--yes")) == 0
    snapshot = read_group(selection_world.root)
    assert set(snapshot.paths) == {"core_dep", "host"}
    assert snapshot.removals == ("nkd", "ramp")
    output = capsys.readouterr().out
    assert "Selected companions: none" in output
    assert "Declined companions: nkd, ramp" in output


def test_add_refuses_a_selection_taken_from_a_stale_preview(selection_world, monkeypatch, capsys):
    from astrid.core.pack.cli import main as packs_cli_main

    real = cli_manage.preview_companions

    def stale(**options):
        offer = real(**options)
        # The collection moved after the preview was taken.
        offer["default_addons"]["group_revision"] += 1
        return offer

    monkeypatch.setattr(cli_manage, "preview_companions", stale)
    before = read_group(selection_world.root)
    assert packs_cli_main(_add_args(selection_world, "--companion", "nkd", "--yes")) == 1
    assert "preview was taken at another source or collection revision" in capsys.readouterr().err.lower()
    after = read_group(selection_world.root)
    assert (after.revision, after.transaction_id) == (before.revision, before.transaction_id)
    assert set(after.paths) == {"core_dep"}


def test_add_rejects_unknown_conflicting_and_folder_companion_choices(selection_world, tmp_path, capsys):
    from astrid.core.pack.cli import main as packs_cli_main

    assert packs_cli_main(_add_args(selection_world, "--companion", "nope", "--yes")) == 1
    assert "not offered companions" in capsys.readouterr().err
    assert packs_cli_main(_add_args(selection_world, "--companion", "nkd", "--decline", "nkd", "--yes")) == 1
    assert "both selected and declined" in capsys.readouterr().err
    assert packs_cli_main(_add_args(selection_world, "--host-only", "--companion", "nkd", "--yes")) == 1
    assert "--host-only" in capsys.readouterr().err

    folder = tmp_path / "host"
    folder.mkdir()
    (folder / "pack.yaml").write_text(
        "schema_version: 3\nid: host\nname: host\nversion: 1.0.0\npack_api: '2.0'\n"
        "documentation: {kind: none, reason: Fixture.}\n", encoding="utf-8")
    assert packs_cli_main(["add", str(folder), "--pack-id", "host", "--subpath", ".",
                           "--packs-root", str(selection_world.root), "--companion", "nkd", "--yes"]) == 1
    assert "Git --revision" in capsys.readouterr().err


def test_update_preserves_an_explicit_companion_opt_out(selection_world, monkeypatch):
    from astrid.core.pack.cli import main as packs_cli_main

    assert packs_cli_main(_add_args(selection_world, "--decline", "ramp", "--yes")) == 0
    assert read_group(selection_world.root).removals == ("ramp",)

    host = selection_world.repo.work / "host" / "pack.yaml"
    host.write_text(host.read_text().replace("version: 1.0.0", "version: 2.0.0"), encoding="utf-8")
    (selection_world.repo.work / "host" / "payload.txt").write_text("host v2\n", encoding="utf-8")
    selection_world.repo.publish()
    monkeypatch.setattr("builtins.input", lambda _prompt: "yes")

    assert packs_cli_main(["update", "--source", str(selection_world.repo.bare),
                           "--revision", selection_world.repo.commit, "--pack", "host=host",
                           "--packs-root", str(selection_world.root)]) == 0
    snapshot = read_group(selection_world.root)
    assert set(snapshot.paths) == {"core_dep", "host", "nkd"}
    assert snapshot.removals == ("ramp",)


def test_remove_refuses_a_pack_another_installed_pack_requires(selection_world, capsys):
    from astrid.core.pack.cli import main as packs_cli_main

    assert packs_cli_main(_add_args(selection_world, "--host-only", "--yes")) == 0
    before = read_group(selection_world.root)
    assert packs_cli_main(["remove", "core_dep", "--packs-root", str(selection_world.root), "--yes"]) == 1
    err = capsys.readouterr().err
    assert "core_dep" in err and "host" in err and "unavailable" in err
    after = read_group(selection_world.root)
    assert (after.revision, after.transaction_id) == (before.revision, before.transaction_id)
    assert set(after.paths) == {"core_dep", "host"}


def test_inspect_relationships_renders_declared_and_actual_use(tmp_path, monkeypatch, capsys):
    from astrid.core.pack import cli_inspect, relationships

    view = {
        "version": 1, "revision": 4, "transaction_id": "a" * 32,
        "packs": [{
            "pack_id": "host", "installed": True, "origin": "default", "source": "s",
            "commit": "c" * 40, "digest": "d" * 64,
            "public_entries": [{"id": "host.run", "active": True}],
            "requires": ["core_dep"], "required_by": [],
            "recommends": ["nkd"], "recommended_by": ["caller"],
            "extends": [], "extended_by": [],
            "calls": [{"host": "host", "entry": "h3", "operation": "reference.strength",
                       "version": 1, "summary": "Reference strength"}],
            "used_by": [{"pack_id": "retake", "host": "host", "entry": "h3",
                         "operation": "reference.strength", "version": 1, "receipt": {"job": "j1"}}],
        }],
        "problems": [{"kind": "disabled", "id": "host.palette", "point": "host.palette",
                      "path": "/p/host.palette.yaml", "error": "host.palette is disabled",
                      "fix": "remove it from [extensions] disable"}],
    }
    monkeypatch.setattr(relationships, "build_relationship_view", lambda **kwargs: view)
    monkeypatch.setattr(cli_inspect, "_personal_collection_root", lambda: None)
    monkeypatch.setattr("astrid.core.extensions.registry.ExtensionRegistry.load", lambda self: object())

    assert cli_inspect._inspect_relationships(pack_id="host", json_output=False) == 0
    output = capsys.readouterr().out
    assert "requires: core_dep" in output
    assert "recommends: nkd" in output
    assert "works with (declared calls):" in output and "host h3 reference.strength v1" in output
    assert "used by (receipts):" in output and "retake -> host h3 reference.strength v1" in output
    assert "disabled: host.palette" in output

    assert cli_inspect._inspect_relationships(pack_id="host", json_output=True) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["pack"]["pack_id"] == "host" and payload["revision"] == 4
    assert payload["problems"][0]["kind"] == "disabled"

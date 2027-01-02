"""Remotion admission consumes launch-bound Runtime validation."""
from __future__ import annotations

import shutil
import stat
import sys
from astrid.core.subprocess_env import build_child_subprocess_env


import json
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from astrid.core.rendering import remotion_runtime as runtime
from astrid.packs.rendering.rendering.renderers.remotion import run as remotion_run


@pytest.fixture
def installed_runtime(tmp_path, monkeypatch):
    # Reuse the launch-owner fixture: direct status consumers must carry the
    # same owned probe and local-schema proof as a real host launch.
    from tests.packs.rendering.test_render_export_task_adapter import _owned_validation_fixture

    owned_probe = runtime._owned_probe
    project, schema, node, environment, reference, calls = _owned_validation_fixture(
        tmp_path, monkeypatch
    )
    def admission_probe(argv, *, cwd, env, timeout):
        assert argv == [str(node), "--version"]
        assert cwd == project and timeout == 5
        calls.append((argv, dict(env)))
        return subprocess.CompletedProcess(argv, 0, "v20.19.4\n", ""), {}

    monkeypatch.setattr(runtime, "_owned_probe", admission_probe)
    monkeypatch.setattr(runtime, "_UNRESOLVED_PROBE_CUSTODY", [])
    monkeypatch.setattr(runtime, "_UNRESOLVED_VALIDATION_PROBES", [])
    return SimpleNamespace(
        project=project, schema=schema, node=node, environment=environment,
        reference=reference, calls=calls, owned_probe=owned_probe,
    )


def _activate_server_environment(monkeypatch, world, *, overrides=None):
    # Match the launch fixture exactly; ambient loader and task inputs must not
    # change the validation context after launch.
    values = {**world.environment, **world.reference, **(overrides or {})}
    values = {name: str(value) for name, value in values.items()}
    monkeypatch.setattr(os, "environ", values)
    return values


def test_status_uses_explicit_server_environment_and_launch_reference(installed_runtime, monkeypatch):
    world = installed_runtime
    server = {**world.environment, **world.reference}
    monkeypatch.setenv(runtime.REMOTION_PROJECT_DIR_ENV, "/ambient/foreign-remotion")
    monkeypatch.setenv(runtime.NODE_EXECUTABLE_ENV, "/ambient/foreign-node")
    monkeypatch.setenv(runtime.TIMELINE_SCHEMA_PYTHONPATH_ENV, "/ambient/foreign-schema")

    status = runtime.remotion_runtime_status(require_explicit_project=True, environment=server)

    assert status.available, status.reason
    assert status.project_dir == world.project
    assert status.node_executable == world.node
    assert status.remotion_cli == world.project / runtime.REMOTION_CLI_RELATIVE_PATH
    assert status.node_version == "v20.19.4"
    # Admission retains the three-probe launch proof and freshly checks Node.
    assert len(world.calls) == 4


@pytest.mark.parametrize("defect", ["node", "cli", "cli_escape", "package", "schema"])
def test_bad_launch_binding_disables_remotion_before_render_but_keeps_plain_work(
    installed_runtime, tmp_path, monkeypatch, defect,
):
    from astrid.core.execution.generic_host import GenericPackHost
    from astrid.packs.rendering.actions.render.task_adapter import (
        RenderExportRefused,
        RenderExportTaskAdapter,
    )
    from tests.packs.rendering.test_render_export_task_adapter import _task
    from tests.test_generic_host import _write_manifest

    world = installed_runtime
    overrides = {}
    if defect == "node":
        overrides[runtime.NODE_EXECUTABLE_ENV] = "relative-node"
    elif defect == "cli":
        (world.project / runtime.REMOTION_CLI_RELATIVE_PATH).unlink()
    elif defect == "cli_escape":
        cli = world.project / runtime.REMOTION_CLI_RELATIVE_PATH
        outside = tmp_path / "foreign-cli.js"
        outside.write_text("// foreign", encoding="utf-8")
        cli.unlink()
        cli.symlink_to(outside)
    elif defect == "package":
        (world.project / "node_modules/@banodoco/timeline-composition/package.json").unlink()
    else:
        overrides[runtime.TIMELINE_SCHEMA_PYTHONPATH_ENV] = str(tmp_path / "foreign-schema")
    _activate_server_environment(monkeypatch, world, overrides=overrides)

    packs = tmp_path / "packs"
    _write_manifest(packs / "plain", capability_id="test.plain")
    manifest = _write_manifest(packs / "render", capability_id="test.render")
    definition = json.loads(manifest.read_text(encoding="utf-8"))
    definition["metadata"].update(adapter_family="cpu", requires_remotion=True)
    manifest.write_text(json.dumps(definition), encoding="utf-8")
    host = GenericPackHost(pack_roots=[packs])
    host.discover()
    host.preflight()

    assert host.capabilities["test.plain"].ready
    refused = host.capabilities["test.render"]
    assert not refused.ready
    reason = refused.preflight["remotion"]["reason"]
    task = _task(root=tmp_path)
    task.spec["timeline_snapshot"]["config"]["clips"] = [
        {"id": "title", "at": 0, "track": "v", "clipType": "text-card", "hold": 1}
    ]
    with pytest.raises(RenderExportRefused) as caught:
        RenderExportTaskAdapter().execute(task=task, staging_dir=tmp_path / "staging")
    assert reason in str(caught.value)


def test_windows_probe_environment_keeps_only_platform_safe_projection(monkeypatch, tmp_path):
    monkeypatch.setattr(runtime.sys, "platform", "win32")
    source = {
        "USERPROFILE": str(tmp_path), "SYSTEMROOT": r"C:\Windows",
        "NODE_OPTIONS": "--require task-controlled.js", "PYTHONPATH": "/task-controlled",
    }

    projected = runtime._probe_environment(source)

    assert projected["USERPROFILE"] == str(tmp_path)
    assert projected["SYSTEMROOT"] == r"C:\Windows"
    assert "NODE_OPTIONS" not in projected and "PYTHONPATH" not in projected


def test_schema_admission_tolerates_windows_fstat_mode_divergence(installed_runtime, monkeypatch):
    world = installed_runtime
    original = os.fstat

    def windows_fstat(fd):
        facts = original(fd)
        values = list(facts)
        values[0] = facts.st_mode & 0o170000
        return os.stat_result(values)

    monkeypatch.setattr(os, "fstat", windows_fstat)
    status = runtime.remotion_runtime_status(
        require_explicit_project=True,
        environment={**world.environment, **world.reference},
    )

    assert status.available, status.reason


def test_unresolved_probe_custody_is_fatal_to_launch_and_host_preflight(
    installed_runtime, tmp_path, monkeypatch,
):
    from astrid.core.execution import process_group
    from astrid.core.execution.generic_host import GenericPackHost, HostError
    from astrid.sdk import host_bootstrap
    from tests.test_generic_host import _write_manifest

    world = installed_runtime
    _activate_server_environment(monkeypatch, world)
    monkeypatch.setattr(runtime, "_owned_probe", world.owned_probe)
    child = SimpleNamespace(pid=12345, returncode=None)

    def timeout(*_args, **_kwargs):
        raise subprocess.TimeoutExpired("node", 5)

    def cleanup_refusal(*_args, **_kwargs):
        raise RuntimeError("simulated live child; cleanup unproved")

    monkeypatch.setattr(process_group, "popen_owned_group", lambda *_a, **_k: child)
    monkeypatch.setattr(child, "communicate", timeout, raising=False)
    monkeypatch.setattr(process_group, "terminate_group", cleanup_refusal)
    with pytest.raises(runtime.RemotionProbeCleanupError) as probe_error:
        runtime._owned_probe([str(world.node), "--version"], cwd=world.project,
                             env={"PATH": os.defpath, "HOME": str(tmp_path)}, timeout=5)
    assert probe_error.value.process is child
    assert probe_error.value.cleanup_error.args == ("simulated live child; cleanup unproved",)

    with pytest.raises(host_bootstrap.PackHostBootstrapError, match="launch is blocked") as bootstrap:
        host_bootstrap._verify_remotion_probe_custody({**world.environment, **world.reference})
    assert bootstrap.value.__cause__ is probe_error.value

    packs = tmp_path / "packs"
    manifest = _write_manifest(packs / "render", capability_id="test.render")
    definition = json.loads(manifest.read_text(encoding="utf-8"))
    definition["metadata"].update(adapter_family="cpu", requires_remotion=True)
    manifest.write_text(json.dumps(definition), encoding="utf-8")
    host = GenericPackHost(pack_roots=[packs])
    host.discover()
    with pytest.raises(HostError, match="probe cleanup is unproved") as caught:
        host.preflight()
    assert caught.value.__cause__ is probe_error.value


def test_direct_backend_validates_schema_before_registry_or_render(
    installed_runtime, monkeypatch, tmp_path,
):
    world = installed_runtime
    _activate_server_environment(
        monkeypatch, world,
        overrides={runtime.TIMELINE_SCHEMA_PYTHONPATH_ENV: str(tmp_path / "foreign-schema")},
    )
    launched = []
    monkeypatch.setattr(
        remotion_run, "_regenerate_element_registries",
        lambda *_args: launched.append("registry regeneration"),
    )

    with pytest.raises(FileNotFoundError, match="timeline schema"):
        remotion_run.capture_remotion_frames(
            tmp_path / "timeline.json", tmp_path / "assets.json", tmp_path / "frames", [0],
            project_dir=world.project,
        )
    assert launched == []


def test_direct_backend_accepts_launch_bound_schema_before_registry(
    installed_runtime, monkeypatch, tmp_path,
):
    world = installed_runtime
    _activate_server_environment(monkeypatch, world)

    class ReachedRegistry(Exception):
        pass

    monkeypatch.setattr(
        remotion_run, "_regenerate_element_registries",
        lambda *_args: (_ for _ in ()).throw(ReachedRegistry()),
    )
    with pytest.raises(ReachedRegistry):
        remotion_run.capture_remotion_frames(
            tmp_path / "timeline.json", tmp_path / "assets.json", tmp_path / "frames", [0],
            project_dir=world.project,
        )


@pytest.mark.parametrize("generated", ["missing", "stale"])
def test_renderer_refuses_unsuccessful_registry_repair(tmp_path, monkeypatch, generated):
    project = tmp_path / "remotion"
    src = project / "node_modules/@banodoco/timeline-composition/typescript/src"
    src.mkdir(parents=True)
    state = {"hash": "current", "content_hashes": {
        kind: "a" * 64 for kind in ("effects", "animations", "transitions")
    }}
    monkeypatch.setattr(remotion_run, "gen_effect_registry", object())
    monkeypatch.setattr(remotion_run, "_effective_registry_state", lambda _theme: state)
    if generated == "stale":
        for path in remotion_run._registry_output_paths(project):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("// stale")

    def generated_process(*args, **kwargs):
        token = kwargs["env"][remotion_run.remotion_lock.REMOTION_LOCK_TOKEN_ENV]
        receipt = remotion_run.remotion_lock.REMOTION_LOCK_RECEIPT_PREFIX + token + "\n"
        return subprocess.CompletedProcess(args[0], 0, receipt, "")

    monkeypatch.setattr(remotion_run.subprocess, "run", generated_process)
    with remotion_run.remotion_lock.remotion_render_lock():
        with pytest.raises(RuntimeError, match="missing or stale after regeneration"):
            remotion_run._regenerate_element_registries_locked(project, None)
    assert not (project / remotion_run._REGISTRY_STATE_PATH).exists()


# Parent coverage retained during the Release-1 + Timeline merge.
@pytest.fixture
def parent_installed_runtime(installed_runtime, monkeypatch):
    """Retain the former direct-consumer fixture view over the launch fixture.

    The launch proof remains real. Its setup probes are distinct from the
    direct consumer's bounded probes, which the retained assertions inspect.
    """
    world = SimpleNamespace(**vars(installed_runtime))
    world.cli = world.project / runtime.REMOTION_CLI_RELATIVE_PATH
    world.original_probe = world.owned_probe
    _activate_server_environment(monkeypatch, world)
    world.calls = []
    original = runtime._owned_probe

    def record(argv, **kwargs):
        world.calls.append((argv, kwargs))
        return original(argv, **kwargs)

    monkeypatch.setattr(runtime, "_owned_probe", record)
    return world


def test_direct_status_runs_bounded_node_and_isolated_schema_checks(parent_installed_runtime):
    world = parent_installed_runtime
    artifacts = sorted(world.project.parent.rglob("remotion-validation-*.json"))
    status = runtime.remotion_runtime_status(require_explicit_project=True)
    assert status.available, status.reason
    assert (status.node_executable, status.remotion_cli, status.node_version) == (world.node, world.cli, "v20.19.4")
    # The launch owner already ran the isolated schema probes; the direct
    # consumer reuses that proof and repeats only its own bounded Node probe.
    assert [argv for argv, _ in world.calls] == [[str(world.node), "--version"]]
    assert all(kwargs["timeout"] == 5 for _, kwargs in world.calls)
    assert sorted(world.project.parent.rglob("remotion-validation-*.json")) == artifacts

def test_status_uses_explicit_server_environment(parent_installed_runtime, monkeypatch):
    world = parent_installed_runtime
    # The explicit environment is a complete launch context; only its clean
    # projection ever reaches the bounded Node probe.
    server_env = {**world.environment, **world.reference}
    monkeypatch.setenv(runtime.REMOTION_PROJECT_DIR_ENV, "/ambient/foreign-remotion")
    monkeypatch.setenv(runtime.NODE_EXECUTABLE_ENV, "/ambient/foreign-node")
    monkeypatch.setenv(runtime.TIMELINE_SCHEMA_PYTHONPATH_ENV, "/ambient/foreign-schema")
    monkeypatch.setenv("HOME", "/ambient/foreign-home")
    status = runtime.remotion_runtime_status(
        require_explicit_project=True, environment=server_env
    )
    assert status.available, status.reason
    assert status.project_dir == world.project
    assert status.node_executable == world.node
    probe_env = world.calls[0][1]["env"]
    assert probe_env["PATH"] == server_env["PATH"]
    assert probe_env["HOME"] == server_env["HOME"] != "/ambient/foreign-home"

@pytest.mark.parametrize("configured", ["", "relative-node", "missing-node", "directory", "not-executable"])
def test_bad_node_is_unavailable_with_reason(parent_installed_runtime, monkeypatch, configured):
    world = parent_installed_runtime
    value = configured
    if configured == "missing-node":
        value = str(world.node.with_name("absent"))
    elif configured == "directory":
        value = str(world.project)
    elif configured == "not-executable":
        monkeypatch.setattr(runtime.os, "access", lambda _path, _mode: False)
        value = str(world.node)
    monkeypatch.setenv(runtime.NODE_EXECUTABLE_ENV, value)
    status = runtime.remotion_runtime_status(require_explicit_project=True)
    assert not status.available
    assert runtime.NODE_EXECUTABLE_ENV in status.reason
    assert not world.calls

@pytest.mark.parametrize("version,code", [("v26.0.0", 0), ("not node", 0), ("v20.19.4", 1)])
def test_wrong_node_is_unavailable(parent_installed_runtime, monkeypatch, version, code):
    monkeypatch.setattr(runtime, "_owned_probe", lambda argv, **kw: (subprocess.CompletedProcess(argv, code, version, "bad node"), {}))
    status = runtime.remotion_runtime_status(require_explicit_project=True)
    assert not status.available and "Node" in status.reason

@pytest.mark.parametrize("package", runtime._REQUIRED_PACKAGES)
def test_each_required_package_is_checked(parent_installed_runtime, package):
    (parent_installed_runtime.project / "node_modules/@banodoco" / package / "package.json").unlink()
    status = runtime.remotion_runtime_status(require_explicit_project=True)
    assert not status.available and f"@banodoco/{package}" in status.reason
    assert not parent_installed_runtime.calls

def test_cli_cannot_escape_server_project(parent_installed_runtime, monkeypatch):
    world = parent_installed_runtime
    outside = world.project.parent / "foreign-cli.js"
    outside.write_text("// foreign")
    original = Path.resolve
    def resolve(path, *args, **kwargs):
        return outside if path == world.cli else original(path, *args, **kwargs)
    monkeypatch.setattr(Path, "resolve", resolve)
    status = runtime.remotion_runtime_status(require_explicit_project=True)
    assert not status.available and "CLI escapes" in status.reason

@pytest.mark.parametrize("origin", ["relative/__init__.py", "/foreign/banodoco_timeline_schema/__init__.py"])
def test_foreign_schema_origin_is_unavailable(parent_installed_runtime, monkeypatch, origin):
    # The Agent source pins exactly one timeline schema root; the launch-bound
    # status refuses any other spelling before it probes or renders.
    assert runtime.remotion_runtime_status(require_explicit_project=True).available
    monkeypatch.setenv(runtime.TIMELINE_SCHEMA_PYTHONPATH_ENV, origin)
    status = runtime.remotion_runtime_status(require_explicit_project=True)
    expected = {"relative/__init__.py": "must be an absolute path",
                "/foreign/banodoco_timeline_schema/__init__.py": "schema origin differs"}[origin]
    assert not status.available and expected in status.reason

def test_filmstrip_backend_requires_schema_origin_before_registry_or_render(
    parent_installed_runtime, monkeypatch, tmp_path
):
    world = parent_installed_runtime
    launched = []
    monkeypatch.setenv(
        runtime.TIMELINE_SCHEMA_PYTHONPATH_ENV,
        "/foreign/banodoco_timeline_schema/timeline-config.schema.json",
    )
    monkeypatch.setattr(
        remotion_run,
        "_regenerate_element_registries",
        lambda *args: launched.append("registry regeneration"),
    )

    with pytest.raises(FileNotFoundError, match="schema origin differs"):
        remotion_run.capture_remotion_frames(
            tmp_path / "timeline.json",
            tmp_path / "assets.json",
            tmp_path / "frames",
            [0],
            project_dir=world.project,
        )
    assert launched == []

def test_filmstrip_backend_accepts_good_schema_for_selected_server_project(
    parent_installed_runtime, monkeypatch, tmp_path
):
    world = parent_installed_runtime

    class ReachedRegistry(Exception):
        pass

    def stop_after_runtime_validation(*_args):
        raise ReachedRegistry

    monkeypatch.setattr(
        remotion_run, "_regenerate_element_registries", stop_after_runtime_validation
    )
    with pytest.raises(ReachedRegistry):
        remotion_run.capture_remotion_frames(
            tmp_path / "timeline.json",
            tmp_path / "assets.json",
            tmp_path / "frames",
            [0],
            project_dir=world.project,
        )

@pytest.mark.parametrize("failure", [OSError("unreadable runtime"), RuntimeError("probe cleanup unproved"), subprocess.TimeoutExpired("node", 5)])
def test_probe_failure_returns_unavailable_instead_of_raising(parent_installed_runtime, monkeypatch, failure):
    def fail(*args, **kwargs):
        raise failure
    monkeypatch.setattr(runtime, "_owned_probe", fail)
    status = runtime.remotion_runtime_status(require_explicit_project=True)
    assert not status.available and str(failure) in status.reason

def test_real_owned_probe_cleanup_failure_is_fatal_through_host_preflight(
    parent_installed_runtime, monkeypatch, tmp_path
):
    from astrid.core.execution import process_group
    from astrid.core.execution.generic_host import GenericPackHost, HostError
    from astrid.sdk import host_bootstrap
    from tests.test_generic_host import _write_manifest

    monkeypatch.setattr(runtime, "_UNRESOLVED_PROBE_CUSTODY", [], raising=False)
    child = SimpleNamespace(pid=12345, returncode=None)

    def timed_out(*_args, **_kwargs):
        raise subprocess.TimeoutExpired("node", 5)

    def failed_cleanup(*_args, **_kwargs):
        raise RuntimeError("simulated live child; cleanup unproved")

    monkeypatch.setattr(process_group, "popen_owned_group", lambda *_args, **_kwargs: child)
    monkeypatch.setattr(child, "communicate", timed_out, raising=False)
    monkeypatch.setattr(process_group, "terminate_group", failed_cleanup)
    monkeypatch.setattr(runtime, "_owned_probe", parent_installed_runtime.original_probe)
    render_root = tmp_path / "render"
    _write_manifest(render_root, capability_id="test.render")
    manifest = render_root / "executor.yaml"
    import json
    definition = json.loads(manifest.read_text(encoding="utf-8"))
    definition["metadata"].update({"adapter_family": "render", "requires_remotion": True})
    manifest.write_text(json.dumps(definition), encoding="utf-8")

    with pytest.raises(RuntimeError, match="cleanup is unproved") as probe_error:
        runtime.remotion_runtime_status(require_explicit_project=True)
    assert probe_error.value.process is child
    with pytest.raises(host_bootstrap.PackHostBootstrapError, match="pack host launch is blocked"):
        host_bootstrap._verify_remotion_probe_custody({
            runtime.REMOTION_PROJECT_DIR_ENV: str(parent_installed_runtime.project),
            runtime.NODE_EXECUTABLE_ENV: str(parent_installed_runtime.node),
            runtime.TIMELINE_SCHEMA_PYTHONPATH_ENV: str(parent_installed_runtime.schema),
        })
    original_status = runtime.remotion_runtime_status
    monkeypatch.setattr(
        runtime, "remotion_runtime_status",
        lambda **_kwargs: (_ for _ in ()).throw(probe_error.value),
    )

    host = GenericPackHost(pack_roots=[tmp_path])
    host.discover()
    with pytest.raises(HostError, match="probe cleanup is unproved") as caught:
        host.preflight()
    assert caught.value.__cause__.process is child
    assert "simulated live child" in str(caught.value.__cause__.cleanup_error)
    with pytest.raises(runtime.RemotionProbeCleanupError, match="trusted Remotion probe cleanup is unproved") as repeated:
        original_status(require_explicit_project=True)
    assert repeated.value is probe_error.value
    assert repeated.value.process is child

def test_schema_probe_preserves_real_owned_cleanup_failure(parent_installed_runtime, monkeypatch, tmp_path):
    from astrid.core.execution import process_group

    monkeypatch.setattr(runtime, "_UNRESOLVED_PROBE_CUSTODY", [], raising=False)
    monkeypatch.setattr(runtime, "_UNRESOLVED_VALIDATION_PROBES", [], raising=False)
    child = SimpleNamespace(pid=12347, returncode=None)
    monkeypatch.setattr(process_group, "popen_owned_group", lambda *_args, **_kwargs: child)
    monkeypatch.setattr(child, "communicate", lambda **_kwargs: (_ for _ in ()).throw(
        subprocess.TimeoutExpired("python", 5)
    ), raising=False)
    cleanup = RuntimeError("schema child termination unproved")
    monkeypatch.setattr(
        process_group, "terminate_group", lambda *_args, **_kwargs: (_ for _ in ()).throw(cleanup)
    )
    # The schema probe is no longer a direct seam: it runs inside launch
    # validation, so drive the cleanup failure through that transaction. The
    # Node version probe is answered normally so the failure is the schema
    # probe's own custody failure.
    real_probe, seen = parent_installed_runtime.original_probe, []

    def owned(argv, **kwargs):
        seen.append(argv)
        if argv[-1] == "--version":
            return subprocess.CompletedProcess(argv, 0, "v20.19.4\n", ""), {}
        return real_probe(argv, **kwargs)

    monkeypatch.setattr(runtime, "_owned_probe", owned)
    env = dict(parent_installed_runtime.environment)
    with pytest.raises(runtime.RemotionProbeCleanupError, match="cleanup is unproved") as caught:
        runtime.prepare_remotion_validation(
            artifact_directory=tmp_path / "validation", host_environment=env,
            python_executable=sys.executable, launch_id="e" * 32, contexts={"host": env})
    assert seen[-1][:5] == [sys.executable, "-X", "utf8", "-I", "-c"]
    assert caught.value.process is child
    assert caught.value.cleanup_error is cleanup

def test_real_owned_probe_timeout_with_verified_cleanup_degrades(parent_installed_runtime, monkeypatch):
    from astrid.core.execution import process_group

    monkeypatch.setattr(runtime, "_UNRESOLVED_PROBE_CUSTODY", [])
    child = SimpleNamespace(pid=12346, returncode=None)
    monkeypatch.setattr(process_group, "popen_owned_group", lambda *_args, **_kwargs: child)
    monkeypatch.setattr(child, "communicate", lambda **_kwargs: (_ for _ in ()).throw(
        subprocess.TimeoutExpired("node", 5)
    ), raising=False)
    monkeypatch.setattr(process_group, "terminate_group", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(child, "wait", lambda **_kwargs: setattr(child, "returncode", 0), raising=False)
    monkeypatch.setattr(process_group, "verify_tree_absent", lambda _child: None)
    monkeypatch.setattr(runtime, "_owned_probe", parent_installed_runtime.original_probe)

    status = runtime.remotion_runtime_status(require_explicit_project=True)
    assert not status.available
    assert "trusted Node version probe failed" in status.reason
    assert "timed out" in status.reason
    assert not runtime._UNRESOLVED_PROBE_CUSTODY

def test_missing_home_preserves_windows_probe_environment(tmp_path, monkeypatch):
    # The whole status path runs on a simulated win32, HOME-less host: launch
    # validation (prepare_remotion_validation) and status admission both see
    # the same platform and environment. The win32 mock is scoped to the two
    # modules that branch on it, never to the global sys, and the import-time
    # Windows key tuples are extended exactly as the product does on Windows.
    from astrid.core import subprocess_env
    from tests.packs.rendering.test_render_export_task_adapter import _owned_validation_fixture

    class Win32Sys:
        platform = "win32"

        def __getattr__(self, name):
            return getattr(sys, name)

    proxy = Win32Sys()
    monkeypatch.setattr(runtime, "sys", proxy)
    monkeypatch.setattr(subprocess_env, "sys", proxy)
    windows_keys = tuple(sorted(subprocess_env._WINDOWS_BASE_ENV))
    monkeypatch.setattr(runtime, "_NODE_ENV_KEYS", runtime._NODE_ENV_KEYS + windows_keys)
    monkeypatch.setattr(runtime, "_SCHEMA_ENV_KEYS", runtime._SCHEMA_ENV_KEYS + windows_keys)

    # The launch fixture's schema reply reports the simulated host's platform.
    def win32_schema_reply(closure, _call_number):
        closure["startup"]["platform"] = "win32"

    project, _schema, node, environment, _reference, calls = _owned_validation_fixture(
        tmp_path, monkeypatch, schema_result_transform=win32_schema_reply,
    )
    # The fixture's own (HOME-ful) launch record is not this host's: discard it
    # so the HOME-less launch below starts from an empty artifact directory.
    shutil.rmtree(tmp_path / "artifacts")
    userprofile = str(tmp_path)
    host = {name: value for name, value in environment.items() if name != "HOME"}
    host.update({
        "USERPROFILE": userprofile, "SYSTEMROOT": r"C:\Windows",
        "NODE_OPTIONS": "--require task-controlled.js", "PYTHONPATH": "/task-controlled",
    })
    assert "HOME" not in host

    # Admission runs for real on the HOME-less host: launch validation first,
    # then the public status call under that same environment.
    reference = runtime.prepare_remotion_validation(
        artifact_directory=tmp_path / "artifacts", host_environment=host,
        python_executable=sys.executable, launch_id="b" * 32, contexts={"host": host},
    )
    server = {name: str(value) for name, value in {**host, **reference}.items()}
    assert "HOME" not in server
    monkeypatch.setattr(os, "environ", server)
    calls.clear()
    status = runtime.remotion_runtime_status(require_explicit_project=True)
    assert status.available, status.reason
    assert (status.project_dir, status.node_executable) == (project, node)
    assert [argv for argv, _ in calls] == [[str(node), "--version"]]
    probe_env = calls[0][1]
    assert "HOME" not in probe_env
    assert probe_env["USERPROFILE"] == userprofile
    assert probe_env["SYSTEMROOT"] == r"C:\Windows"
    assert "NODE_OPTIONS" not in probe_env and "PYTHONPATH" not in probe_env
    # Admission's HOME->USERPROFILE fallback is what the projection preserves.
    runtime.probe_context(environment={"USERPROFILE": userprofile}, python_executable=sys.executable)
    with pytest.raises(runtime.RemotionValidationError, match="absolute HOME"):
        runtime.probe_context(environment={"USERPROFILE": "relative"}, python_executable=sys.executable)

def test_windows_stat_fstat_mode_divergence_cannot_block_status(parent_installed_runtime, monkeypatch):
    original = os.fstat
    def windows_fstat(fd):
        facts = original(fd)
        # Windows fstat omits the path stat's permission bits for the same file.
        values = list(facts)
        values[0] = stat.S_IFMT(facts.st_mode)
        return os.stat_result(values)
    monkeypatch.setattr(os, "fstat", windows_fstat)
    status = runtime.remotion_runtime_status(require_explicit_project=True)
    assert status.available, status.reason

def test_worker_environment_keeps_server_owned_render_paths(parent_installed_runtime):
    world = parent_installed_runtime
    server = {runtime.NODE_EXECUTABLE_ENV: str(world.node),
              runtime.REMOTION_PROJECT_DIR_ENV: str(world.project),
              runtime.TIMELINE_SCHEMA_PYTHONPATH_ENV: str(world.schema)}
    child = build_child_subprocess_env(base={}, parent=server, explicit_env={key: "/task-controlled" for key in server})
    assert all(child[key] == value for key, value in server.items())

def test_real_isolated_schema_probe_uses_configured_origin(tmp_path):
    import shutil

    from tests.packs.rendering.test_render_export_task_adapter import _stage_schema

    # The probe admits only an owner-only Agent source; stage one so the check
    # does not depend on the umask that created this checkout.
    source = tmp_path / "agent"
    shutil.copytree(
        runtime.REPO_ROOT / "astrid", source / "astrid",
        copy_function=shutil.copyfile,
        ignore=shutil.ignore_patterns("__pycache__", "packs"),
    )
    schema = _stage_schema(source)
    for directory in (source, *(path for path in source.rglob("*") if path.is_dir())):
        directory.chmod(0o755)
    result = subprocess.run(
        [sys.executable, "-X", "utf8", "-I", "-c", runtime._schema_probe_source(), str(schema),
         str(source), "source"],
        cwd=schema.parent, env={"PATH": os.defpath}, capture_output=True, text=True, timeout=5,
    )
    assert result.returncode == 0, result.stderr
    assert Path(json.loads(result.stdout)["origin"]) == schema

@pytest.mark.parametrize("defect", ["node", "cli", "package", "schema_origin"])
def test_bad_runtime_refuses_render_with_preflight_reason_and_host_keeps_other_work(
    parent_installed_runtime, tmp_path, monkeypatch, defect,
):
    import json

    from astrid.core.execution.generic_host import GenericPackHost
    from astrid.packs.rendering.actions.render.task_adapter import (
        RenderExportRefused,
        RenderExportTaskAdapter,
    )
    from tests.packs.rendering.test_render_export_task_adapter import _task
    from tests.test_generic_host import _write_manifest

    world = parent_installed_runtime
    if defect == "node":
        monkeypatch.setenv(runtime.NODE_EXECUTABLE_ENV, "relative-node")
    elif defect == "cli":
        world.cli.unlink()
    elif defect == "package":
        (world.project / "node_modules/@banodoco" / runtime._REQUIRED_PACKAGES[0]
         / "package.json").unlink()
    else:
        monkeypatch.setenv(runtime.TIMELINE_SCHEMA_PYTHONPATH_ENV, "/foreign/schema.py")
    root = tmp_path / "packs"
    _write_manifest(root / "plain", capability_id="test.plain")
    manifest = _write_manifest(root / "render", capability_id="test.render")
    definition = json.loads(manifest.read_text())
    definition["metadata"].update(adapter_family="cpu", requires_remotion=True)
    manifest.write_text(json.dumps(definition))
    host = GenericPackHost(pack_roots=[root])
    host.discover()
    host.preflight()
    assert host.capabilities["test.plain"].ready
    refused = host.capabilities["test.render"]
    assert not refused.ready
    reason = refused.preflight["remotion"]["reason"]
    assert reason == runtime.remotion_runtime_status(require_explicit_project=True).reason
    task = _task(root=tmp_path)
    task.spec["timeline_snapshot"]["config"]["clips"] = [
        {"id": "title", "at": 0, "track": "v", "clipType": "text-card", "hold": 1}]
    with pytest.raises(RenderExportRefused) as caught:
        RenderExportTaskAdapter().execute(task=task, staging_dir=tmp_path / "staging")
    assert reason in str(caught.value)

def test_installed_bundle_refuses_stale_provisioned_registry(tmp_path, monkeypatch):
    from astrid.packs.rendering.rendering.renderers.remotion import run
    project = tmp_path / "remotion"
    (project / "node_modules/@banodoco/timeline-composition/typescript/src").mkdir(parents=True)
    monkeypatch.setattr(run, "gen_effect_registry", None)
    for path in run._registry_output_paths(project):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("// stale")
    run._write_registry_state(project, {"content_hashes": {"effects": "a" * 64}})
    with pytest.raises(RuntimeError, match="stale generated element registries"):
        run._regenerate_element_registries_locked(project, None)


def test_concurrent_first_consumers_share_one_validation(installed_runtime, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier, Event
    from astrid.packs.rendering.rendering.renderers.remotion import lock

    world = installed_runtime
    monkeypatch.setattr(os, "environ", dict(world.environment))
    entered, release = Event(), Event()
    callers = Barrier(4)
    calls = []

    def prepare():
        assert lock.remotion_render_lock_held()
        calls.append("validate")
        entered.set()
        assert release.wait(10)
        os.environ.update(world.reference)

    gate = runtime.DeferredRemotionValidation(prepare)
    monkeypatch.setattr(runtime, "_deferred_validation", gate)

    def consume():
        callers.wait(timeout=10)
        return runtime.resolve_remotion_runtime_tools(world.project)

    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = [pool.submit(consume) for _ in range(4)]
        try:
            assert entered.wait(10)
            assert calls == ["validate"]
            assert not any(future.done() for future in futures)
        finally:
            release.set()
        for future in futures:
            tools, error = future.result(timeout=10)
            assert error is None and tools.node_executable == world.node
    assert calls == ["validate"] and gate.done
    # A consumer outside host preflight must not strand other render routes.
    assert runtime.remotion_validation_deferred()


def test_first_consumer_already_holding_render_lock(installed_runtime, monkeypatch):
    world = installed_runtime
    monkeypatch.setattr(os, "environ", dict(world.environment))
    calls = []

    def transaction(**kwargs):
        assert remotion_run.remotion_lock.remotion_render_lock_held()
        calls.append(kwargs)
        return world.reference

    monkeypatch.setattr(runtime, "_prepare_remotion_validation_locked", transaction)
    gate = runtime.DeferredRemotionValidation(
        lambda: os.environ.update(runtime.prepare_remotion_validation())
    )
    monkeypatch.setattr(runtime, "_deferred_validation", gate)
    with remotion_run.remotion_lock.remotion_render_lock():
        entry = runtime._validated_runtime(world.project)
    assert entry["node_version"] == "v20.19.4"
    assert len(calls) == 1


def test_failed_deferred_validation_keeps_existing_error_and_never_retries(
    installed_runtime, monkeypatch, tmp_path,
):
    from astrid.sdk import host_bootstrap

    world = installed_runtime
    monkeypatch.setattr(os, "environ", dict(world.environment))
    calls = []

    def refuse(**kwargs):
        calls.append(kwargs)
        raise runtime.RemotionValidationError("partial npm installation")

    monkeypatch.setattr(runtime, "prepare_remotion_validation", refuse)
    gate = runtime.DeferredRemotionValidation(lambda: host_bootstrap._prepare_render_validation(
        tmp_path, os.environ, tmp_path, sys.executable,
    ))
    monkeypatch.setattr(runtime, "_deferred_validation", gate)
    for _ in range(2):
        tools, error = runtime.resolve_remotion_runtime_tools(world.project)
        assert tools is None
        assert error == ("missing or invalid launch validation; explicit owned validation required: "
                         "restart the Astrid Runtime after installing or changing the Remotion packages, then retry")
    assert len(calls) == 1 and gate.done
    assert not runtime.remotion_validation_deferred()


class _ProjectionReached(Exception):
    """Sentinel: the launch transaction got past the projection line."""


def test_transport_projection_sources_pack_custody_from_the_parent(monkeypatch, tmp_path):
    """A staged context that carries the selected pack map still validates.

    RS1.3a reproduction: the launch context owns ``ASTRID_SELECTED_PACK_MAP``
    while the inherited environment does not. The child-process custody gate is
    untouched, but the launch validation's transport projection sources custody
    from the parent rather than from the staged overlay.
    """
    from astrid.core.subprocess_env import SubprocessEnvPolicyError, _PACK_CUSTODY_ENV

    for name in _PACK_CUSTODY_ENV:
        monkeypatch.delenv(name, raising=False)
    staged = {
        "ASTRID_REMOTION_PROJECT_DIR": str(tmp_path),
        "ASTRID_SELECTED_PACK_MAP": '{"rendering": "/packs/rendering"}',
        "ASTRID_VERIFIED_PACK_RELOCATIONS": "[]",
    }

    # The custody gate is unchanged: handing the overlay straight to a child
    # still refuses, because the host never owned that pair.
    with pytest.raises(SubprocessEnvPolicyError, match="parent-owned selected pack custody"):
        build_child_subprocess_env(base=staged, parent=staged)

    assert runtime._transport_projection(staged).keys() & set(_PACK_CUSTODY_ENV) == set()

    # When the host does own the pair, the projection carries the parent value,
    # never the staged overlay's.
    monkeypatch.setenv("ASTRID_SELECTED_PACK_MAP", '{"rendering": "/host/rendering"}')
    monkeypatch.setenv("ASTRID_VERIFIED_PACK_RELOCATIONS", "[]")
    owned = runtime._transport_projection(staged)
    assert owned["ASTRID_SELECTED_PACK_MAP"] == '{"rendering": "/host/rendering"}'


def test_launch_transaction_admits_a_staged_context_that_carries_the_pack_map(
    monkeypatch, tmp_path,
):
    """The projection line no longer refuses a staged selected-pack map."""
    from astrid.core.subprocess_env import _PACK_CUSTODY_ENV

    for name in _PACK_CUSTODY_ENV:
        monkeypatch.delenv(name, raising=False)
    project = tmp_path / "remotion"
    project.mkdir()
    staged = {
        "ASTRID_REMOTION_PROJECT_DIR": str(project),
        "ASTRID_SELECTED_PACK_MAP": '{"rendering": "/packs/rendering"}',
        "ASTRID_VERIFIED_PACK_RELOCATIONS": "[]",
    }
    captured = {}

    def settle_probe(_project, contexts, _python, **_kwargs):
        captured.update(contexts)
        raise _ProjectionReached

    monkeypatch.setattr(runtime, "_settle_registries", settle_probe)
    with pytest.raises(_ProjectionReached):
        runtime._prepare_remotion_validation_locked(
            artifact_directory=tmp_path,
            host_environment={runtime.REMOTION_PROJECT_DIR_ENV: str(project)},
            python_executable=sys.executable,
            launch_id="a" * 32,
            contexts={"host": staged},
        )
    candidates = captured["host"]
    assert staged in candidates
    assert all(name not in candidates[-1] for name in _PACK_CUSTODY_ENV)


def test_launch_context_own_pack_custody_is_projected_not_refused(monkeypatch):
    """A launch context that restates selected pack custody qualifies, not fails.

    build_child_subprocess_env re-derives the parent-owned custody pair from the
    live process and refuses a base or parent that restates it with a different
    value. The launch transaction must strip the pair before projecting, so the
    host-bootstrap context (which carries its own map while the live process has
    none) is qualified through that re-derivation instead of raising
    SubprocessEnvPolicyError and blocking every Remotion launch.
    """
    from astrid.core import subprocess_env

    foreign = {"ASTRID_SELECTED_PACK_MAP": '{"nativeproof":{"root":"/nativeproof"}}',
               "ASTRID_VERIFIED_PACK_RELOCATIONS": "{}"}
    environment = {"HOME": "/launch/home", "PATH": "/usr/bin", **foreign}
    for key in subprocess_env._PACK_CUSTODY_ENV:
        monkeypatch.delenv(key, raising=False)
    # The unmodified call the fix replaced refused this exact context.
    with pytest.raises(subprocess_env.SubprocessEnvPolicyError, match="parent-owned"):
        subprocess_env.build_child_subprocess_env(base=environment, parent=environment)
    projected = runtime._transport_projection(environment)
    # The projection drops the context's own pair; the raw mapping keeps it.
    assert all(key not in projected for key in foreign)
    assert {key: environment[key] for key in foreign} == foreign

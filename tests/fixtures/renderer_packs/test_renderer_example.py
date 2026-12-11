"""Plan 128 CR-6: the documented pack and its real, opt-in browser journey."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
FIXTURES = Path(__file__).parent
GUIDE = "astrid/packs/rendering/docs/references/add-a-renderer.md"
APP_TEST = "src/tools/video-editor/compositions/RendererPack.integration.test.ts"


@pytest.mark.posix_native
def test_browser_credential_is_private_and_never_overwrites(tmp_path, monkeypatch):
    """Exercise the browser credential file without starting a Runtime or host."""
    from contextlib import nullcontext
    from types import SimpleNamespace

    from tests.fixtures.renderer_packs import renderer_example_journey as journey

    daemon = SimpleNamespace(endpoint="http://runtime.invalid", token="stub-owner-token")
    registrations = []

    def register_credential(request, *, timeout):
        assert request.full_url == daemon.endpoint + "/v1/credentials"
        assert request.get_method() == "POST"
        assert request.get_header("Authorization") == "Bearer " + daemon.token
        assert request.get_header("Content-type") == "application/json"
        assert timeout == 30
        registrations.append(json.loads(request.data))
        return nullcontext(SimpleNamespace(status=201))

    monkeypatch.setattr(journey.urllib.request, "urlopen", register_credential)
    target = journey.browser_credential(daemon, tmp_path)
    assert target == tmp_path / "browser-credential.json"
    saved = target.read_bytes()
    credential = json.loads(saved)
    assert credential == {
        "version": 1, "scope": "astrid", "actor_id": "cr6-browser",
        "token": registrations[0]["credential"],
    }
    assert credential["token"]
    assert registrations[0] == {
        "actor_id": credential["actor_id"], "credential": credential["token"],
        "scope": credential["scope"],
    }
    assert target.stat().st_mode & 0o777 == 0o600

    with pytest.raises(FileExistsError):
        journey.browser_credential(daemon, tmp_path)
    assert target.read_bytes() == saved
    assert target.stat().st_mode & 0o777 == 0o600


@pytest.mark.posix_native
def test_stage_source_keeps_locked_remotion_install_inside_project(tmp_path, monkeypatch):
    from astrid.core.rendering._remotion_package import (
        _COMPOSITION_PACKAGE_NAME, _COMPOSITION_PACKAGE_VERSION,
        _REQUIRED_COMPOSITION_EXPORTS, composition_package_problem,
    )
    from tests.fixtures.renderer_packs import renderer_example_journey as journey

    checkout = tmp_path / "checkout"
    example = checkout / "example"
    example.mkdir(parents=True)
    (example / "pack.yaml").write_text("id: hello_renderer\n")
    project = checkout / "remotion"
    modules = project / "node_modules"
    package = modules / _COMPOSITION_PACKAGE_NAME
    (package / "dist").mkdir(parents=True)
    (package / "dist/index.js").write_text("export {};\n")
    (package / "package.json").write_text(json.dumps({
        "name": _COMPOSITION_PACKAGE_NAME,
        "version": _COMPOSITION_PACKAGE_VERSION,
        "exports": {name: "./dist/index.js" for name in _REQUIRED_COMPOSITION_EXPORTS},
    }))
    cli = modules / "@remotion/cli/remotion-cli.js"
    cli.parent.mkdir(parents=True)
    cli.write_text("#!/usr/bin/env node\n")
    cli.chmod(0o755)
    (modules / ".bin").mkdir()
    (modules / ".bin/remotion").symlink_to("../@remotion/cli/remotion-cli.js")
    assert composition_package_problem(project) is None

    monkeypatch.setattr(journey, "ROOT", checkout)
    monkeypatch.setattr(journey, "PACK", example)
    staged = journey.stage_source(tmp_path / "work") / "remotion"
    staged_modules = staged / "node_modules"
    staged_package = staged_modules / _COMPOSITION_PACKAGE_NAME
    staged_cli = staged_modules / "@remotion/cli/remotion-cli.js"

    # Exercise the actual production Composition origin gate, not a stub.
    assert composition_package_problem(staged) is None
    assert not staged_modules.is_symlink()
    assert staged_package.resolve() == staged_package
    assert staged_cli.resolve() == staged_cli
    assert (staged_package / "package.json").read_bytes() == (package / "package.json").read_bytes()
    assert (staged_package / "dist/index.js").read_bytes() == (package / "dist/index.js").read_bytes()
    assert staged_cli.read_bytes() == cli.read_bytes()
    assert staged_cli.stat().st_mode & 0o777 == 0o755
    assert (staged_modules / ".bin/remotion").is_symlink()
    assert (staged_modules / ".bin/remotion").resolve() == staged_cli
    assert (modules / ".bin/remotion").resolve() == cli


@pytest.mark.posix_native
@pytest.mark.parametrize("inherited_schema", [False, True])
def test_environment_binds_staged_schema_after_journey_scrub(tmp_path, monkeypatch, inherited_schema):
    import shutil

    from astrid.core.dev.journey import scrub_child_env
    from astrid.core.rendering._local_schema import (
        READER_INPUTS, SCHEMA_RELATIVE_PATH, verified_schema_path,
    )
    from astrid.core.subprocess_env import build_child_subprocess_env
    from tests.fixtures.renderer_packs import renderer_example_journey as journey

    key = "ASTRID_TIMELINE_SCHEMA_PYTHONPATH"
    source = (tmp_path / "agent").resolve()
    for relative in (SCHEMA_RELATIVE_PATH, Path("runtime.lock.json"), *READER_INPUTS):
        target = source / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / relative, target)

    if inherited_schema:
        monkeypatch.setenv(key, str(ROOT / SCHEMA_RELATIVE_PATH))
    else:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("ASTRID_HOST_EXECUTION_PROFILE", "installed")
    monkeypatch.setenv("ASTRID_NODE_EXECUTABLE", str(tmp_path / "foreign-node"))
    monkeypatch.setenv("ASTRID_REMOTION_VALIDATION_PATH", str(tmp_path / "foreign-validation"))
    original = os.environ.get(key)
    assert key not in scrub_child_env(os.environ)

    env = journey.environment(source, tmp_path)
    expected = source / SCHEMA_RELATIVE_PATH
    assert env[key] == str(expected)
    assert not (source / ".git").exists()
    assert env["ASTRID_HOST_EXECUTION_PROFILE"] == "source"
    assert verified_schema_path(source, env[key]) == expected
    # The real host child projection retains its launch-owned schema setting;
    # the product's separate journey scrub still removes inherited overrides.
    assert build_child_subprocess_env(base=env, parent=env)[key] == str(expected)
    assert key not in scrub_child_env(env)
    assert "ASTRID_NODE_EXECUTABLE" not in env
    assert "ASTRID_REMOTION_VALIDATION_PATH" not in env
    assert os.environ.get(key) == original


def test_staged_render_validation_reports_original_failure(tmp_path, monkeypatch, capsys):
    """Diagnostic unit witness: a refused launch must keep its exception and arguments."""
    from astrid.core.execution import generic_host
    from astrid.core.rendering import remotion_runtime
    from astrid.sdk import host_bootstrap
    from tests.fixtures.renderer_packs import renderer_example_journey as journey

    source = tmp_path / "agent"
    project = source / "remotion"
    project.mkdir(parents=True)
    (project / "package.json").write_text(json.dumps({"engines": {"node": "=20.19.4"}}))
    roots = (source / "astrid/packs/rendering", source / "astrid/packs/hello_renderer")
    matrix = source / "matrix.json"
    matrix.touch()
    env = {
        "ASTRID_HOST_EXECUTION_PROFILE": "source",
        "ASTRID_REMOTION_PROJECT_DIR": str(project),
        "ASTRID_TIMELINE_SCHEMA_PYTHONPATH": str(source / "timeline-config.schema.json"),
        "ASTRID_NODE_EXECUTABLE": "/configured/node",
        "ASTRID_REMOTION_VALIDATION_PATH": "/prior/validation",
        "LD_PRELOAD": "/prior/loader",
        "PRIVATE_SENTINEL": "do-not-log-this-value",
    }
    monkeypatch.setenv("ASTRID_HOST_EXECUTION_PROFILE", "source")
    monkeypatch.setattr(host_bootstrap, "_capability_matrix_path", lambda path: matrix)
    workers = [{"ASTRID_HOST_EXECUTION_PROFILE": "source"}]
    projected = []
    calls = []

    def project_workers(pack_roots, launch_env, capability_matrix, **kwargs):
        projected.append((pack_roots, dict(launch_env), capability_matrix, kwargs))
        return workers

    refusal = RuntimeError("original validation refusal")

    def refuse(**kwargs):
        calls.append(kwargs)
        raise refusal

    monkeypatch.setattr(generic_host, "_launch_worker_probe_environments", project_workers)
    monkeypatch.setattr(remotion_runtime, "prepare_remotion_validation", refuse)
    with pytest.raises(RuntimeError, match="original validation refusal") as exc:
        journey.prepare_staged_render_validation(source, env, tmp_path / "support",
                                                 sys.executable, roots)
    assert exc.value is refusal
    assert len(projected) == len(calls) == 1
    assert projected[0] == (roots, env, matrix, {"remotion_only": True, "dispatch_only": True})
    call = calls[0]
    assert call["artifact_directory"] == tmp_path / "support/remotion-validation"
    assert call["host_environment"] is env
    assert call["python_executable"] == sys.executable
    assert len(call["launch_id"]) == 32
    assert call["contexts"] == {"host": env, "worker": workers}
    assert "ASTRID_REMOTION_VALIDATION_PATH" not in env
    assert "LD_PRELOAD" not in env
    captured = capsys.readouterr()
    assert captured.out == ""
    assert '"execution_profile": "source"' in captured.err
    assert '"ASTRID_TIMELINE_SCHEMA_PYTHONPATH":' in captured.err
    assert '"node_pin": "v20.19.4"' in captured.err
    assert "RuntimeError: original validation refusal" in captured.err
    assert "Traceback (most recent call last):" in captured.err
    assert "do-not-log-this-value" not in captured.err


def test_example_pack_validates():
    from astrid.core.pack.validate import validate_pack

    errors, warnings = validate_pack(FIXTURES / "hello_renderer")
    assert errors == [], errors
    assert warnings == [], warnings


def test_author_guide_references_resolve():
    # The standard gate's globs omit docs/references. Check this actual guide
    # through the same parser as well as running the full gate before/after.
    from scripts.reshape.check_doc_references import (
        check_docs, load_capability_surface, load_cli_tree,
    )

    surface = load_capability_surface()
    findings, _, _ = check_docs({GUIDE: (ROOT / GUIDE).read_text()}, surface,
                                load_cli_tree(surface.pack_ids))
    errors = [item.render() for item in findings if item.level == "error"]
    assert errors == [], errors


@pytest.mark.ffmpeg
@pytest.mark.timeout(180)
def test_example_is_discovered_and_draws_real_alpha_frames(tmp_path):
    result = subprocess.run([sys.executable, str(FIXTURES / "renderer_example_journey.py"),
                             "probe", str(tmp_path / "source-proof")],
                            capture_output=True, text=True, timeout=160, cwd=ROOT)
    assert result.returncode == 0, result.stdout + result.stderr
    proof = json.loads(result.stdout)
    assert proof["source_kind"] == "source"
    assert proof["descriptor"]["renderability"]["preview"] == "rendered"
    assert proof["frames"] == 24 and proof["transparent"] and proof["moving"]


@pytest.mark.integration
@pytest.mark.remotion
@pytest.mark.timeout(300)
def test_example_saved_exported_and_rendered_from_editor():
    """Closing proof: no fake discovery, source map, task or browser response."""
    from tests.helpers.runtime import runtime_checkout

    configured = os.environ.get("CR6_APP_ROOT") or os.environ.get("ASTRID_APP_ROOT")
    assert configured, "Set CR6_APP_ROOT to the App task/128/CR-6 checkout with npm dependencies"
    app = Path(configured).resolve()
    assert (app / APP_TEST).is_file(), f"App CR-6 proof is missing: {app / APP_TEST}"
    env = dict(os.environ, VITEST_LANE="checkout", CR6_AGENT_ROOT=str(ROOT), CR6_AGENT_PYTHON=sys.executable,
               CR6_RUNTIME_ROOT=str(runtime_checkout()))
    completed = subprocess.run([
        str(app / "node_modules/.bin/vitest"), "run", "--config", "config/testing/vitest.config.ts", APP_TEST,
    ], cwd=app, env=env, text=True, capture_output=True, timeout=280)
    assert completed.returncode == 0, completed.stdout + completed.stderr

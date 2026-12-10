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
@pytest.mark.timeout(900)
def test_cr9_joined_cli_clip_copy_and_editor_out_of_date_rerender(tmp_path):
    """CR-9: fresh-process CLI --clip, edit, editor-door lookup and re-render."""
    result = subprocess.run([sys.executable, str(FIXTURES / "renderer_example_journey.py"),
                             "joined", str(tmp_path / "joined-proof")],
                            capture_output=True, text=True, timeout=840, cwd=ROOT)
    assert result.returncode == 0, result.stdout + result.stderr
    proof = json.loads(result.stdout)
    assert proof["clips"] == ["hello-square-1", "world-1", "title-1"]
    assert proof["descriptor"]["renderability"]["preview"] == "rendered"
    assert proof["film"]["frames"] == 24 and proof["film"]["seconds"] > 0
    assert proof["cli"]["reused_second_call"] is True
    assert proof["cli"]["copy_frames"] == 24 and proof["cli"]["seconds"] > 0
    assert proof["lookup"]["current"] is False
    assert proof["lookup"]["task_id"] == proof["cli"]["task_id"]
    assert proof["lookup"]["render_identity"] != proof["cli"]["render_identity"]
    assert proof["rerender"]["current"] is True
    assert proof["rerender"]["task_id"] != proof["cli"]["task_id"]
    assert proof["rerender"]["render_identity"] == proof["lookup"]["render_identity"]
    assert proof["new_revision"] != proof["revision"]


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

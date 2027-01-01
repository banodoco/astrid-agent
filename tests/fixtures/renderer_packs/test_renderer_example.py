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
@pytest.mark.timeout(int(os.environ.get("CR6_PYTEST_TIMEOUT_S", "300")))
def test_example_saved_exported_and_rendered_from_editor():
    """Closing proof: no fake discovery, source map, task or browser response."""
    from tests.helpers.runtime import runtime_checkout

    configured = os.environ.get("CR6_APP_ROOT")
    assert configured, "Set CR6_APP_ROOT to the App task/128/CR-6 checkout with npm dependencies"
    app = Path(configured).resolve()
    assert (app / APP_TEST).is_file(), f"App CR-6 proof is missing: {app / APP_TEST}"
    env = dict(os.environ, VITEST_LANE="checkout", CR6_AGENT_ROOT=str(ROOT), CR6_AGENT_PYTHON=sys.executable,
               CR6_RUNTIME_ROOT=str(runtime_checkout()))
    completed = subprocess.run([
        str(app / "node_modules/.bin/vitest"), "run", "--config", "config/testing/vitest.config.ts", APP_TEST,
    ], cwd=app, env=env, text=True, capture_output=True,
        timeout=int(os.environ.get("CR6_WRAPPER_TIMEOUT_S", "280")))
    assert completed.returncode == 0, completed.stdout + completed.stderr

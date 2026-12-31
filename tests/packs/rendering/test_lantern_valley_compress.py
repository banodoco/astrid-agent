"""build.mjs --compress writes a prepared package that the import validator accepts."""

import json
import subprocess
from pathlib import Path

import pytest

from astrid.sdk.timeline.prepared_scene import parse_prepared_scene

REPO = Path(__file__).resolve().parents[3]
WORLD = REPO / "astrid" / "packs" / "threejs_worlds" / "worlds" / "lantern-valley"


# Default-off ``pack_build_tools`` lane (tests/lanes.py): needs Node plus the world's three/esbuild
# (LANTERN_VALLEY_DEPS=/path/to/node_modules, or node_modules in the world folder). Select it with -m pack_build_tools.
pytestmark = pytest.mark.pack_build_tools


def _build(out: Path, *extra: str) -> dict:
    subprocess.run(
        ["node", "build.mjs", "--src", "src/main.ts", "--duration", "75", "--out", str(out), *extra],
        cwd=WORLD,
        check=True,
        capture_output=True,
        text=True,
    )
    return json.loads(out.read_text(encoding="utf-8"))


def test_compressed_lantern_valley_package_validates(tmp_path):
    plain = tmp_path / "plain.scene.json"
    compressed = tmp_path / "compressed.scene.json"
    _build(plain, "--minify")
    _build(compressed, "--compress")

    plain_html = json.loads(plain.read_text(encoding="utf-8"))["html"]
    package = json.loads(compressed.read_text(encoding="utf-8"))

    assert "DecompressionStream" in package["html"]
    assert len(package["html"].encode("utf-8")) < len(plain_html.encode("utf-8")) / 2
    assert package["manifest"]["duration"] == 75
    # parse_prepared_scene recomputes the UTF-8 digest and size of html against entry metadata.
    parse_prepared_scene(compressed.read_bytes())

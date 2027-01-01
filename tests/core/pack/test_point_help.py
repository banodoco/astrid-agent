"""PK-6 — the published extension-point contract, its guide link and its fixture.

Every test builds one non-video colour pack (``colorpack``) under ``tmp_path``.
The pack publishes ``colorpack.palette`` — a data-only point — and two palette
contributions. It is deliberately independent of Plan 141's EX-11 video/graph
example and of ComfyUI: the point is data-only, its contributions carry no
``entry``, and the only Python it names is a booby trap that records its own
import and then raises. "Reading a contract runs no contributor code" is
observed, not assumed.

The focused command is ``python -m pytest -q tests/core/pack/test_point_help.py``.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from jsonschema import validate as jsonschema_validate

from astrid.core.extensions.model import parse_point
from astrid.core.extensions.point_help import (
    GUIDE_ANCHOR,
    GUIDE_LINK,
    GUIDE_PATH,
    POINT_CONTRACT_VERSION,
    contract_schema,
    describe_point,
    extension_problem_lines,
    render_point_help,
    scaffold_contribution,
    validate_pack_extensions,
    validate_root_extensions,
)
from astrid.core.pack import cli_basic
from astrid.core.pack.cli_inspect import _inspect_point

REPO_ROOT = Path(__file__).resolve().parents[3]

# ------------------------------------------------------------------ fixtures

PACK_YAML = """\
schema_version: 3
id: colorpack
name: Color Pack
version: 0.1.0
pack_api: "1.0"
description: A non-video colour pack that publishes a palette point.
domain: general
stability: experimental
support: project
"""

PALETTE_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["colors"],
    "properties": {
        "colors": {"type": "array", "minItems": 1, "items": {"type": "string", "minLength": 1}},
        "label": {"type": "string", "minLength": 1},
    },
}

PALETTE_POINT = """\
description: A named palette a host renders beside its own output.
version: 2
min_supported: 1
side: client
cardinality: many
effects_allowed: [none, read]
protocol: protocol.py:Palette
schema: palette.schema.json
harness: ../boom.py:check
template: ../../templates/palette.yaml
"""

PALETTE_TEMPLATE = """\
api: 2
summary: A caption palette that keeps captions legible on any background.
example: colorpack.palette caption_palette
effects: none
colors: ["#101010", "#f5f5f5"]
label: caption
"""

CAPTION_PALETTE = """\
api: 2
summary: A caption palette that keeps captions legible on any background.
example: colorpack.palette caption_palette
effects: none
colors: ["#101010", "#f5f5f5"]
label: caption
"""

CHART_PALETTE = """\
api: 2
summary: A categorical palette for charts drawn beside the host output.
example: colorpack.palette chart_palette
effects: read
entry: ../boom.py:run
colors: ["#1f77b4", "#ff7f0e", "#2ca02c"]
label: chart
"""

# Records its own import, then raises: any static path that imported it fails loudly.
BOOM = """\
from pathlib import Path

Path(__file__).with_name("exploded.txt").write_text("imported", encoding="utf-8")
raise RuntimeError("contributor code must never run while a contract is read")


def run(*args, **kwargs):
    raise RuntimeError("unreachable")


def check(*args, **kwargs):
    raise RuntimeError("unreachable")
"""

# The point's protocol file is named by every contract read; it must stay unimported too.
PROTOCOL = """\
from pathlib import Path

Path(__file__).with_name("exploded.txt").write_text("imported", encoding="utf-8")
raise RuntimeError("a point protocol is never imported while a contract is read")


class Palette:
    pass
"""


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


@pytest.fixture()
def colorpack(tmp_path: Path) -> Path:
    """The pinned non-video fixture: one colour pack, one point, two contributions."""
    root = tmp_path / "colorpack"
    _write(root / "pack.yaml", PACK_YAML)
    _write(root / "extensions" / "points" / "palette.yaml", PALETTE_POINT)
    _write(
        root / "extensions" / "points" / "palette.schema.json",
        json.dumps(PALETTE_SCHEMA, indent=2),
    )
    _write(root / "templates" / "palette.yaml", PALETTE_TEMPLATE)
    _write(root / "extensions" / "boom.py", BOOM)
    _write(root / "extensions" / "points" / "protocol.py", PROTOCOL)
    _write(root / "extensions" / "colorpack.palette" / "caption_palette.yaml", CAPTION_PALETTE)
    _write(root / "extensions" / "colorpack.palette" / "chart_palette.yaml", CHART_PALETTE)
    return root


def _point(colorpack: Path):
    return parse_point(colorpack / "extensions" / "points" / "palette.yaml", owner="colorpack")


def _exploded(colorpack: Path) -> list[Path]:
    return [
        colorpack / "extensions" / "exploded.txt",
        colorpack / "extensions" / "points" / "exploded.txt",
    ]


def _resolve_link(source: Path, target: str) -> Path:
    """Resolve one markdown link target relative to the file that carries it."""
    path = target.partition("#")[0]
    return (source.parent / path).resolve()


# ------------------------------------------------------------------ links and schema


def test_contract_links_the_installed_guide_and_validates_against_its_schema(colorpack):
    contract = describe_point(_point(colorpack), pack_root=colorpack)

    jsonschema_validate(contract, contract_schema())
    assert contract["contract_version"] == POINT_CONTRACT_VERSION
    assert contract["id"] == "colorpack.palette"
    assert contract["guide"] == GUIDE_LINK
    assert contract["compatibility"] == {"min_supported": 1, "version": 2, "api": [1, 2]}
    assert contract["effects"] == {"allowed": ["none", "read"], "io_allowed": []}
    assert contract["harness"] == "extensions/boom.py:check"
    assert contract["protocol"] == "extensions/points/protocol.py:Palette"
    assert contract["template"] == "templates/palette.yaml"
    assert contract["fields"] == PALETTE_SCHEMA
    assert contract["commands"]["validate"].endswith("validate . --point colorpack.palette")

    # The guide the contract points at exists and carries the "Start here" table.
    guide = REPO_ROOT / GUIDE_PATH
    assert guide.is_file()
    text = guide.read_text(encoding="utf-8")
    assert f"# {GUIDE_ANCHOR.replace('-', ' ').capitalize()}" in text
    assert "| I want to... | First move | Stop when... |" in text

    # Both author tools link the same guide, and both links resolve in the repo.
    for source in (
        REPO_ROOT / "astrid" / "core" / "resources" / "skills" / "pack-builder" / "SKILL.md",
        REPO_ROOT / "astrid" / "packs" / "_core" / "docs" / "pack-builder" / "SKILL.md",
    ):
        assert GUIDE_LINK in source.read_text(encoding="utf-8"), source
        target = next(t for t in _link_targets(source) if t.endswith(GUIDE_LINK))
        assert _resolve_link(source, target) == guide

    # The rendered help carries the guide and the three commands.
    rendered = render_point_help(contract)
    assert GUIDE_LINK in rendered
    for name in ("scaffold", "inspect", "validate"):
        assert contract["commands"][name] in rendered


def _link_targets(source: Path) -> set[str]:
    """Every markdown link target in one file, without a parser dependency."""
    text = source.read_text(encoding="utf-8")
    targets: set[str] = set()
    rest = text
    while "](" in rest:
        _, _, rest = rest.partition("](")
        target, sep, rest = rest.partition(")")
        if sep:
            targets.add(target.split()[0] if target else target)
    return targets


def test_contract_reports_the_declared_effects_range_and_host_check(colorpack):
    contract = describe_point(_point(colorpack), pack_root=colorpack)

    assert contract["limits"] == {
        "cardinality": "many",
        "one_active": False,
        "effects": ["none", "read"],
    }
    assert contract["compatibility"]["api"] == [1, 2]
    assert contract["harness"] == "extensions/boom.py:check"
    assert contract["protocol"] == "extensions/points/protocol.py:Palette"

    # A point with no template and no example still renders a usable contract.
    bare = describe_point(_point(colorpack), pack_root=colorpack, contributions=())
    assert bare["example"] is None
    assert bare["contributions"] == []
    jsonschema_validate(bare, contract_schema())


def test_inspection_admits_the_contributions_without_running_them(colorpack, capsys):
    assert _inspect_point(
        SimpleNamespace(id="colorpack", root=colorpack), "colorpack.palette", json_output=True,
    ) == 0
    contract = json.loads(capsys.readouterr().out)
    jsonschema_validate(contract, contract_schema())
    assert [row["id"] for row in contract["contributions"]] == [
        "colorpack.caption_palette",
        "colorpack.chart_palette",
    ]
    assert contract["contributions"][1]["status"] == "active"
    assert contract["example"] == "colorpack.palette caption_palette"
    assert not any(path.exists() for path in _exploded(colorpack))


# ------------------------------------------------------------------ generated example


def test_new_scaffolds_a_point_contribution_that_validates(colorpack, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert cli_basic.cmd_new([
        "swatchpal",
        "--point", "colorpack.palette",
        "--key", "palette",
        "--destination", str(tmp_path / "swatchpal"),
    ]) == 0

    generated = tmp_path / "swatchpal"
    manifest = yaml.safe_load((generated / "pack.yaml").read_text(encoding="utf-8"))
    assert manifest["dependencies"]["packs"] == ["colorpack"]

    starter = generated / "extensions" / "colorpack.palette" / "palette.yaml"
    assert starter.is_file()
    # The declared template alone is the starter: it is copied, not regenerated.
    assert starter.read_text(encoding="utf-8") == PALETTE_TEMPLATE

    report = validate_root_extensions(generated)
    assert report["ok"], extension_problem_lines(report)
    assert [row["point"] for row in report["contributions"]] == ["colorpack.palette"]
    assert report["contributions"][0]["effects_declared"] == "none"
    assert not any(path.exists() for path in _exploded(colorpack))


def test_scaffold_generates_a_starter_when_the_point_declares_no_template(colorpack):
    import dataclasses

    point = dataclasses.replace(_point(colorpack), template=None)
    files = scaffold_contribution(point, pack_id="swatchpal", key="palette")

    assert set(files) == {
        "extensions/colorpack.palette/palette.yaml",
        "extensions/colorpack.palette/README.md",
    }
    generated = yaml.safe_load(files["extensions/colorpack.palette/palette.yaml"])
    assert generated["api"] == 2
    assert generated["effects"] == "none"
    assert generated["colors"] == ["example"]
    assert GUIDE_LINK in files["extensions/colorpack.palette/README.md"]


# ------------------------------------------------------------------ refusals


def test_validate_rejects_a_bad_version_with_an_actionable_fix(colorpack):
    _write(
        colorpack / "extensions" / "colorpack.palette" / "caption_palette.yaml",
        CAPTION_PALETTE.replace("api: 2", "api: 7"),
    )
    report = validate_pack_extensions(colorpack)

    assert report["ok"] is False
    problem = report["problems"][0]
    assert problem["point"] == "colorpack.palette"
    assert "api 7" in problem["error"]
    assert "1..2" in problem["error"]
    assert "set api to a supported version (1..2)" == problem["fix"]
    lines = extension_problem_lines(report)
    assert len(lines) == 1 and "fix:" in lines[0]


def test_validate_rejects_a_wrong_owner_with_an_actionable_fix(colorpack, tmp_path):
    rogue = tmp_path / "rogue"
    _write(rogue / "pack.yaml", PACK_YAML.replace("id: colorpack", "id: rogue"))
    _write(
        rogue / "extensions" / "colorpack.palette" / "palette.yaml",
        CAPTION_PALETTE,
    )
    report = validate_pack_extensions(rogue)

    assert report["ok"] is False
    problem = report["problems"][0]
    assert "without a direct dependency on colorpack" in problem["error"]
    assert problem["fix"] == "add 'colorpack' to dependencies.packs in rogue/pack.yaml"

    # Declaring the dependency clears the refusal; the point is found beside the pack.
    _write(
        rogue / "pack.yaml",
        PACK_YAML.replace("id: colorpack", "id: rogue") + "dependencies:\n  packs: [colorpack]\n",
    )
    assert validate_pack_extensions(rogue)["ok"] is True


def test_validate_refuses_an_unknown_point_and_an_unknown_point_filter(colorpack):
    _write(
        colorpack / "extensions" / "colorpack.missing" / "palette.yaml",
        CAPTION_PALETTE,
    )
    report = validate_pack_extensions(colorpack)
    assert report["ok"] is False
    assert "unknown point 'colorpack.missing'" in report["problems"][0]["error"]

    filtered = validate_pack_extensions(colorpack, point="colorpack.nope")
    assert filtered["ok"] is False
    assert "declares no point 'colorpack.nope'" in filtered["problems"][0]["error"]
    assert filtered["problems"][0]["fix"] == "check the point id, or scaffold one with --point"


# ------------------------------------------------------------------ no contributor code


def test_reading_a_contract_and_validating_it_runs_no_contributor_code(colorpack, capsys):
    point = _point(colorpack)
    contract = describe_point(point, pack_root=colorpack)
    render_point_help(contract)
    jsonschema_validate(contract, contract_schema())

    report = validate_pack_extensions(colorpack)
    assert report["ok"] is True
    assert extension_problem_lines(report) == []

    assert _inspect_point(
        SimpleNamespace(id="colorpack", root=colorpack), "colorpack.palette", json_output=False,
    ) == 0
    capsys.readouterr()

    # The booby traps name the point's protocol and harness and one contribution's entry.
    assert point.harness is not None and point.harness.target.endswith("boom.py")
    assert point.protocol is not None and point.protocol.target.endswith("protocol.py")
    assert not any(path.exists() for path in _exploded(colorpack))

"""Focused public timeline-visualization grammar checks for V1-01."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from astrid.packs.timeline.cli import build_parser


@pytest.fixture()
def parser():
    return build_parser(SimpleNamespace())


@pytest.mark.parametrize(
    "argv",
    [
        ["visualize", "main", "--project", "demo"],
        ["visualize", "main", "--project", "demo", "--preset", "scan", "--range", "0..4", "--every", "0.5"],
        [
            "visualize",
            "main",
            "--project",
            "demo",
            "--range",
            "10..20",
            "--every-frames",
            "6",
            "--size",
            "320x180",
        ],
    ],
)
def test_documented_visualize_commands_parse(parser, argv):
    parsed = parser.parse_args(argv)
    assert parsed.handler.__name__ == "_cmd_visualize"


def test_visualize_help_exposes_the_single_page_presets(parser):
    help_text = " ".join(
        parser._subparsers._group_actions[0].choices["visualize"].format_help().split()
    )
    assert "structure" not in help_text
    # --preset names intents (overview/scan/motion/beat/frame/cut/compare/diff), not the removed structural presets
    assert "--preset {overview,scan,motion,beat,frame,cut,compare,diff}" in help_text
    assert "--size" in help_text
    # the paired filmstrip and its render-provenance, input-lane and view-selection flags are retired
    for retired in ("--view", "--mode", "--render-run", "--resolution", "--include-media", "--page-size",
                    "--sample", "--track", "--overlay", "Rendered paired filmstrip"):
        assert retired not in help_text.replace("--render-every", ""), retired


@pytest.mark.parametrize(
    "flag",
    ["--view", "--mode", "--render-run", "--resolution", "--include-media", "--page-size", "--sample",
     "--track", "--overlay", "--include-cuts"],
)
def test_retired_paired_filmstrip_flags_are_not_public_cli_routes(parser, flag):
    visualize = parser._subparsers._group_actions[0].choices["visualize"]
    assert flag not in visualize._option_string_actions
    with pytest.raises(SystemExit):
        parser.parse_args(["visualize", "main", "--project", "demo", flag, "value"])


def test_visualize_help_groups_flags_around_outcomes_with_examples_first(parser):
    visualize = parser._subparsers._group_actions[0].choices["visualize"]
    groups = [g for g in visualize._action_groups if g.title not in ("positional arguments", "options")]
    # not one flat block of forty-plus flags: outcomes carry their own groups
    assert len(groups) >= 3
    assert all(len(g._group_actions) <= 15 for g in visualize._action_groups)
    help_text = " ".join(visualize.format_help().split())
    examples = help_text.split("positional arguments:")[0]
    # the common invocations are shown first: clean frame, review page, render-free plan, compare
    assert "--at" in examples and "--out" in examples and "frames/" in examples
    assert "--range" in examples or "--shot" in examples
    assert "--plan" in examples
    assert "--preset compare" in examples and "--from" in examples
    # --hide alone does not promise a clean frame: its help points at the exported raw frame
    hide = visualize._option_string_actions["--hide"]
    assert "frames/" in hide.help


def test_visualize_help_example_block_keeps_one_example_per_line(parser):
    visualize = parser._subparsers._group_actions[0].choices["visualize"]
    raw = visualize.format_help()
    lines = [line.strip() for line in raw.split("positional arguments:")[0].splitlines()]
    starters = [line for line in lines if "timelines visualize T " in line]
    # clean frame, review page, one shot, render-free look, before/after: one example per line
    assert len(starters) == 5, raw
    assert all(line.count("timelines visualize T ") == 1 for line in starters), raw
    # each example line is an indented line of its own, not a wrapped continuation of a paragraph
    assert all(line.startswith("  ") for line in raw.split("positional arguments:")[0].splitlines()
               if "timelines visualize T " in line), raw
    assert all("timelines visualize T " in line[:45] for line in raw.split("positional arguments:")[0].splitlines()
               if "timelines visualize T " in line), raw
    # option help is still wrapped to the terminal width
    assert max(len(line) for line in raw.splitlines()) <= 100, raw


def test_visualize_default_view_follows_the_window(parser):
    from astrid.packs.timeline.cli import _resolve_view

    def resolved(*argv):
        parsed = parser.parse_args(["visualize", "main", "--project", "demo", *argv])
        _resolve_view(parsed)
        return parsed.view, parsed.preset

    assert resolved() == ("contact", None)
    assert resolved("--range", "5..10") == ("motion", "scan")
    assert resolved("--at", "7.2") == ("motion", "frame")
    assert resolved("--at", "7.2", "--preset", "motion") == ("motion", "motion")
    assert resolved("--cut", "17") == ("motion", "cut")
    # information strips no longer switch to a paired filmstrip: the window decides the page
    assert resolved("--range", "5..10", "--show", "tracks") == ("motion", "scan")
    assert resolved("--preset", "overview") == ("contact", "overview")
    assert resolved("--preset", "diff") == ("diff", "diff")


def test_structural_view_is_not_a_public_cli_route(parser):
    with pytest.raises(SystemExit):
        parser.parse_args(
            ["visualize", "main", "--project", "demo", "--view", "structure"]
        )


@pytest.mark.parametrize("flag", ["--all", "--from-view", "--focus", "--layout", "--filmstrip"])
def test_structural_navigation_flags_are_not_public_cli_routes(parser, flag):
    argv = ["visualize", "main", "--project", "demo", flag]
    if flag in {"--from-view", "--focus", "--layout", "--filmstrip"}:
        argv.append("value")
    with pytest.raises(SystemExit):
        parser.parse_args(argv)


def test_executor_manifest_only_advertises_filmstrip_surface():
    import yaml

    root = Path(__file__).resolve().parents[3]
    pack = yaml.safe_load((root / "astrid/packs/rendering/pack.yaml").read_text(encoding="utf-8"))
    manifest = pack["actions"]["timeline_visualize"]
    input_names = {item["name"] for item in manifest["inputs"]}
    assert not input_names & {"all", "scope", "layout", "filmstrip", "from_view", "focus", "refresh_root"}
    assert manifest["outputs"][0]["path_template"] == "{out}/filmstrip-view"
    assert manifest["outputs"][1]["path_template"] == "{out}/filmstrip-view/manifest.json"

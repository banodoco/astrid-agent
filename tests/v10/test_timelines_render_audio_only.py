"""``astrid timelines render --audio-only``: a Chromium-free lossless audio bounce.

An agent checking an edit can ask for the timeline's mix alone — whole timeline or
one ``--range`` window — as a small lossless file, without launching
Chromium/Remotion (astrid-dev #5332 + #1392). This pins the three declarations
that make that possible: the render verb exposes ``--audio-only``, the rendering
pack's ``render`` action declares the matching input, and the rendering service
statically accepts the lossless ``audio/wav``/``audio/flac`` output profiles
``rendering.ffmpeg`` declares.
"""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

import yaml

from astrid.core.rendering.service import _declares_output_container

ROOT = Path(__file__).resolve().parents[2]
RENDERER_YAML = (
    ROOT / "astrid/packs/rendering/rendering/renderers/ffmpeg/renderer.yaml"
)
PACK_YAML = ROOT / "astrid/packs/rendering/pack.yaml"


class _StubClient:
    """The render parser binds a client name; nothing is executed here."""


def _render_subparser() -> argparse.ArgumentParser:
    from astrid.packs.timeline.cli import build_parser

    parser = build_parser(_StubClient())
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            return action.choices["render"]
    raise AssertionError("timelines parser has no render verb")


def _render_action() -> dict[str, Any]:
    return yaml.safe_load(PACK_YAML.read_text(encoding="utf-8"))["actions"]["render"]


def test_the_render_exposes_an_audio_only_bounce() -> None:
    render = _render_subparser()
    flags = {option for action in render._actions for option in action.option_strings}
    assert "--audio-only" in flags

    parsed = render.parse_args(["--audio-only"])
    assert parsed.audio_only is True
    # Omitted is "not requested", never a silent default.
    assert render.parse_args([]).audio_only in (None, False)

    action = _render_action()
    assert "audio_only" in {row["name"] for row in action["inputs"]}
    assert {
        "input": "audio_only",
        "flag": "--audio-only",
        "optional": True,
    } in action["invocation"]["command"]["input_args"]


def test_the_service_statically_supports_the_declared_audio_containers() -> None:
    profiles = yaml.safe_load(RENDERER_YAML.read_text(encoding="utf-8"))["capabilities"][
        "output_profiles"
    ]
    # The lossless audio containers match the declared MIME profiles.
    assert _declares_output_container(profiles, "wav") is True
    assert _declares_output_container(profiles, "flac") is True
    # The picture profile and the bare-container form still match.
    assert _declares_output_container(profiles, "mp4") is True
    # An undeclared container is still refused.
    assert _declares_output_container(profiles, "mkv") is False

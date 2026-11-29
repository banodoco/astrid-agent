"""The render router asks the FFmpeg backend; it has no clip-type opinion of its own."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from astrid.packs.rendering.actions.render.task_adapter import (
    FFMPEG_SELECTOR,
    REMOTION_SELECTOR,
    remotion_routing_reasons,
)
from astrid.packs.rendering.rendering.renderers.ffmpeg import command
from astrid.packs.rendering.rendering.renderers.ffmpeg.support import structural_reasons
from tests.packs.rendering.test_ffmpeg_sdk_shapes import _sdk_cut_list

TESTS = Path(__file__).resolve().parents[2]


def _selector(config: dict) -> str:
    return REMOTION_SELECTOR if remotion_routing_reasons(config) else FFMPEG_SELECTOR


def test_sdk_built_video_and_audio_timeline_selects_ffmpeg() -> None:
    config = _sdk_cut_list(24, [24, 48, 24], audio=True)
    assert any(c.get("clipType") == "audio" for c in config["clips"])
    assert remotion_routing_reasons(config) == []
    assert _selector(config) == "rendering.ffmpeg"


def test_text_with_entrance_selects_remotion_and_names_the_reason() -> None:
    config = _sdk_cut_list(24, [48], audio=False)
    config["clips"].append({
        "id": "title", "at": 0, "track": "V1", "clipType": "text", "text": "Hello",
        "hold": 1, "entrance": {"type": "fade", "duration": 0.3},
    })
    reasons = remotion_routing_reasons(config)
    assert reasons and "entrance" in reasons[0]
    assert _selector(config) == "rendering.remotion"


def _timelines():
    for path in sorted(TESTS.rglob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            continue
        stack = [data]
        while stack:
            item = stack.pop()
            if isinstance(item, dict):
                if isinstance(item.get("clips"), list) and isinstance(item.get("tracks"), list):
                    yield pytest.param(item, id=str(path.relative_to(TESTS)))
                    continue
                stack.extend(item.values())


FIXTURES = list(_timelines())


def test_fixture_corpus_is_not_empty() -> None:
    assert len(FIXTURES) >= 5


@pytest.mark.parametrize("config", FIXTURES)
def test_router_and_backend_agree(config: dict) -> None:
    """Router says FFmpeg only when the backend's structural check is empty and its builder gate passes."""
    if _selector(config) == FFMPEG_SELECTOR:
        assert structural_reasons(config) == []
        command.validate_ffmpeg_media_timeline(config)
    else:
        assert remotion_routing_reasons(config)


def test_corpus_exercises_both_routes() -> None:
    chosen = {_selector(param.values[0]) for param in FIXTURES}
    assert chosen == {FFMPEG_SELECTOR, REMOTION_SELECTOR}

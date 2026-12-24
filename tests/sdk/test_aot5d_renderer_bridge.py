"""AOT-5d (Plan 130): the read-only renderer bridge.

Focused proof for the R19 renderer-bridge card
(``plans/130-adopt-open-timeline-format/evidence/aot-3.md`` row ``AOT-5d``).
The card wires one *shared evaluation result* — the frozen ``timeline_snapshot``
(its ``config`` and ``registry``) — to the installed renderer paths, and it must
identify an unavailable adapter combination instead of silently downgrading.
This file runs the pinned bridge surfaces against real configs and pins:

* the evaluation snapshot is the **sole admitted input**: a missing, malformed or
  foreign snapshot is a typed ``RenderExportRefused``, never a silent fallback to
  another engine (``_decode_spec``);
* the **caller cannot name the engine**: ``engine``/``backend``/``backend_config``
  and ``project_dir`` in the task params are refused, so renderer selection stays
  server-owned and cannot be downgraded or injected from the task;
* ordinary media timelines select the canonical **FFmpeg** renderer; a timeline
  the FFmpeg structural check rejects selects the server-owned **Remotion**
  runtime with a **named reason**; an element-only refusal stays on FFmpeg (the
  hybrid element pass); and
* an **unavailable adapter combination is identified, not downgraded**: with the
  Remotion runtime unavailable the bridge refuses naming the requirement, and the
  router never silently re-routes a Remotion-requiring timeline to FFmpeg.

No product behaviour is changed here.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Mapping

import pytest

from astrid.core.rendering import remotion_runtime
from astrid.core.rendering.contracts import FFMPEG_RENDERER_ID, REMOTION_RENDERER_ID
from astrid.core.rendering.remotion_runtime import RemotionRuntimeStatus
from astrid.packs.rendering.actions.render import task_adapter
from astrid.core.rendering.routing import (
    choose_renderer,
    element_pass_reasons,
    remotion_routing_reasons,
)
from astrid.packs.rendering.actions.render.task_adapter import (
    FFMPEG_SELECTOR,
    REMOTION_SELECTOR,
    RenderExportRefused,
    RenderExportTaskAdapter,
    _decode_spec,
)
from tests.packs.rendering.test_ffmpeg_sdk_shapes import _sdk_cut_list


def _task(spec: Any) -> Any:
    return SimpleNamespace(spec=spec)


def _media_config() -> dict[str, Any]:
    """An ordinary Sdk-built video+audio timeline: rendered by the FFmpeg renderer."""
    return _sdk_cut_list(30, [30, 60], audio=True)


def _remotion_config() -> dict[str, Any]:
    """A media timeline plus a text clip with an entrance: rejected by FFmpeg for the whole timeline."""
    config = _sdk_cut_list(30, [60], audio=False)
    config["clips"].append({
        "id": "title",
        "at": 0,
        "track": "V1",
        "clipType": "text",
        "text": "Hello",
        "hold": 1,
        "entrance": {"type": "fade", "duration": 0.3},
    })
    return config


def _spec(config: Mapping[str, Any], *, params: Mapping[str, Any] | None = None) -> dict[str, Any]:
    return {
        "family": "render_export",
        "project_slug": "bridge-proof",
        "timeline_snapshot": {"config": config, "registry": {"assets": {}}},
        "params": {} if params is None else dict(params),
    }


def _run(config: Mapping[str, Any], tmp_path, *, params: Mapping[str, Any] | None = None):
    return RenderExportTaskAdapter().execute(
        task=_task(_spec(config, params=params)), staging_dir=tmp_path
    )


def test_the_evaluation_snapshot_is_the_sole_admitted_input() -> None:
    media = _media_config()
    cases = [
        (_task("not-a-mapping"), "task spec must be an object"),
        (_task({**_spec(media), "family": "render_export_other"}), "family is incompatible"),
        (_task({k: v for k, v in _spec(media).items() if k != "timeline_snapshot"}),
         "missing its timeline snapshot"),
        (_task({**_spec(media), "timeline_snapshot": {"config": [], "registry": {"assets": {}}}}),
         "snapshot config is invalid"),
        (_task({**_spec(media), "timeline_snapshot": {"config": media, "registry": {}}}),
         "snapshot registry is invalid"),
        (_task({**_spec(media), "params": []}), "task params must be an object"),
        (_task({**_spec(media), "project_slug": "   "}), "project_slug must be a non-empty string"),
    ]
    for task, message in cases:
        with pytest.raises(RenderExportRefused, match=message):
            _decode_spec(task)

    slug, config, registry, params = _decode_spec(_task(_spec(media)))
    assert slug == "bridge-proof"
    assert config == media
    assert registry == {"assets": {}}
    assert params == {}


@pytest.mark.parametrize("param", sorted(task_adapter._FORBIDDEN_CALLER_PARAMS))
def test_the_caller_cannot_name_the_engine(param: str, tmp_path) -> None:
    """The server owns renderer selection; a task cannot pick or inject a backend."""
    with pytest.raises(RenderExportRefused) as excinfo:
        _run(_media_config(), tmp_path, params={param: "caller-choice"})
    message = str(excinfo.value)
    assert "server-owned parameter(s) are not accepted" in message
    assert param in message


def test_a_media_timeline_selects_the_canonical_ffmpeg_renderer() -> None:
    config = _media_config()
    assert remotion_routing_reasons(config) == []
    assert choose_renderer(config, remotion_ok=True) == (FFMPEG_SELECTOR, None)
    # Selectors are the shared renderer ids, not a private spelling.
    assert FFMPEG_SELECTOR == FFMPEG_RENDERER_ID


def test_a_whole_timeline_needing_remotion_routes_with_a_named_reason() -> None:
    config = _remotion_config()
    reasons = remotion_routing_reasons(config)
    assert reasons
    # Not an element-only refusal: the whole timeline must move to Remotion.
    assert element_pass_reasons(config)
    selector, reason = choose_renderer(config, remotion_ok=True)
    assert selector == REMOTION_SELECTOR == REMOTION_RENDERER_ID
    assert reason == reasons[0]


def test_an_unavailable_remotion_runtime_is_identified_not_downgraded(monkeypatch, tmp_path) -> None:
    config = _remotion_config()

    def _unavailable(**_kwargs: Any) -> RemotionRuntimeStatus:
        return RemotionRuntimeStatus(
            available=False, project_dir=None, reason="no server-owned Remotion project"
        )

    monkeypatch.setattr(remotion_runtime, "remotion_runtime_status", _unavailable)

    with pytest.raises(RenderExportRefused) as excinfo:
        _run(config, tmp_path)
    message = str(excinfo.value)
    assert "server-owned Remotion runtime unavailable" in message
    assert "no server-owned Remotion project" in message
    assert "requires Remotion because" in message
    # The router itself never silently downgrades a Remotion-requiring timeline:
    # with Remotion unavailable it still returns FFmpeg so the backend fails with
    # its own named reasons instead of producing different output.
    assert choose_renderer(config, remotion_ok=False) == (FFMPEG_SELECTOR, None)

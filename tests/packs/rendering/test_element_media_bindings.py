"""Element clips reach project media only through ``params.mediaBindings``.

The render worker resolves each binding through the timeline asset registry and
injects ``__astridMedia`` ({src, kind, duration?} per slot), the shape the
Astrid Video pack's ``shared/media.ts::mediaFor`` reads.
"""
from __future__ import annotations

import copy

import pytest

from astrid.core.element.registry import ElementRegistry
from astrid.core.element.schema import ElementDefinition
from astrid.packs.rendering.actions.timeline_visualize.composed_frame import frame_cache_key
from astrid.packs.rendering.rendering.renderers.remotion import run as remotion

DIGEST_A = "a" * 64
DIGEST_B = "b" * 64


def _asset(digest=DIGEST_A, **extra):
    return {"file": f"http://127.0.0.1:9/{digest[:8]}.mp4", "type": "video/mp4", "duration": 7.5,
            "media_id": digest, "content_sha256": digest, **extra}


def _registry(**assets):
    return {"assets": assets}


def _stage(tmp_path, monkeypatch, clip, registry):
    root = tmp_path / "element"
    root.mkdir(exist_ok=True)
    element = ElementDefinition(
        id="continuous-sequence", kind="effects", root=root, source="pack:astrid_video", editable=False,
        priority=1, component=root / "component.tsx", schema={}, defaults={},
        metadata={"pack_id": "astrid_video"}, assets=())
    monkeypatch.setattr(remotion, "load_default_registry", lambda **_: ElementRegistry([element]))
    timeline = {"clips": [clip]}
    summary = remotion._stage_effect_assets_for_timeline(
        timeline, project_dir=tmp_path / "project", theme_path=None, render_hash="gen", asset_registry=registry)
    return timeline["clips"][0], summary


def _clip(bindings, **params):
    return {"id": "scene-1", "clipType": "continuous-sequence",
            "elementRef": {"packId": "astrid_video", "kind": "effect", "id": "continuous-sequence"},
            "params": {"mediaBindings": bindings, **params}}


def test_bindings_become_astrid_media(tmp_path, monkeypatch):
    registry = _registry(
        panel=_asset(),
        still={"file": "http://127.0.0.1:9/s.png", "type": "image/png", "media_id": DIGEST_B})
    clip, summary = _stage(tmp_path, monkeypatch, _clip({"videoPanel": "panel", "logo": "still"}), registry)
    assert clip["params"]["__astridMedia"] == {
        "videoPanel": {"src": "http://127.0.0.1:9/aaaaaaaa.mp4", "kind": "video", "duration": 7.5},
        "logo": {"src": "http://127.0.0.1:9/s.png", "kind": "image"},
    }
    assert clip["params"]["mediaBindings"] == {"videoPanel": "panel", "logo": "still"}
    assert summary["media_bindings"] == [
        {"clip_id": "scene-1", "binding": "logo", "asset": "still", "digest": DIGEST_B},
        {"clip_id": "scene-1", "binding": "videoPanel", "asset": "panel", "digest": DIGEST_A},
    ]


@pytest.mark.parametrize("registry,message", [
    (_registry(), "scene-1.*videoPanel.*missing asset 'panel'"),
    (_registry(panel={"file": "/etc/passwd", "type": "video/mp4", "duration": 3}),
     "scene-1.*videoPanel.*unmanaged asset 'panel'"),
    (_registry(panel=_asset(duration=None)), "videoPanel.*without a verified duration"),
    (_registry(panel=_asset(type="audio/wav")), "videoPanel.*only image or video"),
    (_registry(panel={k: v for k, v in _asset().items() if k != "file"}), "videoPanel.*not materialized"),
])
def test_unresolvable_bindings_are_refused(tmp_path, monkeypatch, registry, message):
    with pytest.raises(ValueError, match=message):
        _stage(tmp_path, monkeypatch, _clip({"videoPanel": "panel"}), registry)


def test_bindings_take_registry_keys_only_and_media_is_host_owned(tmp_path, monkeypatch):
    registry = _registry(panel=_asset())
    with pytest.raises(ValueError, match="invalid slot name"):
        _stage(tmp_path, monkeypatch, _clip({"../x": "panel"}), registry)
    with pytest.raises(ValueError, match="missing asset '/tmp/a.mp4'"):
        _stage(tmp_path, monkeypatch, _clip({"videoPanel": "/tmp/a.mp4"}), registry)
    with pytest.raises(ValueError, match="host-owned"):
        _stage(tmp_path, monkeypatch, _clip({"videoPanel": "panel"}, __astridMedia={"videoPanel": {"src": "x"}}), registry)


def test_clip_without_bindings_is_untouched(tmp_path, monkeypatch):
    clip, summary = _stage(tmp_path, monkeypatch, {**_clip({}), "params": {"theme": "day"}}, _registry())
    assert "__astridMedia" not in clip["params"] and "media_bindings" not in summary


def test_frame_cache_key_follows_bound_asset_digest():
    def snapshot(digest):
        return {"timeline_id": "t", "clips": [],
                "registry": _registry(panel=_asset(digest))}
    first = frame_cache_key(snapshot(DIGEST_A), 3, [32, 18])
    assert frame_cache_key(snapshot(DIGEST_A), 3, [32, 18]) == first
    assert frame_cache_key(snapshot(DIGEST_B), 3, [32, 18]) != first

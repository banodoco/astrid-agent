"""CR-10: every clip window goes through one internal runner interface.

A runner is bound once from the resolved claim.  It answers capability,
requirement and support queries without launching; its prepared window supplies
the cache identity, verification, rendering and cleanup.  These witnesses drive
a fourth runner family, registered with a plain id, through routing and assembly.
"""

from __future__ import annotations

import json
import shutil
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from astrid.core.rendering.contracts import SCHEMA_VERSION, RenderRequest
from astrid.core.rendering.registry import ClipRendererClaim
from astrid.core.rendering.routing import choose_renderer, remotion_requirements
from astrid.packs.rendering.rendering.renderers import clip_runner
from astrid.packs.rendering.rendering.renderers.ffmpeg import elements
from tests.packs.rendering.test_python_element_adapter import (  # noqa: F401 - shared fixtures
    _clip as _python_clip,
    _request as _python_request,
    _timeline as _python_timeline,
    pack,
    workspace,
)

WITNESS = "witness"
CLIP_TYPE = "witness-card"
FPS = 10


class WitnessWindow:
    """The fourth runner's prepared window: cache identity, verification, rendering."""

    def __init__(self, runner: WitnessRunner, window: clip_runner.ClipWindow, cache_identity: str) -> None:
        self._runner = runner
        self._window = window
        self.cache_identity = cache_identity

    def verify(self) -> None:
        self._runner.verify()

    def render(self, workspace: Path) -> Path:
        return self._runner.render(self._window, workspace)


class WitnessRunner(clip_runner.ClipRunner):
    """A fourth runner family, registered with the plain id ``witness``."""

    id = WITNESS

    def __init__(self) -> None:
        self.digest = "witness-v1"
        self.capabilities = frozenset()
        self.requirements = frozenset()
        self.refusals: list[str] = []
        self.renders: list[str] = []
        self.verified = 0
        self.cleaned = 0
        self.fail: str | None = None

    def support_reasons(self, timeline: Any) -> list[str]:
        return list(self.refusals)

    def verify(self) -> None:
        self.verified += 1

    @contextmanager
    def prepare(self, window: clip_runner.ClipWindow):
        try:
            yield WitnessWindow(self, window, self.digest)
        finally:
            self.cleaned += 1

    def render(self, window: clip_runner.ClipWindow, workspace: Path) -> Path:
        self.renders.append(window.window.track)
        if self.fail is not None:
            raise RuntimeError(self.fail)
        workspace.mkdir(parents=True, exist_ok=True)
        produced = workspace / "witness-window.mov"
        produced.write_bytes(b"witness")
        return produced


class _WitnessLookup(elements._ElementLookup):
    """The render registry that holds the fourth runner's claim and its element."""

    def __init__(self, theme_path: Path | None = None, *, registry: Any = None) -> None:
        super().__init__(theme_path, registry=registry)
        self.renderers.claim(ClipRendererClaim(WITNESS, WITNESS))

    def find(self, clip: dict) -> tuple[Any, str]:
        return SimpleNamespace(id=CLIP_TYPE, root=Path("/witness"), runtime={"adapter": WITNESS}), CLIP_TYPE


@pytest.fixture
def witness(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> WitnessRunner:
    runner = WitnessRunner()
    clip_runner.register(runner)
    monkeypatch.setattr(elements, "_ElementLookup", _WitnessLookup)
    monkeypatch.setattr(elements, "cache_root", lambda: tmp_path / "cache")
    monkeypatch.setattr(
        elements, "_element_digests",
        lambda clips, theme_path, registry=None: {CLIP_TYPE: "witness-source"},
    )
    return runner


def _clip(clip_id: str = "w", at: float = 1, hold: float = 1, **extra: Any) -> dict:
    return {"id": clip_id, "track": "titles", "clipType": CLIP_TYPE, "at": at, "hold": hold, **extra}


def _timeline(*clips: dict) -> dict:
    return {
        "theme_overrides": {"visual": {"canvas": {"width": 160, "height": 90, "fps": FPS}}},
        "tracks": [{"id": "titles", "kind": "visual", "label": "Titles"}],
        "clips": list(clips),
    }


def _resolve(workspace: Path, timeline: dict) -> tuple[RenderRequest, list[dict]]:
    workspace.mkdir(parents=True, exist_ok=True)
    (workspace / "timeline.json").write_text(json.dumps(timeline))
    (workspace / "assets.json").write_text(json.dumps({"assets": {}}))
    request = RenderRequest(
        schema_version=SCHEMA_VERSION, timeline_path=str(workspace / "timeline.json"),
        assets_registry_path=str(workspace / "assets.json"), output_name="out.mp4",
    )
    return elements.resolve_element_clips(
        request, workspace=workspace, timeline_data=timeline, assets={"assets": {}}, config={},
    )


# -- binding and attribution --------------------------------------------------


def test_the_fourth_runner_is_registered_and_bound_by_its_plain_id(witness: WitnessRunner) -> None:
    claim = elements.renderer_for(_clip(), lookup=elements._ElementLookup(None))

    assert WITNESS in clip_runner.families()
    assert (claim.id, claim.runner) == (WITNESS, WITNESS)
    assert clip_runner.bind(claim) is witness


# -- capabilities and runtime requirements, without a launch ------------------


def test_supported_film_is_routed_without_launching_the_runner(witness: WitnessRunner) -> None:
    assert choose_renderer(_timeline(_clip()), remotion_ok=True) == ("rendering.ffmpeg", None)
    assert witness.renders == [] and witness.verified == 0


def test_runner_support_reasons_refuse_the_film(witness: WitnessRunner) -> None:
    witness.refusals = ["the witness runner refuses this film"]

    with pytest.raises(ValueError, match="the witness runner refuses this film"):
        choose_renderer(_timeline(_clip()), remotion_ok=True)
    assert witness.renders == []


def test_a_family_without_whole_film_cannot_be_drawn_by_remotion(witness: WitnessRunner) -> None:
    refused = _timeline({**_clip(), "transition": {"type": "fade", "duration": 0.5}})

    with pytest.raises(ValueError, match="Clip 'w' uses 'witness', which whole-film Remotion cannot draw"):
        choose_renderer(refused, remotion_ok=True)
    assert witness.renders == []


def test_runtime_requirements_come_from_the_bound_runner(witness: WitnessRunner) -> None:
    timeline = _timeline(_clip())
    assert remotion_requirements(timeline, "rendering.ffmpeg") == []

    witness.requirements = frozenset({clip_runner.CAPTURE_RUNTIME})
    assert remotion_requirements(timeline, "rendering.ffmpeg") == [
        "Clip 'w' ('witness-card') uses 'witness' and needs the Remotion capture runtime"
    ]
    assert witness.renders == []


# -- one render across a miss and a verified hit ------------------------------


def test_one_render_across_a_miss_then_a_verified_hit(witness: WitnessRunner, tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    timeline = _timeline(_clip())

    _first, first = _resolve(workspace, timeline)
    resolved, second = _resolve(workspace, timeline)

    assert [record["cache_hit"] for record in first] == [False]
    assert [record["cache_hit"] for record in second] == [True]
    assert first[0]["cache_key"] == second[0]["cache_key"]
    assert len(witness.renders) == 1
    # The verified hit re-checks the admitted window instead of rendering it.
    assert witness.verified == 2
    cached = Path(json.loads(Path(resolved.assets_registry_path).read_text())
                  ["assets"]["astrid-element-window-0"]["file"])
    assert cached.read_bytes() == b"witness"


def test_a_source_change_invalidates_the_window(witness: WitnessRunner, tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    timeline = _timeline(_clip())

    _first, first = _resolve(workspace, timeline)
    witness.digest = "witness-v2"
    _second, second = _resolve(workspace, timeline)

    assert second[0]["cache_hit"] is False
    assert second[0]["cache_key"] != first[0]["cache_key"]
    assert len(witness.renders) == 2


# -- cleanup ------------------------------------------------------------------


def test_a_failed_window_cleans_up_and_caches_nothing(witness: WitnessRunner, tmp_path: Path) -> None:
    witness.fail = "witness render failed"

    with pytest.raises(RuntimeError, match="witness render failed"):
        _resolve(tmp_path / "ws", _timeline(_clip()))

    assert witness.cleaned == 1
    assert not list((tmp_path / "cache").glob("*.mov"))


# -- the Python-only case still needs no Remotion -----------------------------


def test_python_only_window_needs_no_remotion(
    pack, workspace, monkeypatch: pytest.MonkeyPatch,  # noqa: F811 - shared fixtures
) -> None:
    def refused(*args: Any, **kwargs: Any):
        raise AssertionError("Remotion must not be consulted for a Python-only window")

    monkeypatch.setattr(elements, "_render_with_remotion", refused)
    monkeypatch.setattr(elements, "renderer_digest", refused)
    timeline = _python_timeline(_python_clip("square", 1))

    _resolved, records = elements.resolve_element_clips(
        _python_request(workspace, timeline, assets={"assets": {}}), workspace=workspace,
        timeline_data=timeline, assets={"assets": {}}, config={},
    )

    assert [record["cache_hit"] for record in records] == [False]
    assert clip_runner.bind(elements._ElementLookup(None).renderers.resolve("python")).id == "pack"


# -- pack code changed after admission is still refused -----------------------


class _DeclaredLookup:
    """The lookup a prepared pack window sees: its one already resolved definition."""

    def __init__(self, definition: Any) -> None:
        self.definition = definition

    def find(self, clip: dict) -> tuple[Any, str]:
        return self.definition, str(clip.get("clipType"))


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg unavailable")
def test_a_pack_window_refuses_source_changed_after_admission(pack, workspace) -> None:  # noqa: F811
    from astrid.packs.rendering.rendering.renderers.ffmpeg import python_adapter
    from tests.packs.rendering.test_python_element_adapter import _declare_renderer, _direct_definition

    entry, _descriptor = _declare_renderer(pack, "witness-changed")
    definition = _direct_definition(pack)
    clip = _python_clip("changed", 0, track="video")
    timeline = {"theme_overrides": {"visual": {"canvas": {"width": 160, "height": 90, "fps": FPS}}},
                "tracks": [{"id": "video", "kind": "visual", "label": "Video"}], "clips": [clip]}
    window = clip_runner.ClipWindow(
        request=_python_request(workspace, timeline, assets={"assets": {}}),
        sub_timeline=timeline, workspace=workspace / "witness-window", config={},
        claim=ClipRendererClaim("py_fixture.witness-changed", "pack", pack),
        window=SimpleNamespace(track="video", clips=(clip,), adapter="py_fixture.witness-changed"),
        lookup=_DeclaredLookup(definition),
        assets={"assets": {}}, assets_dir=workspace, project_dir=Path(), composition_id="TimelineComposition",
    )

    with clip_runner.PackRunner().prepare(window) as prepared:
        entry.write_text(entry.read_text() + "\n# mutation after admission\n")
        with pytest.raises(python_adapter.PythonAdapterError, match="admitted capability source digest changed"):
            prepared.verify()

    assert not (workspace / "witness-window").exists()

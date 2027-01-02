"""One internal runner interface for every clip renderer family.

A *runner* is the internal binding of one resolved clip renderer claim.  Clip
routing asks its runner for capabilities and runtime requirements; nothing is
launched to answer.  Clip assembly asks its runner to prepare one window, whose
prepared form supplies the cache identity, verification, rendering and cleanup.

The three built-in families are the whole-film Remotion renderer, the
FFmpeg-assembled three.js world capture, and the qualified pack renderers whose
windows run admitted pack code.  A new family is one more binding registered
here with a plain id, never another branch in clip routing or assembly.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Iterator, Mapping
from contextlib import AbstractContextManager, contextmanager, nullcontext
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from astrid.core.rendering.contracts import RenderRequest
from astrid.core.rendering.registry import ClipRendererClaim, RendererRegistryError

# A capability is something the runner can draw on its own.
# ``WHOLE_FILM``: the runner draws a complete film, so FFmpeg need not assemble
# it and a film made only of such clips never needs the element pass.
WHOLE_FILM = "whole_film"
# A runtime requirement is something the runner needs in order to run.
# ``CAPTURE_RUNTIME``: its windows are captured with the server-owned browser
# (Remotion) capture runtime, so a film containing them must have it available.
CAPTURE_RUNTIME = "capture_runtime"


@runtime_checkable
class PreparedWindow(Protocol):
    """One prepared clip window: cache identity, verification, rendering and cleanup.

    ``cache_identity`` is the renderer contribution to the window's cache key,
    ``verify`` re-checks the evidence the identity was derived from, ``render``
    produces the intermediate, and leaving the runner's ``prepare`` context
    manager is the cleanup.
    """

    cache_identity: str

    def verify(self) -> None: ...

    def render(self, workspace: Path) -> Path: ...


@dataclass(frozen=True)
class ClipWindow:
    """One clip window, bound to the runner of its already resolved claim."""

    request: RenderRequest
    sub_timeline: Mapping[str, Any]
    workspace: Path
    config: Mapping[str, Any]
    claim: ClipRendererClaim
    window: Any
    lookup: Any
    assets: Mapping[str, Any]
    assets_dir: Path
    project_dir: Path
    composition_id: str
    digests: dict[str, str] = field(default_factory=dict)
    # Caller-supplied override of the bound runner's window renderer.
    render_window: Callable[..., Path] | None = None


def _cache_identity(window: ClipWindow, family: str, compute: Callable[[], str]) -> str:
    """The family's renderer digest, computed at most once per assembly run."""

    if family not in window.digests:
        window.digests[family] = compute()
    return window.digests[family]


class ClipRunner:
    """A bound renderer family: capabilities, runtime requirements, window preparation."""

    id: str = ""
    capabilities: frozenset[str] = frozenset()
    requirements: frozenset[str] = frozenset()

    def support_reasons(self, timeline: Mapping[str, Any]) -> list[str]:
        """Why this runner refuses ``timeline``; empty when it can draw it."""

        return []

    def prepare(self, window: ClipWindow) -> AbstractContextManager[PreparedWindow]:
        """Prepare one window without launching it until ``render`` is called."""

        raise NotImplementedError


@dataclass
class _CapturedWindow:
    """A window a capture backend draws from its own sub-timeline."""

    cache_identity: str
    capture: Callable[[Path], Path]

    def verify(self) -> None:
        return None

    def render(self, workspace: Path) -> Path:
        return self.capture(workspace)


class RemotionRunner(ClipRunner):
    """Whole-film Remotion; its element windows render through the Remotion backend."""

    id = "remotion"
    capabilities = frozenset({WHOLE_FILM})
    requirements = frozenset({CAPTURE_RUNTIME})

    def prepare(self, window: ClipWindow) -> AbstractContextManager[PreparedWindow]:
        from astrid.packs.rendering.rendering.renderers.ffmpeg import elements

        def capture(workspace: Path) -> Path:
            backend = window.render_window or elements._render_with_remotion
            return backend(window.request, window.sub_timeline, workspace=workspace, config=window.config)

        return nullcontext(_CapturedWindow(
            _cache_identity(
                window, self.id,
                lambda: elements.renderer_digest(window.project_dir, window.composition_id),
            ),
            capture,
        ))


class ThreeJsRunner(ClipRunner):
    """The three.js world capture its declaring pack selects; FFmpeg assembles its alpha windows."""

    id = "threejs"
    requirements = frozenset({CAPTURE_RUNTIME})

    def support_reasons(self, timeline: Mapping[str, Any]) -> list[str]:
        from astrid.packs.rendering.rendering.renderers.threejs import element as threejs

        return threejs.support_reasons(timeline)

    def prepare(self, window: ClipWindow) -> AbstractContextManager[PreparedWindow]:
        from astrid.packs.rendering.rendering.renderers.threejs import element as threejs

        # Withdrawn capture is refused here too, before any cache identity or capture.
        owners = []
        for clip in window.window.clips:
            window.lookup.world_claim(clip)
            owners.append(window.lookup.world_owner(clip))

        def capture(workspace: Path) -> Path:
            backend = window.render_window or threejs.render_window
            return backend(window.request, window.sub_timeline, workspace=workspace, config=window.config)

        return nullcontext(
            _CapturedWindow(
                _cache_identity(window, self.id, lambda: threejs.cache_identity(owners[0])), capture,
            )
        )


class PackRunner(ClipRunner):
    """Qualified pack renderers: their admitted window supplies everything."""

    id = "pack"

    @contextmanager
    def prepare(self, window: ClipWindow) -> Iterator[PreparedWindow]:
        from astrid.packs.rendering.rendering.renderers.ffmpeg import python_adapter

        definitions = [window.lookup.find(clip)[0] for clip in window.window.clips]
        with python_adapter.prepare_window(
            window.sub_timeline, elements=definitions, assets=window.assets, assets_dir=window.assets_dir,
        ) as prepared:
            identity = hashlib.sha256(json.dumps([
                window.window.adapter,
                _cache_identity(window, self.id, python_adapter.renderer_digest),
                prepared.identity,
            ], sort_keys=True).encode()).hexdigest()
            yield _PackWindow(window, prepared, definitions, identity)


@dataclass
class _PackWindow:
    """A pack window: the admitted source supplies identity, verification and rendering."""

    binding: ClipWindow
    prepared: Any
    definitions: list[Any]
    cache_identity: str

    def verify(self) -> None:
        self.prepared.verify()

    def render(self, workspace: Path) -> Path:
        from astrid.packs.rendering.rendering.renderers.ffmpeg import elements

        return elements._render_with_python(
            self.binding.request, self.binding.sub_timeline, workspace=workspace,
            config=self.binding.config, elements=self.definitions, assets=self.binding.assets,
            assets_dir=self.binding.assets_dir, prepared=self.prepared,
        )


_RUNNERS: dict[str, ClipRunner] = {}


def register(runner: ClipRunner) -> ClipRunner:
    """Bind ``runner`` as the implementation of its plain runner family id."""

    _RUNNERS[runner.id] = runner
    return runner


def bind(claim: ClipRendererClaim) -> ClipRunner:
    """The runner bound to ``claim``; nothing launches until its window renders."""

    try:
        return _RUNNERS[claim.runner]
    except KeyError:
        raise RendererRegistryError(
            f"clip {claim.id!r} names runner family {claim.runner!r}, which no runner implements"
        ) from None


def families() -> tuple[str, ...]:
    """The plain ids of every bound runner family."""

    return tuple(sorted(_RUNNERS))


register(RemotionRunner())
register(ThreeJsRunner())
register(PackRunner())

__all__ = [
    "CAPTURE_RUNTIME",
    "WHOLE_FILM",
    "ClipRunner",
    "ClipWindow",
    "PackRunner",
    "PreparedWindow",
    "RemotionRunner",
    "ThreeJsRunner",
    "bind",
    "families",
    "register",
]

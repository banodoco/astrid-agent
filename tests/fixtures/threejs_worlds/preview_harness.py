"""Preview harness: slice a control project to the preview window and report the
camera, trim and frame times TH-2 to TH-5 compare before and after extraction,
then execute TH-1's delivery through the clip adapter and record what it did.

Run it directly to print the comparison, the delivery reference and the adapter
trace::

    python -m tests.fixtures.threejs_worlds.preview_harness report
    python -m tests.fixtures.threejs_worlds.preview_harness trace WORK

``report`` never renders: it uses the same ``threejs._window_timeline`` the
focused proof pins, so it needs no Node, Remotion or FFmpeg.  ``trace``
executes the real adapter — its own clip selection, window identity, window
cache, element pass and copy encode — inside a disposable installation of this
checkout, so the admitted ``hello_renderer`` pack is a genuine source pack and
nothing about the delivery is a planner boolean or a mocked dimension.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import shutil
import subprocess
import sys
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from astrid.core.rendering.contracts import FrameWindow, RenderRequest
from astrid.packs.rendering.rendering.renderers.threejs import run as threejs

from tests.fixtures.threejs_worlds import controls

QUALITIES = ("full", "preview")


def _request(window: FrameWindow) -> RenderRequest:
    return RenderRequest.from_dict(
        {
            "schema_version": 1,
            "timeline_path": "preview.json",
            "assets_registry_path": None,
            "output_name": "preview.mp4",
            "window": window.to_dict(),
        }
    )


def preview(
    project: Mapping[str, Any],
    *,
    window: FrameWindow | None = None,
    theme: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """The preview's camera, trim and frame times, without rendering."""
    window = window or controls.preview_window()
    sliced = threejs._window_timeline(dict(project), _request(window), theme=theme)
    return {
        "camera": {
            "start_frame": window.start_frame,
            "end_frame": window.end_frame,
            "fps": window.fps_rational[0],
        },
        "canvas": list(threejs._canvas(project, theme=theme)),
        "clips": [
            {
                "id": clip["id"],
                "at": clip["at"],
                "from": clip.get("from"),
                "to": clip.get("to"),
                "hold": clip.get("hold"),
                "speed": clip.get("speed", 1),
            }
            for clip in sliced["clips"]
        ],
        "frame_times": dict(sliced.get("metadata", {})),
    }


def report() -> dict[str, Any]:
    """The prepared controls and the delivery reference they must reproduce.

    ``mixed`` is the world-and-title control; ``joined`` is the mixed project
    *with* the admitted Python graphic, so the report slices the graphic instead
    of reporting a world whose graphic never appears.
    """
    return {
        "mixed": preview(controls.saved_world_and_title()),
        "joined": preview(controls.mixed_project()),
        "flat_2d": preview(controls.flat_2d_control()),
        "delivery_reference": controls.delivery_reference(),
    }


# --- TH-1 adapter trace: real execution, recorded observations --------------


def graphic_descriptor() -> dict[str, Any]:
    """The ``hello-square`` element the installed ``hello_renderer`` pack admits."""
    from astrid.core.element.catalog import list_element_descriptors

    descriptor, = list_element_descriptors(pack_id=controls.GRAPHIC_PACK_ID)
    return descriptor


def _decode(path: Path) -> tuple[int, int, int, bytes]:
    """Every RGBA frame of one delivered copy, read back from its own bytes."""
    probe = json.loads(subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=width,height",
         "-of", "json", str(path)], check=True, capture_output=True, text=True).stdout)
    width, height = probe["streams"][0]["width"], probe["streams"][0]["height"]
    data = subprocess.run(["ffmpeg", "-v", "error", "-c:v", "libvpx-vp9", "-i", str(path),
                           "-f", "rawvideo", "-pix_fmt", "rgba", "-"], check=True,
                          capture_output=True).stdout
    stride = width * height * 4
    if not data or len(data) % stride:
        raise ValueError(f"copy {path.name} is not whole frames: {len(data)} bytes")
    return width, height, len(data) // stride, data


def _alpha(frames: bytes, width: int, height: int, *, frame: int, count: int) -> dict[str, int]:
    """Delivered alpha inside and outside the graphic, at one frame."""
    stride = width * height * 4
    size = max(1, min(width, height) // 3)
    x = round((width - size) * frame / max(1, count - 1))

    def value(pixel: int) -> int:
        return frames[frame * stride + pixel * 4 + 3]

    return {"inside": value(size * width + x + size // 2), "outside": value(0)}


@contextlib.contextmanager
def _cache_at(root: Path) -> Any:
    """Point the adapter's derived-window cache at one root for this section."""
    import os

    previous = os.environ.get("ASTRID_RUNTIME_DATA_ROOT")
    root.mkdir(parents=True, exist_ok=True)
    os.environ["ASTRID_RUNTIME_DATA_ROOT"] = str(root)
    try:
        yield root
    finally:
        if previous is None:
            os.environ.pop("ASTRID_RUNTIME_DATA_ROOT", None)
        else:
            os.environ["ASTRID_RUNTIME_DATA_ROOT"] = previous


def _produce(request: RenderRequest, isolated: Mapping[str, Any], definition: Any,
             prepared: Any) -> Any:
    """The adapter's own element pass, for one window."""
    from astrid.packs.rendering.rendering.renderers.ffmpeg import python_adapter

    def produce(directory: Path) -> Path:
        return python_adapter.render_window(request, isolated, workspace=directory, config={},
                                            elements=[definition], prepared=prepared)

    return produce


def _copy(prepared: Any, *, request: RenderRequest, isolated: Mapping[str, Any], definition: Any,
          label: str, registration: Mapping[str, Any], assets_path: Path, work: Path,
          quality: str, fps: int, offset: int, speed: float, frames: int) -> dict[str, Any]:
    """One delivered copy through the adapter's own cache, element pass and encode."""
    from astrid.packs.rendering.actions.render import task_adapter
    from astrid.packs.rendering.rendering.renderers.ffmpeg import elements, python_adapter

    key = elements.window_identity(
        isolated,
        asset_digests=elements.referenced_asset_digests([isolated["clips"][0]], registration,
                                                        assets_path=assets_path),
        element_digests={label: python_adapter.python_source_digest(definition)},
        theme_digest=None,
        renderer_digest=python_adapter.renderer_digest(),
        adapter=elements.PYTHON_ADAPTER, prepared=prepared, quality=quality,
    )
    out = work / f"copy-{quality}"
    out.mkdir(parents=True, exist_ok=True)
    intermediate, hit = elements.cached_window(
        elements._WindowCache(), key, window_dir=work / f"window-{quality}",
        produce=_produce(request, isolated, definition, prepared), verify=prepared.verify,
    )
    task_adapter._encode_clip_copy(prepared, intermediate, out, work, fps=fps, offset=offset,
                                   speed=speed, frames=frames, quality=quality)
    copy = out / task_adapter.CLIP_OUTPUTS["clip_copy"]
    width, height, count, pixels = _decode(copy)
    sheet = out / task_adapter.CLIP_OUTPUTS["contact_sheet"]
    from PIL import Image

    with Image.open(sheet) as still:
        sheet_size = list(still.size)
    return {
        "quality": quality,
        "identity": task_adapter._clip_identity({"ref": {"timeline_id": "TH-1"}},
                                                controls.GRAPHIC_CLIP_ID, prepared, quality,
                                                clip=isolated["clips"][0], config=isolated,
                                                registry=registration),
        "window_key": key,
        "window_cache": {"produced": not hit, "second": "hit" if elements.cached_window(
            elements._WindowCache(), key, window_dir=work / f"window-{quality}-again",
            produce=_produce(request, isolated, definition, prepared), verify=prepared.verify)[1]
            else "miss"},
        "adapter_canvas": [prepared.width, prepared.height],
        "composed_layers": len(prepared.jobs),
        "copy": {"width": width, "height": height, "frames": count, "bytes": copy.stat().st_size,
                 "alpha": {"first": _alpha(pixels, width, height, frame=0, count=count),
                           "last": _alpha(pixels, width, height, frame=count - 1, count=count)},
                 "first_frame_differs_from_last": pixels[: width * height * 4]
                 != pixels[(count - 1) * width * height * 4:]},
        "contact_sheet": {"size": sheet_size, "frames": sheet_size[0] // width},
    }


def _producer_variation(isolated: Mapping[str, Any], *, alt_pack: Path) -> tuple[Any, Any, str]:
    """A second admitted producer: this checkout's pack with edited renderer bytes."""
    from astrid.core.element.registry import clear_default_registry_cache
    from astrid.packs.rendering.actions.render import task_adapter
    from astrid.packs.rendering.rendering.renderers.ffmpeg import elements

    reference = {key: value for key, value in isolated["clips"][0]["elementRef"].items()
                 if key != "revision"}
    alt_clip = {**isolated["clips"][0], "elementRef": {**reference, "packId": alt_pack.name}}
    alt_isolated = task_adapter._isolated_clip({**isolated, "clips": [alt_clip]}, alt_clip)[0]
    definition, label = elements._ElementLookup(None).find(alt_clip)
    clear_default_registry_cache()
    return alt_isolated, definition, label


def _cache_decisions(*, isolated: Mapping[str, Any], definition: Any, label: str,
                     registration: Mapping[str, Any], assets_path: Path, work: Path,
                     alt_pack: Path, request: RenderRequest) -> dict[str, Any]:
    """The adapter's own window cache under every input its identity covers.

    Each variation is a window the adapter is genuinely asked for: its key comes
    from ``elements.window_identity`` and the cache is the adapter's own object
    store, so a ``miss`` means the adapter produced a fresh window for it and a
    ``hit`` means it reused the window it already had.
    """
    from astrid.packs.rendering.rendering.renderers.ffmpeg import elements, python_adapter

    alt_isolated, alt_definition, alt_label = _producer_variation(isolated, alt_pack=alt_pack)
    changed_source = json.loads(json.dumps(isolated))
    changed_source["clips"][0]["params"] = {"color": "#123456"}
    resampled = json.loads(json.dumps(isolated))
    resampled["theme_overrides"]["visual"]["canvas"] = {"width": 640, "height": 360, "fps": 30}
    cache = elements._WindowCache()
    decisions: dict[str, Any] = {}

    def window(name: str, sub_timeline: Mapping[str, Any], element: Any, element_label: str,
               *, quality: str = "full") -> str:
        """Ask the adapter for one window at this input and record its decision."""
        with python_adapter.prepare_window(sub_timeline, elements=[element], assets=registration,
                                           assets_dir=work) as window_prepared:
            key = elements.window_identity(
                sub_timeline,
                asset_digests=elements.referenced_asset_digests(
                    [sub_timeline["clips"][0]], registration, assets_path=assets_path),
                element_digests={element_label: python_adapter.python_source_digest(element)},
                theme_digest=None, renderer_digest=python_adapter.renderer_digest(),
                adapter=elements.PYTHON_ADAPTER, prepared=window_prepared, quality=quality,
            )
            directory = work / f"cache-{name}"
            directory.mkdir(parents=True, exist_ok=True)
            produced, hit = elements.cached_window(
                cache, key, window_dir=directory,
                produce=_produce(request, sub_timeline, element, window_prepared),
                verify=window_prepared.verify)
        decisions[name] = {"window_key": key, "decision": "hit" if hit else "miss",
                           "bytes": produced.stat().st_size,
                           "canvas": [window_prepared.width, window_prepared.height]}
        return key

    delivery = window("delivery", isolated, definition, label)
    window("delivery_again", isolated, definition, label)
    window("producer", alt_isolated, alt_definition, alt_label)
    window("source", changed_source, definition, label)
    window("quality", isolated, definition, label, quality="preview")
    window("resolution", resampled, definition, label)
    for name, decision in decisions.items():
        decision["same_window_as_delivery"] = decision["window_key"] == delivery
    return decisions


def _tamper_refusal(prepared: Any, *, request: RenderRequest, isolated: Mapping[str, Any],
                    definition: Any, work: Path) -> dict[str, Any]:
    """Force delivery to fail on changed producer bytes and record the refusal."""
    from astrid.core.element.schema import element_pack_root
    from astrid.packs.rendering.rendering.renderers.ffmpeg import python_adapter

    source = element_pack_root(Path(definition.root)) / "rendering/square/render.py"
    original = source.read_bytes()
    try:
        source.write_bytes(original + b"\n# tampered after admission\n")
        try:
            python_adapter.render_window(request, isolated, workspace=work / "tampered", config={},
                                         elements=[definition], prepared=prepared)
        except Exception as exc:  # noqa: BLE001 - the refusal itself is the observation
            return {"error": type(exc).__name__, "message": str(exc)}
        return {"error": None, "message": None}
    finally:
        source.write_bytes(original)


def _refusals(project: Mapping[str, Any], world: Mapping[str, Any]) -> dict[str, Any]:
    """What the adapter refuses instead of scaling a preview into a film.

    The world is captured by the pack that owns it, so it has no renderer-owned
    copy; a timeline that swaps the world for plain media is refused, and a copy
    is only ever claimed for the one exact clip id.
    """
    from astrid.packs.rendering.actions.render import task_adapter
    from astrid.packs.rendering.rendering.renderers.ffmpeg import elements

    def refusal(action: Any) -> dict[str, Any]:
        try:
            resolved = action()
        except Exception as exc:  # noqa: BLE001 - the refusal itself is the observation
            return {"error": type(exc).__name__, "message": str(exc)}
        return {"error": None, "message": None, "resolved": repr(resolved)}

    replaced = {**project, "clips": [{**row, "clipType": "media"} if row.get("id") == world["id"] else row
                                     for row in project["clips"]]}
    return {
        "world_adapter": elements.clip_adapter(world),
        "world_runner": elements.renderer_for(world).runner,
        "world_copy": refusal(lambda: task_adapter.clip_renders_in_pack_runner(project, world)),
        "replaced_with_media": refusal(
            lambda: task_adapter.select_clip(replaced, controls.WORLD_CLIP_ID)),
        "unknown_clip": refusal(lambda: task_adapter.select_clip(project, "no-such-clip")),
    }


def adapter_trace(work: Path, *, package: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Execute TH-1's delivery through the clip adapter and record the trace.

    The adapter's own selection, isolation, window identity, window cache,
    element pass and copy encode run for real: each copy is decoded from the
    bytes it produced.  The preview quality is the same delivery at the preview
    proxy's half canvas; a delivery is never a preview scaled up.
    """
    from astrid.packs.rendering.actions.render import task_adapter
    from astrid.packs.rendering.rendering.renderers.ffmpeg import elements, python_adapter

    work = Path(work)
    work.mkdir(parents=True, exist_ok=True)
    descriptor = graphic_descriptor()
    project = controls.mixed_project(package, descriptor)
    registration = controls.assets_registry()
    assets_path = work / "assets.json"
    assets_path.write_text(json.dumps(registration), encoding="utf-8")
    timeline_path = work / "timeline.json"
    timeline_path.write_text(json.dumps(project), encoding="utf-8")
    world = task_adapter.select_clip(project, controls.WORLD_CLIP_ID)
    graphic = task_adapter.select_clip(project, controls.GRAPHIC_CLIP_ID)
    isolated, width, height, fps, offset, speed, frames = task_adapter._isolated_clip(project, graphic)
    lookup = elements._ElementLookup(None)
    definition, label = lookup.find(graphic)
    request = RenderRequest.from_dict({
        "schema_version": 1, "timeline_path": str(timeline_path),
        "assets_registry_path": str(assets_path), "output_name": "clip.webm",
    })
    trace: dict[str, Any] = {
        "source_kind": "source",
        "joined": {
            "composition_count": len(project["clips"]),
            "clips": [{"id": row["id"], "track": row.get("track"), "clipType": row.get("clipType")}
                      for row in project["clips"]],
            "world_package": controls.world_package_identity(),
            "graphic_element": controls.graphic_element(descriptor),
            "graphic_params": graphic.get("params"),
        },
        "frame_selection": {"offset_frames": offset, "speed": speed, "fps": fps, "frames": frames,
                            "canvas": [width, height]},
        "adapter": {"renderer_digest": python_adapter.renderer_digest(),
                    "window_identity_version": elements.ELEMENT_PASS_VERSION,
                    "qualities": list(task_adapter.CLIP_QUALITIES)},
        "refusals": _refusals(project, world),
        "preview_window": preview(project),
    }
    alt_pack = _alt_pack()
    clock = time.monotonic()
    with python_adapter.prepare_window(isolated, elements=[definition], assets=registration,
                                       assets_dir=work) as prepared:
        with _cache_at(work / "runtime-copies"):
            trace["copies"] = {
                quality: _copy(prepared, request=request, isolated=isolated, definition=definition,
                               label=label, registration=registration, assets_path=assets_path,
                               work=work, quality=quality, fps=fps, offset=offset, speed=speed,
                               frames=frames)
                for quality in task_adapter.CLIP_QUALITIES
            }
        trace["seconds"] = {"copies": round(time.monotonic() - clock, 1)}
        clock = time.monotonic()
        with _cache_at(work / "runtime-windows"):
            trace["cache"] = _cache_decisions(isolated=isolated, definition=definition, label=label,
                                             registration=registration, assets_path=assets_path,
                                             work=work, alt_pack=alt_pack, request=request)
        trace["seconds"]["cache"] = round(time.monotonic() - clock, 1)
        clock = time.monotonic()
        trace["refusals"]["tampered_producer"] = _tamper_refusal(
            prepared, request=request, isolated=isolated, definition=definition, work=work)
        trace["seconds"]["tamper"] = round(time.monotonic() - clock, 1)
    return trace


def _alt_pack() -> Path:
    """A second admitted producer of this checkout, built from edited real bytes."""
    from tests.fixtures.renderer_packs.renderer_example_journey import PACK

    root = Path(subprocess.run(
        [sys.executable, "-c", "import astrid.core.foundation.paths as p; print(p.REPO_ROOT)"],
        check=True, capture_output=True, text=True).stdout.strip()) / "astrid/packs"
    alt = root / f"{controls.GRAPHIC_PACK_ID}_alt"
    if alt.is_dir():
        return alt
    shutil.copytree(PACK, alt)
    manifest = alt / "pack.yaml"
    manifest.write_text(manifest.read_text(encoding="utf-8").replace(
        f"id: {controls.GRAPHIC_PACK_ID}\n", f"id: {alt.name}\n", 1), encoding="utf-8")
    element = alt / "rendering/elements/effects/hello-square/element.yaml"
    element.write_text(element.read_text(encoding="utf-8").replace(
        f"pack_id: {controls.GRAPHIC_PACK_ID}", f"pack_id: {alt.name}").replace(
            f"adapter: {controls.GRAPHIC_PACK_ID}.", f"adapter: {alt.name}."), encoding="utf-8")
    renderer_yaml = alt / "rendering/square/renderer.yaml"
    renderer_yaml.write_text(renderer_yaml.read_text(encoding="utf-8").replace(
        f"id: {controls.GRAPHIC_PACK_ID}.", f"id: {alt.name}."), encoding="utf-8")
    renderer = alt / "rendering/square/render.py"
    renderer.write_text(renderer.read_text(encoding="utf-8").replace(
        'job.params.get("color", "#f0d214")', '"#101010"'), encoding="utf-8")
    return alt


def _stage_and_run(work: Path) -> int:
    """Re-run this module inside a disposable installation of this checkout."""
    from tests.fixtures.renderer_packs import renderer_example_journey as journey

    source = journey.stage_source(work, install_example=True, modules=False)
    return subprocess.run(
        [sys.executable, "-m", "tests.fixtures.threejs_worlds.preview_harness", "trace", str(work),
         "--staged"],
        cwd=source, env=journey.environment(source, work),
    ).returncode


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("report", "trace"), nargs="?", default="report")
    parser.add_argument("work", type=Path, nargs="?")
    parser.add_argument("--staged", action="store_true")
    args = parser.parse_args(argv)
    if args.mode == "report":
        print(json.dumps(report(), indent=2, sort_keys=True))
        return 0
    if args.work is None:
        parser.error("trace needs a work directory")
    work = args.work.resolve()
    work.mkdir(parents=True, exist_ok=True)
    if not args.staged:
        return _stage_and_run(work)
    print(json.dumps(adapter_trace(work), indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

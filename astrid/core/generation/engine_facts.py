"""Engine facts handed to a ``vibecomfy.workflows`` hook that asks for them.

A contribution's modules must not import Astrid (an AST test pins this for the audiovisual pack). What
they need from the engine side (the pinned ComfyUI commit, the model lock, model-root
binding, the managed-assets manifest, atomic JSON writes, the pre-run source checks)
arrives as one ``EngineFacts`` object: the engine passes it to a hook that declares an
``engine`` parameter, and the legacy ``actions/*/run.py`` shells install the same object.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from typing import Any, Callable, Mapping

PLATFORM = "linux-x86_64-cu130"


@dataclass(frozen=True)
class EngineFacts:
    comfy_commit: Callable[[], str]
    locked_models: Callable[[], Mapping[str, Any]]
    bind_model_root: Callable[[Mapping[str, Any]], Any]
    build_asset_manifest: Callable[..., dict[str, Any]]
    read_archive: Callable[[Any], Any]
    write_json_atomic: Callable[[Any, Any], None]
    assert_no_unresolved_placeholders: Callable[[Any], None]
    measure_source_av: Callable[[Any], Mapping[str, Any]]
    astrid_error: Callable[[Exception], Any]
    run_logs: ModuleType
    custom_node_sources: Callable[[], Mapping[str, Any]] | None = None
    probe_media: Callable[[Any], Any] | None = None
    clip_media: Callable[..., Mapping[str, Any]] | None = None
    probe_streams: Callable[..., Any] | None = None
    fill_filter: Callable[..., Any] | None = None
    invocation_error: Callable[..., Exception] | None = None
    build_transport: Callable[..., Any] | None = None
    remote_build_transport: Callable[..., Any] | None = None


def comfyui_facts() -> EngineFacts:
    """The facts of the comfyui engine on the RunPod platform."""
    from astrid.core._shared import run_logs

    def comfy_commit() -> str:
        from astrid.core.generation.engine_recipe import engine_source_revision
        return engine_source_revision("comfyui", PLATFORM, "comfyui")

    def locked_models() -> Mapping[str, Any]:
        from astrid.core.generation.engine_recipe import load_recipe_model_lock
        return {model.destination: model for model in load_recipe_model_lock("comfyui", PLATFORM).models}

    def custom_node_sources() -> Mapping[str, Any]:
        from pathlib import PurePosixPath

        from astrid.core.generation.engine_recipe import load_recipe
        return {PurePosixPath(source.relative_path).name: source.pin
                for source in load_recipe("comfyui", PLATFORM).sources
                if PurePosixPath(source.relative_path).parent.name == "custom_nodes"}

    def bind_model_root(model_root: Mapping[str, Any]) -> Any:
        from astrid.core.generation.model_root import (
            ModelRootBindingError,
            validate_model_root_binding,
        )
        try:
            return validate_model_root_binding(model_root, verify_files=True)
        except ModelRootBindingError as exc:
            raise ValueError(str(exc)) from exc

    def build_asset_manifest(*args: Any, **kwargs: Any) -> dict[str, Any]:
        from astrid.packs.vibecomfy.asset_manifest import build_asset_manifest as build
        return build(*args, **kwargs)

    def read_archive(path: Any) -> Any:
        from astrid.packs.vibecomfy.asset_manifest import read_archive as read
        return read(path)

    def write_json_atomic(path: Any, value: Any) -> None:
        from astrid.core._shared.result_manifest import write_json_atomic as write
        write(path, value)

    def assert_no_unresolved_placeholders(bindings: Any) -> None:
        from astrid.packs.vibecomfy.invocation_preflight import (
            _assert_no_unresolved_placeholders as check,
        )
        check(bindings)

    def measure_source_av(path: Any) -> Mapping[str, Any]:
        from astrid.packs.vibecomfy.invocation_preflight import measure_source_av as measure
        return measure(path).to_dict()

    def astrid_error(error: Exception) -> Any:
        from astrid.core.contracts.errors import coerce_astrid_error
        return coerce_astrid_error(error)

    def probe_media(path: Any) -> Any:
        from astrid.core.media import ffprobe_metadata_strict
        return ffprobe_metadata_strict(path)

    def clip_media(src: Any, dst: Any, *, start: float, end: float, probe: Any) -> Mapping[str, Any]:
        """Frame-exact clip of ``[start, end)``; the same code as ``astrid media trim``."""
        from astrid.core.media_trim import clip_file, trim_plan
        plan = trim_plan(probe, start, end)
        clip_file(Path(src), Path(dst), start=start, end=end, fps=plan["fps"],
                  sample_rate=probe.audio_sample_rate, has_audio=probe.audio_codec is not None)
        return plan["bounds"]

    from astrid.core.generation.workflows import BuildTransport, RemoteBuildTransport
    from astrid.core.media_framing import fill_filter, probe_streams
    from astrid.sdk.exceptions import CapabilityInvocationError

    return EngineFacts(comfy_commit, locked_models, bind_model_root, build_asset_manifest, read_archive,
                       write_json_atomic, assert_no_unresolved_placeholders, measure_source_av, astrid_error,
                       run_logs, custom_node_sources=custom_node_sources,
                       probe_media=probe_media, clip_media=clip_media,
                       probe_streams=probe_streams, fill_filter=fill_filter,
                       invocation_error=CapabilityInvocationError, build_transport=BuildTransport,
                       remote_build_transport=RemoteBuildTransport)

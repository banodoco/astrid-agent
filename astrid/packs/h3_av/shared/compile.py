"""Compile honest H3 audiovisual requests into sealed VibeComfy bindings."""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import subprocess
from dataclasses import asdict, dataclass, is_dataclass, replace
from fractions import Fraction
from pathlib import Path, PurePosixPath
from typing import Any, Mapping

from .engine_facts import facts
from .errors import CompilationError
from .managed_assets import _canonical_bytes, _write_asset_bundle
from .request import H3Request, H3RequestError, normalize_request
from .request_v2 import (
    CHARACTER_SWAP_ID,
    REF2VA_MODEL,
    _settings,
    branch_for,
    effective_settings,
    json_times,
    read_prepared_request,
    v1_native_settings,
)
from .timing import ContinuationTimingError, plan_continuation

_PROFILE_ID = "h3_av.native.v1"
_LANPAINT_WORKFLOW = Path("workflows/lanpaint_h3_av_generalized")
_NATIVE_WORKFLOW = Path("workflows/native_h3_continuation")
_REFERENCE_WORKFLOW = Path("workflows/native_h3_continuation_refs")
_DEFAULTS = {
    "model": "minimax_h3_ref2va_pruned_int8_convrot.safetensors",
    "steps": 8,
    "seed": 123456789,
    "sampler": "res_multistep",
    "guidance": 0.95,
}



def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _pack_root() -> Path:
    return Path(__file__).resolve().parents[1]


def _resolved_request(preparation: Mapping[str, Any]) -> H3Request:
    if preparation.get("kind") != "h3_av_preparation":
        raise CompilationError("preparation.kind must be h3_av_preparation")
    if preparation.get("status") != "prepared" or preparation.get("runtime_submission") != "eligible":
        raise CompilationError("preparation is not eligible for runtime submission")
    raw = preparation.get("request")
    if not isinstance(raw, Mapping):
        raise CompilationError("preparation is missing its normalized request")
    expected_digest = preparation.get("request_digest")
    if isinstance(raw, Mapping) and raw.get("version") == 2:
        try:
            request = read_prepared_request(raw, expected_digest, require_normalized_v2=True)
        except H3RequestError as exc:
            raise CompilationError(str(exc)) from exc
    else:
        request = normalize_request(raw)
        if request.digest != expected_digest:
            raise CompilationError("preparation request digest does not match its request")
    return request


def _asset_paths(preparation: Mapping[str, Any]) -> dict[str, Path]:
    result: dict[str, Path] = {}
    records = preparation.get("assets")
    if not isinstance(records, list):
        raise CompilationError("preparation.assets must be an array")
    for index, record in enumerate(records):
        if not isinstance(record, Mapping) or not isinstance(record.get("asset"), str):
            raise CompilationError(f"preparation.assets[{index}] is malformed")
        asset_id = str(record["asset"])
        if record.get("status") != "resolved" or not isinstance(record.get("path"), str):
            raise CompilationError(f"asset {asset_id!r} is unresolved")
        path = Path(record["path"]).expanduser().resolve()
        if path.is_symlink() or not path.is_file():
            raise CompilationError(f"asset {asset_id!r} is not a regular file")
        if record.get("sha256") != _sha256(path) or record.get("size") != path.stat().st_size:
            raise CompilationError(f"asset {asset_id!r} changed after preparation")
        previous = result.get(asset_id)
        if previous is not None and previous != path:
            raise CompilationError(f"asset {asset_id!r} resolves to multiple files")
        result[asset_id] = path
    return result


def _asset_member(binding: str, path: Path, digest: str) -> str:
    suffix = path.suffix.lower()
    safe = "".join(character if character.isalnum() or character in "._-" else "-" for character in path.stem).strip(".-")
    safe = safe or binding.replace("/", "-") or "asset"
    return f"assets/{digest[:16]}-{safe}{suffix}"



def _copy_workflow_bundle(resource_root: Path, destination: Path) -> dict[str, Path]:
    members = {name: resource_root / name for name in ("workflow.py", "workflow.vibe.json", "source.json")}
    for name, member in members.items():
        if not member.is_file():
            raise CompilationError(f"selected packaged workflow is missing {name}")
    destination.mkdir(parents=True, exist_ok=True)
    frozen: dict[str, Path] = {}
    for name, source in members.items():
        target = destination / name
        shutil.copy2(source, target)
        if _sha256(target) != _sha256(source):
            raise CompilationError(f"copied workflow member {name} failed integrity validation")
        frozen[name] = target
    return frozen


def _member_by_binding(manifest: Mapping[str, Any]) -> dict[str, str]:
    records = manifest.get("assets")
    if not isinstance(records, list):
        raise CompilationError("managed asset manifest is malformed")
    return {str(record["binding"]): PurePosixPath(str(record["member"])).name for record in records}


def _asset_bindings(request: H3Request, assets: Mapping[str, Path], *, include_masks: bool = False) -> tuple[dict[str, Path], dict[str, str]]:
    value = request.value
    bindings: dict[str, Path] = {}
    asset_binding: dict[str, str] = {}

    def add(asset_id: str, preferred: str) -> str:
        if asset_id not in assets:
            raise CompilationError(f"asset {asset_id!r} is missing from preparation")
        if asset_id in asset_binding:
            return asset_binding[asset_id]
        binding = preferred
        suffix = 1
        while binding in bindings:
            suffix += 1
            binding = f"{preferred}_{suffix}"
        bindings[binding] = assets[asset_id]
        asset_binding[asset_id] = binding
        return binding

    source = value.get("source")
    if isinstance(source, Mapping):
        add(str(source["asset"]), "source_video")
    for index, reference in enumerate(value["references"]):
        add(str(reference["asset"]), f"reference_{index}")
    if include_masks:
        for index, change in enumerate(value["changes"]["video"]):
            area = change.get("area", {})
            mask_id = change.get("mask_asset") or area.get("mask_asset")
            if mask_id:
                add(str(mask_id), f"video_mask_{index}")
        for index, change in enumerate(value["changes"]["audio"]):
            if change.get("mask_asset"):
                add(str(change["mask_asset"]), f"audio_mask_{index}")
    return bindings, asset_binding



def _reference_port_order(selected: tuple[str, ...], modalities: Mapping[str, str]) -> tuple[tuple[str, ...], ...]:
    """Compare effective slots, deduplicated in first-use order per modality."""
    unique = tuple(dict.fromkeys(selected))
    return tuple(tuple(name for name in unique if modalities[name] == modality)
                 for modality in ("image", "video", "audio"))


def _conditioning_rows(request: H3Request, assets: Mapping[str, Path], *, selected: tuple[str, ...] | None = None) -> tuple[list[dict[str, Any]], dict[str, Path]]:
    """Resolve occurrence identity in the same order as the target node's ports."""
    references = [item for item in request.value["media"]
                  if item["role"] == "reference" and item.get("use") != "replacement"]
    for item in references:
        if item.get("modality") not in {"image", "video", "audio"}:
            raise CompilationError(f"conditioning occurrence {item['occurrence_id']!r} has unresolved modality; declare image, video, or audio")
    if selected is not None:
        by_occurrence = {item["occurrence_id"]: item for item in references}
        references = [by_occurrence[occurrence] for occurrence in dict.fromkeys(selected)]
    rows: list[dict[str, Any]] = []
    bindings: dict[str, Path] = {}
    audio_number = 0
    for modality, prefix, label in (("image", "reference", "Picture"), ("video", "video_reference", "Video"), ("audio", "audio_reference", "Audio")):
        items = [item for item in references if item.get("modality") == modality]
        for index, item in enumerate(items):
            binding = f"{prefix}_{index}"
            asset = str(item["asset"])
            if asset not in assets:
                raise CompilationError(f"reference {item['occurrence_id']!r} asset {asset!r} is missing from preparation")
            bindings[binding] = assets[asset]
            if modality == "audio":
                audio_number += 1
                number = audio_number
            else:
                number = index + 1
            input_binding: dict[str, Any] = {"binding": binding, "port": f"ref_{modality if modality != 'image' else 'image'}s.ref_{modality}_{index}"}
            row = {"occurrence": item["occurrence_id"], "modality": modality,
                   "trim": json_times(item.get("range")), "input_binding": input_binding,
                   "tag": f"<{label} {number}>"}
            if modality == "video":
                raw = item.get("range")
                resolved = item.get("resolved_range")
                input_binding.update(start_time=float(raw[0]) if isinstance(raw, list) else 0.0,
                           frame_load_cap=int(resolved[1]) - int(resolved[0]) if isinstance(resolved, list) else 0,
                           audio=item.get("audio", True))
                if input_binding["audio"]:
                    audio_number += 1
                    input_binding["soundtrack"] = {"port": f"ref_video_audios.ref_video_audio_{index}", "tag": f"<Audio {audio_number}>"}
            elif modality == "audio":
                input_binding["resolved_range"] = item.get("resolved_range")
            rows.append(row)
    labels = {row["tag"] for row in rows} | {row["input_binding"]["soundtrack"]["tag"] for row in rows if "soundtrack" in row["input_binding"]}
    for tag in re.findall(r"<(?:Picture|Video|Audio) [0-9]+>", request.value["prompt"]):
        if tag not in labels:
            raise CompilationError(f"prompt reference tag {tag} has no effective binding")
    return rows, bindings



def _conditioning_summary(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Describe the one effective row list without restating declared inputs."""
    counts = {modality: sum(row["modality"] == modality for row in rows) for modality in ("image", "video", "audio")}
    audio_tags = [row["input_binding"]["soundtrack"]["tag"] for row in rows
                  if "soundtrack" in row["input_binding"]]
    audio_tags.extend(row["tag"] for row in rows if row["modality"] == "audio")
    return {"effective_reference_count": len(rows),
            "effective_reference_order": [row["occurrence"] for row in rows],
            "reference_modality_counts": counts, "effective_audio_tags": audio_tags}

def _with_v2_intent(inputs: Any, request: H3Request) -> Any:
    """Attach the normalized placed items and edit grants to the shared record."""
    from dataclasses import replace

    value = request.value
    placed = tuple(dict(item) for item in value["media"]
                   if item.get("role") == "timeline" or item.get("use") == "replacement")
    grants = []
    occurrence_by_id = {item.get("id", item["occurrence_id"]): item["occurrence_id"] for item in value["media"]}
    for item in value["media"]:
        for edit in item.get("edit", []):
            if edit.get("action") == "preserve":
                continue
            grants.append({"stream": edit["stream"], "interval": edit["during"],
                           "source_occurrence": item["occurrence_id"], "region_raster": edit.get("mask"),
                           "strength": float(edit.get("strength", 1)),
                           "seed": edit.get("seed", inputs.sampling["seed"]),
                           "references": [occurrence_by_id[name] for name in edit["guides"]] if "guides" in edit else [row["occurrence"] for row in inputs.conditioning]})
    for item in placed:
        if item.get("role") == "timeline" and item.get("modality") == "image":
            for stream, interval in (("video", [1 / 24, value["duration"]]), ("audio", [0, value["duration"]])):
                grants.append({"stream": stream, "interval": interval, "source_occurrence": item["occurrence_id"],
                               "region_raster": None, "strength": 1.0, "seed": inputs.sampling["seed"],
                               "references": [row["occurrence"] for row in inputs.conditioning] if stream == "video" else []})
    if not any(item.get("role") == "timeline" for item in value["media"]):
        grants.append({"stream": "av", "interval": [0, value["duration"]], "source_occurrence": None,
                       "region_raster": None, "strength": 1, "seed": inputs.sampling["seed"],
                       "references": [row["occurrence"] for row in inputs.conditioning]})
    return replace(inputs, placed=placed, grants=tuple(grants))

def _request_dialogue_prompt(request: H3Request) -> str:
    prompt = request.value["content"]["prompt"]
    dialogue = [
        change for change in request.value["changes"]["audio"]
        if change.get("action") == "generate" and change.get("dialogue")
    ]
    if not dialogue:
        return prompt
    lines = [prompt, "", "Exact dialogue timing:"]
    lines.extend(f"{item['during'][0]:g}-{item['during'][1]:g}s: {item['dialogue']}" for item in dialogue)
    return "\n".join(lines)


def _frame_index(seconds: float, path: str) -> int:
    frame = round(seconds * 24)
    if abs(frame / 24 - seconds) > 1e-6:
        raise CompilationError(f"{path} must be aligned to the selected graph's 24 fps frame grid")
    return frame


def _lanpaint_masks(request: H3Request, *, asset_binding: Mapping[str, str], internal_full_frame: str, internal_preserve: str) -> tuple[str, str, dict[str, Any]]:
    value = request.value
    events: dict[int, str] = {0: internal_preserve}
    generated_video: list[list[float]] = []
    active_end = -1.0
    for index, change in enumerate(sorted(value["changes"]["video"], key=lambda item: item["during"])):
        if change["action"] != "generate":
            continue
        start, end = map(float, change["during"])
        if start < active_end:
            raise CompilationError("LanPaint compilation requires non-overlapping generated video intervals")
        area = change["area"]
        mask_id = change.get("mask_asset") or area.get("mask_asset")
        if area.get("full_frame"):
            binding = internal_full_frame if mask_id is None else asset_binding.get(str(mask_id))
        else:
            if mask_id is None:
                raise CompilationError(f"changes.video[{index}] regional edits require an explicit mask asset")
            binding = asset_binding.get(str(mask_id))
        if binding is None:
            raise CompilationError(f"video mask asset {mask_id!r} is missing from the managed asset bundle")
        start_frame = _frame_index(start, f"changes.video[{index}].during[0]")
        end_frame = _frame_index(end, f"changes.video[{index}].during[1]")
        if start_frame in events and events[start_frame] != internal_preserve:
            raise CompilationError("video mask keyframes collide on the 24 fps frame grid")
        events[start_frame] = binding
        if end_frame in events and events[end_frame] not in {internal_preserve, binding}:
            raise CompilationError("video mask keyframes collide on the 24 fps frame grid")
        events[end_frame] = internal_preserve
        active_end = end
        generated_video.append([start, end])

    audio_intervals: list[dict[str, float]] = []
    for index, change in enumerate(value["changes"]["audio"]):
        if change.get("mask_asset"):
            raise CompilationError(f"changes.audio[{index}].mask_asset is not an input of the LanPaint AV graph")
        if change.get("stem", "mix") != "mix":
            raise CompilationError(f"changes.audio[{index}].stem requires a real stem/separation graph")
        if change["action"] == "generate":
            start, end = map(float, change["during"])
            audio_intervals.append({"start": start, "end": end})
    keyframes = json.dumps({str(frame): events[frame] for frame in sorted(events)}, separators=(",", ":"))
    intervals = json.dumps(audio_intervals, separators=(",", ":"))
    return keyframes, intervals, {"video": generated_video, "audio": [[x["start"], x["end"]] for x in audio_intervals]}


def _require_lanpaint(request: H3Request) -> None:
    value = request.value
    if value["operation"] != "edit":
        raise CompilationError("the LanPaint graph is selected only for source-backed operation=edit")
    source = value.get("source")
    duration = value.get("output", {}).get("duration")
    if not isinstance(source, Mapping) or "range" not in source:
        raise CompilationError("LanPaint source-backed edits require source.range")
    if duration is None or source["range"][0] != 0 or float(source["range"][1]) != float(duration):
        raise CompilationError("LanPaint requires source.range=[0, output.duration]; arbitrary source windows are unsupported")
    if value["references"]:
        raise CompilationError("the LanPaint AV graph has no reference-image input")
    for name in ("sampler", "guidance"):
        if name in value["overrides"] and value["overrides"][name] != _DEFAULTS[name]:
            raise CompilationError(f"overrides.{name} is not a public input of the LanPaint graph")


def _require_native(request: H3Request) -> tuple[float, float]:
    value = request.value
    if value["operation"] != "continue":
        raise CompilationError("native Seitanism graphs support operation=continue only")
    source = value.get("source")
    if not isinstance(source, Mapping) or "range" not in source:
        raise CompilationError("native continuation requires source.range")
    source_start, source_end = map(float, source["range"])
    duration = value.get("output", {}).get("duration")
    if source_start != 0 or duration is None or float(duration) <= source_end:
        raise CompilationError("native continuation requires source.range starting at 0 and output.duration greater than its end")
    suffix = [source_end, float(duration)]
    video = value["changes"]["video"]
    audio = value["changes"]["audio"]
    if len(video) != 1 or video[0].get("during") != suffix or video[0].get("area") != {"full_frame": True} or video[0].get("action") != "generate" or video[0].get("mask_asset"):
        raise CompilationError("native continuation requires one full-frame generated video suffix")
    if len(audio) != 1 or audio[0].get("during") != suffix or audio[0].get("action") != "generate":
        raise CompilationError("native continuation requires one generated audio suffix matching the video suffix")
    if audio[0].get("mask_asset") or audio[0].get("stem", "mix") != "mix":
        raise CompilationError("native continuation has no independent audio mask or stem binding")
    for reference in value["references"]:
        if reference["purpose"] == "audio":
            raise CompilationError("native reference slots are image references; audio references are unsupported")
    return source_end, float(duration)


def _compile_manifest(
    *,
    request: H3Request,
    destination: Path,
    resource_root: Path,
    workflow_inputs: dict[str, Any],
    asset_bindings: Mapping[str, Path],
    capabilities: Mapping[str, Any],
    limitations: list[str],
    asset_lineage: Mapping[str, Any] | None = None,
    continuation_timing: Mapping[str, Any] | None = None,
    profile_id: str = _PROFILE_ID,
    extra_manifest: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    from .generation import DEFAULT_SIZE

    public_generation = capabilities.get("public_generation")
    if not isinstance(public_generation, Mapping):
        raise CompilationError("selected H3 graph is missing its sealed public generation contract")
    selectors = public_generation.get("selectors")
    if not isinstance(selectors, list) or not selectors:
        raise CompilationError("sealed H3 generation contract must declare at least one public selector")
    frozen = _copy_workflow_bundle(resource_root, destination / "workflow-bundle")
    managed_path = destination / "managed-assets.zip"
    asset_manifest = (_write_asset_bundle(
        managed_path, asset_bindings, workflow_inputs=workflow_inputs, lineage=asset_lineage,
    ) if asset_bindings else None)
    graph_identity = {name: {"path": str(frozen[name]), "sha256": _sha256(frozen[name])} for name in sorted(frozen)}
    manifest: dict[str, Any] = {
        "schema_version": 1,
        "kind": "h3_av_compilation",
        "status": "compiled",
        "profile": profile_id,
        "request_digest": request.digest,
        "size": dict(request.value.get("canvas") or {"width": DEFAULT_SIZE[0], "height": DEFAULT_SIZE[1]}),
        "workflow": graph_identity,
        "workflow_inputs": workflow_inputs,
        "capabilities": dict(capabilities),
        "limitations": limitations,
    }
    if asset_manifest is not None:
        manifest["managed_assets"] = {"path": str(managed_path), "sha256": _sha256(managed_path), "manifest": asset_manifest}
    if extra_manifest:
        manifest.update(dict(extra_manifest))
    if continuation_timing is not None:
        manifest["continuation_timing"] = dict(continuation_timing)
    digest_payload = {
        **{key: value for key, value in manifest.items() if key not in {"workflow", "managed_assets", "compilation_digest"}},
        "workflow": {name: {"sha256": value["sha256"]} for name, value in graph_identity.items()},
        **({"managed_assets": {"sha256": manifest["managed_assets"]["sha256"], "manifest": asset_manifest}} if asset_manifest is not None else {}),
    }
    manifest["compilation_digest"] = hashlib.sha256(_canonical_bytes(digest_payload)).hexdigest()
    manifest_path = destination / "compilation.json"
    manifest_path.write_text(json.dumps(manifest, indent=2, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8")
    manifest["manifest_path"] = str(manifest_path)
    return manifest


def _v1_native_settings(overrides: Mapping[str, Any]) -> dict[str, Any]:
    return _settings(v1_native_settings(overrides))


def _compile_native(request: H3Request, assets: Mapping[str, Path], destination: Path) -> dict[str, Any]:
    source_end, output_duration = _require_native(request)
    try:
        timing = plan_continuation(
            source_end=source_end,
            output_duration=output_duration,
        )
    except ContinuationTimingError as exc:
        raise CompilationError(str(exc)) from exc
    bindings, asset_binding = _asset_bindings(request, assets)
    reference_count = len(request.value["references"])
    if reference_count > 2:
        raise CompilationError("the selected Seitanism graph has two image-reference slots; more references cannot be bound")
    resource_root = _NATIVE_WORKFLOW if reference_count == 0 else _REFERENCE_WORKFLOW
    settings = _v1_native_settings(request.value["overrides"])
    managed = dict(bindings)
    if "source_video" not in managed:
        raise CompilationError("source video is missing from the managed asset bundle")
    destination.mkdir(parents=True, exist_ok=True)
    asset_manifest = _write_asset_bundle(destination / "managed-assets.zip", managed)
    members = _member_by_binding(asset_manifest)
    workflow_inputs: dict[str, Any] = {
        "model": request.value["overrides"].get("model", _DEFAULTS["model"]),
        "seed": request.value["overrides"].get("seed", _DEFAULTS["seed"]),
        "steps": request.value["overrides"].get("steps", _DEFAULTS["steps"]),
        "prompt": _request_dialogue_prompt(request),
        # The graph duration controls raw H3 latent length. Its first 39
        # frames are preserved AV context, so the requested suffix alone can
        # produce a fully preserved no-op. Ask for enough raw capacity and
        # trim the H3 block-rounding tail during composition.
        "duration": timing.workflow_duration,
        "source_start": 0.0,
        "source_frames": timing.source_frames,
        "source_video": members["source_video"],
    }
    if reference_count:
        first = members[asset_binding[request.value["references"][0]["asset"]]]
        second = members[asset_binding[request.value["references"][1]["asset"]]] if reference_count == 2 else first
        workflow_inputs.update({"reference_0": first, "reference_1": second})
    return _compile_manifest(
        request=request,
        destination=destination,
        resource_root=_continuation_bundle(_pack_root() / resource_root, destination / "continuation-bundle", settings),
        workflow_inputs=workflow_inputs,
        asset_bindings=managed,
        capabilities={"operation": "continue", "prompt": "bound", "references": reference_count, "reference_capacity": 2, "video_mask": "full-frame generated suffix only", "audio_mask": "generated suffix only", "source_range": "bound to 24fps loader frame cap", "output_duration": "exact after deterministic tail trim", "output_contract": "muxed_av_full_timeline", "public_generation": {"modality": "video", "selectors": [{"selector": "main-0", "ordinal": 0, "variant_key": "original", "required": True}], "internal_outputs": []}, "overrides": ["model", "seed", "steps", "sampler", "guidance", "turbo_lora", "scheduler", "cfg", "video_shift", "audio_shift"]},
        extra_manifest={"effective_settings": settings},
        limitations=["continuation is full-frame only; spatial continuation masks are not present in the Seitanism graph", "reference slots are image guidance only and support at most two references", "H3 raw lengths are quantized to 5 + 17k frames; excess generated tail frames are removed during composition"],
        continuation_timing=timing.to_dict(),
    )


def _compile_lanpaint(
    request: H3Request,
    assets: Mapping[str, Path],
    destination: Path,
    *,
    profile_id: str = _PROFILE_ID,
    native_v2_branch: str | None = None,
) -> dict[str, Any]:
    _require_lanpaint(request)
    bindings, asset_binding = _asset_bindings(request, assets, include_masks=True)
    resource_root = _pack_root() / _LANPAINT_WORKFLOW
    full_mask = resource_root / "mask_full_frame.png"
    preserve_mask = resource_root / "mask_preserve.png"
    if not full_mask.is_file() or not preserve_mask.is_file():
        raise CompilationError("packaged LanPaint mask resources are missing")
    bindings["mask_full_frame"] = full_mask
    bindings["mask_preserve"] = preserve_mask
    keyframes, audio_intervals, schedule = _lanpaint_masks(request, asset_binding=asset_binding, internal_full_frame="mask_full_frame", internal_preserve="mask_preserve")
    asset_manifest = _write_asset_bundle(destination / "managed-assets.zip", bindings)
    members = _member_by_binding(asset_manifest)
    workflow_inputs = {
        "model": request.value["overrides"].get("model", "minimax_h3_fl2va_pruned_fp8_scaled.safetensors"),
        "steps": request.value["overrides"].get("steps", 20),
        "seed": request.value["overrides"].get("seed", 0),
        "prompt": _request_dialogue_prompt(request),
        "duration": float(request.value["output"]["duration"]),
        "source_video": members["source_video"],
        "mask_keyframes": json.dumps({str(k): members.get(v, v) for k, v in json.loads(keyframes).items()}, separators=(",", ":")),
        "audio_intervals": audio_intervals,
    }
    capabilities = {"operation": "edit", "prompt": "bound", "source_range": request.value["source"]["range"], "output_duration": float(request.value["output"]["duration"]), "video_mask": "LanPaint frame keyframes", "audio_mask": "independent sample intervals", "references": 0, "output_contract": "separate_av_full_timeline", "public_generation": {"modality": "video", "selectors": [{"selector": "main-0", "ordinal": 0, "variant_key": "original", "required": True}], "internal_outputs": ["audio"]}, "overrides": ["model", "seed", "steps"]}
    extra_manifest = None
    if native_v2_branch is not None:
        capabilities.update({
            "native_v2_branch": native_v2_branch,
            "source_binding": "source_video",
            "edit_binding": ["mask_keyframes", "audio_intervals"],
        })
        extra_manifest = {"branch": native_v2_branch}
    result = _compile_manifest(
        request=request,
        destination=destination,
        resource_root=resource_root,
        workflow_inputs=workflow_inputs,
        asset_bindings=bindings,
        capabilities=capabilities,
        limitations=["regional masks must be supplied image masks; rectangle, polygon, and semantic regions are not rasterized", "source-backed edits use source.range=[0, output.duration] because LanPaint has no arbitrary source-window input", "audio stems and audio mask assets require a separator graph"],
        profile_id=profile_id,
        extra_manifest=extra_manifest,
    )
    result["mask_schedule"] = schedule
    return result


# Assumes white-on-black grayscale masks (white = edited region). Manager
# decision; revisit if the real masks carry the region in alpha.
_MASK_CHANNEL = "red"


def _bounded_edit_mask(path: Path, *, kind: str, frames: int, during: tuple[int, int], destination: Path) -> Path:
    """Bound spatial permissions to the edit interval before the existing loader.

    This is mask preprocessing, not another sampling or execution path. FFV1
    retains exact mask pixels; bitexact flags make the sealed asset repeatable.
    """
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        raise CompilationError("bounded native edit masks require ffmpeg")
    target = destination / "bounded-mask.mkv"
    start, end = during
    inputs = ["-loop", "1", "-framerate", "24"] if kind == "image" else []
    try:
        subprocess.run([
            ffmpeg, "-v", "error", "-y", "-fflags", "+bitexact", *inputs, "-i", str(path),
            "-vf", f"drawbox=x=0:y=0:w=iw:h=ih:color=black:t=fill:enable='lt(n,{start})+gte(n,{end})'",
            "-frames:v", str(frames), "-an", "-fflags", "+bitexact", "-map_metadata", "-1", "-c:v", "ffv1",
            "-flags:v", "+bitexact", "-threads", "1", "-level", "3", "-pix_fmt", "gbrp" if kind == "video" else "gray", str(target),
        ], check=True, capture_output=True, timeout=120)
    except (OSError, subprocess.SubprocessError) as exc:
        raise CompilationError(f"cannot bound native edit mask to its interval: {exc}") from exc
    return target


def _combined_strength_mask(grants: list[tuple[Path, str, tuple[int, int], float, str]], *, frames: int, destination: Path, size: tuple[int, int]) -> Path:
    """Rasterize max grant strength at 8-bit precision into a lossless video."""
    from PIL import Image, ImageChops

    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise CompilationError("regions per pass: combined masks require ffmpeg")
    output = destination / "sampler-strength-mask.mkv"
    width, height = size
    readers: list[subprocess.Popen[bytes] | None] = []
    static: list[Any] = []
    for path, kind, _, _, _ in grants:
        if kind == "image":
            with Image.open(path) as image:
                static.append(image.convert("RGB").getchannel("R"))
            readers.append(None)
        else:
            static.append(None)
            readers.append(subprocess.Popen([ffmpeg, "-v", "error", "-i", str(path),
                "-f", "rawvideo", "-pix_fmt", "rgb24", "-"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL))
    writer = None
    if len(grants) > 1:
        writer = subprocess.Popen([ffmpeg, "-v", "error", "-y", "-f", "rawvideo", "-pix_fmt", "gray",
            "-s", f"{width}x{height}", "-r", "24", "-i", "-", "-frames:v", str(frames), "-an", "-c:v", "ffv1",
            "-threads", "1", "-level", "3", "-pix_fmt", "gray", str(output)], stdin=subprocess.PIPE, stderr=subprocess.DEVNULL)
    survived = [False] * len(grants)
    try:
        for frame in range(frames):
            combined = Image.new("L", size)
            for index, (path, kind, (start, end), strength, name) in enumerate(grants):
                if kind == "video":
                    reader = readers[index]
                    if reader is None or reader.stdout is None:
                        raise CompilationError(f"grant {name} mask reader is unavailable")
                    data = reader.stdout.read(width * height * 3)
                    if len(data) != width * height * 3:
                        raise CompilationError(f"grant {name} mask video is short or has the wrong dimensions")
                    if not data[::3] == data[1::3] == data[2::3]:
                        raise CompilationError(f"grant {name} mask video frame {frame}: Color mask channels disagree")
                    support = Image.frombytes("RGB", size, data).getchannel("R")
                    if any(value not in (0, 255) for _, value in support.getcolors(maxcolors=256)):
                        raise CompilationError(f"grant {name} mask red permission must be binary (0 or 255)")
                else:
                    support = static[index]
                if not start <= frame < end or strength == 0:
                    continue
                weight = support.point(lambda pixel: round(pixel * strength)) if writer else support
                if not survived[index]:
                    # The pinned node samples bilinearly with align_corners=False
                    # at 16x reduction: each token samples these four centres.
                    pixels = weight.tobytes()
                    survived[index] = any(
                        any(pixels[(y + dy) * width + 7 + dx:(y + dy + 1) * width:16])
                        for y in range(7, height - 1, 16) for dy in (0, 1) for dx in (0, 1)
                    )
                if writer:
                    combined = ImageChops.lighter(combined, weight)
            if writer:
                if writer.stdin is None:
                    raise CompilationError("regions per pass: mask writer is unavailable")
                writer.stdin.write(combined.tobytes())
            elif grants[0][1] != "video" and (survived[0] or grants[0][3] == 0):
                break
        if writer:
            if writer.stdin is None:
                raise CompilationError("regions per pass: mask writer is unavailable")
            writer.stdin.close()
            if writer.wait() != 0:
                raise CompilationError("regions per pass: could not encode sampler strength mask")
    except (OSError, BrokenPipeError) as exc:
        raise CompilationError(f"regions per pass: cannot rasterize sampler masks: {exc}") from exc
    finally:
        for reader in readers:
            if reader is not None:
                if reader.stdout:
                    reader.stdout.close()
                reader.terminate()
                reader.wait()
        if writer is not None and writer.poll() is None:
            writer.kill()
            writer.wait()
    for index, (_, _, _, strength, name) in enumerate(grants):
        if strength > 0 and not survived[index]:
            raise CompilationError(f"grant {name} vanishes on the model grid")
    return output


def _audio_time_mask(grants: list[tuple[int, int, float]], fixed: list[tuple[int, int]], *,
                     frames: int, destination: Path) -> tuple[Path, list[float], list[float]]:
    """Encode per-frame mean strengths as lossless 16-bit RGB FFV1.

    Each 24 fps frame covers exactly 2000 samples at 48 kHz. Fixed audio has
    priority, generated overlaps use the maximum strength, and the internal
    H3 padding has zero generation weight. Quantization is 1/65535.
    """
    import struct
    requested = []
    quantized = []
    raw = bytearray()
    for frame in range(frames):
        first, last = frame * 2000, (frame + 1) * 2000
        edges = {first, last}
        for start, end, _strength in grants:
            if start < last and end > first:
                edges.update((max(first, start), min(last, end)))
        for start, end in fixed:
            if start < last and end > first:
                edges.update((max(first, start), min(last, end)))
        ordered = sorted(edges)
        weighted = 0.0
        for start, end in zip(ordered, ordered[1:]):
            if any(a < end and b > start for a, b in fixed):
                continue
            weight = max((strength for a, b, strength in grants if a < end and b > start), default=0.0)
            weighted += (end - start) * weight
        value = weighted / 2000
        code = round(value * 65535)
        requested.append(value)
        quantized.append(code / 65535)
        raw.extend(struct.pack("<HHH", code, code, code) * 64)
    output = destination / "audio-time-mask.mkv"
    command = ["ffmpeg", "-v", "error", "-y", "-f", "rawvideo", "-pixel_format", "rgb48le",
               "-video_size", "8x8", "-framerate", "24", "-i", "-", "-fflags", "+bitexact",
               "-flags:v", "+bitexact", "-c:v", "ffv1",
               "-pix_fmt", "gbrp16le", str(output)]
    try:
        subprocess.run(command, input=bytes(raw), check=True, capture_output=True)
        decoded = subprocess.run(["ffmpeg", "-v", "error", "-i", str(output), "-pix_fmt", "rgba64le",
                                  "-f", "rawvideo", "-"], check=True, capture_output=True).stdout
    except (OSError, subprocess.SubprocessError) as exc:
        raise CompilationError(f"could not encode or decode the managed audio mask: {exc}") from exc
    if len(decoded) != frames * 8 * 8 * 8:
        raise CompilationError("managed audio mask frame count does not match the target")
    for frame, value in enumerate(quantized):
        pixels = decoded[frame * 512:(frame + 1) * 512]
        expected = round(value * 65535)
        if any(struct.unpack_from("<H", pixels, pixel * 8)[0] != expected for pixel in range(64)):
            raise CompilationError(f"managed audio mask frame {frame} failed lossless red-channel verification")
    return output, requested, quantized


def _resample_audio_mask(values: list[float], ticks: int) -> list[float]:
    """Match torch linear interpolation with align_corners=False."""
    result = []
    for tick in range(ticks):
        position = max(0.0, min(len(values) - 1, (tick + 0.5) * len(values) / ticks - 0.5))
        left = int(position)
        right = min(left + 1, len(values) - 1)
        weight = position - left
        result.append(values[left] * (1 - weight) + values[right] * weight)
    return result


def _prepare_source_grants(request: H3Request, assets: Mapping[str, Path], destination: Path, *,
                           spec: Any, passes: Any, video_passes: list[Any], audio_passes: list[Any],
                           operation: Any, frame_load_cap: int, canvas_size: tuple[int, int],
                           preparation: Mapping[str, Any] | None) -> dict[str, Any]:
    """Materialize only source context and grant artifacts; never build or sample."""
    from .compose import CompositionError, probe_mask
    from .generation import generation_timing
    from .spec import Region
    from .static_regions import resolve_static_region

    source = spec.source
    source_id = source.asset
    references_by_name = {item.name: item for item in spec.refs}
    # Resolve each static grant once at the request canvas for both consumers.
    regions = {region.name: region for region in spec.regions}
    destination.mkdir(parents=True, exist_ok=True)
    grant_masks = []
    for index, item in enumerate(video_passes):
        grant = item.operation
        region = regions[grant.region] if grant.region else Region("full-frame", box=(0, 0, *canvas_size), canvas=canvas_size)
        mask_kind = "image"
        if region.mask_asset:
            if region.mask_asset not in assets:
                raise CompilationError(f"native masked edit mask {region.mask_asset!r} is missing from preparation")
            try:
                mask_info = probe_mask(assets[region.mask_asset], mask_id=region.mask_asset)
            except CompositionError as exc:
                raise CompilationError(str(exc)) from exc
            mask_kind = str(mask_info["kind"])
            if mask_kind == "video":
                from .compose import _probe, _video_dimensions
                mask_width, mask_height = _video_dimensions(_probe(assets[region.mask_asset]), role="mask")
                if (mask_width, mask_height) != canvas_size:
                    raise CompilationError(
                        f"native masked edit mask video {region.mask_asset!r} is {mask_width}x{mask_height}; "
                        f"expected {canvas_size[0]}x{canvas_size[1]}"
                    )
                if region.threshold is not None:
                    raise CompilationError("thresholded moving masks are not supported by native masked edit")
                if int(mask_info["frames"]) != frame_load_cap:
                    raise CompilationError(f"native masked edit mask video {region.mask_asset!r} has {mask_info['frames']} frames; the source window loads {frame_load_cap}")
                mask_path = assets[region.mask_asset]
        if mask_kind == "image":
            try:
                resolved = resolve_static_region(region, width=canvas_size[0], height=canvas_size[1], assets=assets, authored_canvas=True,
                    polarity="black_preserve_white_edit" if region.mask_asset else None, threshold=region.threshold)
            except H3RequestError as exc:
                raise CompilationError(str(exc)) from exc
            mask_path = destination / ("resolved-mask.png" if index == 0 else f"resolved-mask-{index}.png")
            mask_path.write_bytes(resolved.mask_png)
        interval = (round(grant.during[0] * 24), round(grant.during[1] * 24))
        grant_masks.append((mask_path, mask_kind, interval, grant.strength, f"{source.occurrence_id or source_id}.edit[{index}]"))
    during = (round(operation.during[0] * 24), round(operation.during[1] * 24))
    static_union = len(grant_masks) > 1 and all(
        kind == "image" and (interval, strength) == (during, operation.strength)
        for _, kind, interval, strength, _ in grant_masks
    )
    sampler_strength = operation.strength
    if static_union:
        from PIL import Image, ImageChops

        union = Image.new("L", canvas_size)
        for path, _, _, _, _ in grant_masks:
            with Image.open(path) as raster:
                union = ImageChops.lighter(union, raster.convert("L"))
        first_path, *details = grant_masks[0]
        first_raster = destination / "resolved-mask-0.png"
        first_path.replace(first_raster)
        grant_masks[0] = (first_raster, *details)
        mask_path, mask_kind = first_path, "image"
        union.save(mask_path, format="PNG")
        _combined_strength_mask([(mask_path, mask_kind, during, sampler_strength, "static mask union")],
                                frames=frame_load_cap, destination=destination, size=canvas_size)
    elif len(grant_masks) > 1:
        mask_path = _combined_strength_mask(grant_masks, frames=frame_load_cap, destination=destination, size=canvas_size)
        mask_kind = "video"
        sampler_strength = 1.0
    else:
        _combined_strength_mask(grant_masks, frames=frame_load_cap, destination=destination, size=canvas_size)
        mask_path, mask_kind, _, _, _ = grant_masks[0]
    if (len(grant_masks) == 1 or static_union) and during != (0, frame_load_cap):
        mask_path = _bounded_edit_mask(mask_path, kind=mask_kind, frames=frame_load_cap,
                                       during=during, destination=destination)
        mask_kind = "video"
        # Validate the exact transformed bytes that the managed graph receives.
        _combined_strength_mask([(mask_path, mask_kind, (0, frame_load_cap), sampler_strength, grant_masks[0][4])],
                                frames=frame_load_cap, destination=destination, size=canvas_size)
    mask_binding = "video_mask_0" if mask_kind == "video" else "mask_0"
    source_path = assets[source_id]
    still_source = request.value.get("version") == 2 and any(
        item.get("role") == "timeline" and item.get("modality") == "image" for item in request.value["media"])
    implicit_still_grant = still_source and not any(
        item.get("role") == "timeline" and any(edit.get("stream") == "video" for edit in item.get("edit", []))
        for item in request.value["media"])
    if still_source:
        source_path = destination / "prepared-still-source.mkv"
        command = ["ffmpeg", "-v", "error", "-y", "-loop", "1", "-framerate", "24", "-i", str(assets[source_id]),
                   "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo",
                   "-vf", f"scale={canvas_size[0]}:{canvas_size[1]}:flags=lanczos,format=gbrp",
                   "-frames:v", str(frame_load_cap), "-t", str(float(spec.duration)), "-fflags", "+bitexact",
                   "-flags:v", "+bitexact", "-flags:a", "+bitexact", "-c:v", "ffv1", "-pix_fmt", "gbrp",
                   "-c:a", "pcm_s16le", str(source_path)]
        try:
            subprocess.run(command, check=True, capture_output=True)
        except (OSError, subprocess.SubprocessError) as exc:
            raise CompilationError(f"could not prepare timeline still source: {exc}") from exc
    bindings: dict[str, Path] = {"source_video": source_path, mask_binding: mask_path}
    generated_audio = []
    fixed_audio_spans = []
    fixed_replacements = []
    for item in audio_passes:
        audio_op = item.operation
        span: tuple[int, int] = (
            int(audio_op.during[0] * 48000),
            int(audio_op.during[1] * 48000),
        )
        if audio_op.refs:
            if len(audio_op.refs) != 1 or references_by_name[audio_op.refs[0]].use != "replacement":
                raise CompilationError("an audio guide must identify exactly one fixed replacement occurrence")
            fixed_audio_spans.append(span)
            fixed_replacements.append((audio_op, references_by_name[audio_op.refs[0]]))
        else:
            generated_audio.append((*span, audio_op.strength))
    requested_audio_grants = []
    for item in passes:
        audio_op = item.operation
        if audio_op.stream != "audio":
            continue
        requested_audio_grants.append({
            "samples": [int(value * 48000) for value in audio_op.during],
            "strength": audio_op.strength,
            "use": "fixed" if audio_op.refs else "generated",
            "occurrences": [references_by_name[name].occurrence_id for name in audio_op.refs],
        })
    # The prepared schedule includes implicit generation for missing source audio.
    # Explicit grants retain their requested strength; implicit spans use full strength.
    schedule = (preparation or {}).get("mask_schedule", {}).get("audio", {})
    scheduled = schedule.get("generated_intervals") if isinstance(schedule, Mapping) else None
    if scheduled is not None:
        effective = []
        for start, end in scheduled:
            first, last = round(float(start) * 48000), round(float(end) * 48000)
            points = sorted({first, last,
                             *(max(first, min(last, x)) for a, b, _ in generated_audio for x in (a, b)),
                             *(max(first, min(last, x)) for a, b in fixed_audio_spans for x in (a, b))})
            for a, b in zip(points, points[1:]):
                if a < b and not any(x <= a and b <= y for x, y in fixed_audio_spans):
                    strength = max((strength for x, y, strength in generated_audio if x <= a and b <= y), default=1.0)
                    effective.append((a, b, strength))
        generated_audio = effective
    total_audio_samples = int(spec.duration * 48000)
    edges = sorted({0, total_audio_samples,
                    *(point for start, end, _ in generated_audio for point in (start, end)),
                    *(point for start, end in fixed_audio_spans for point in (start, end))})
    expected_audio_spans = []
    for first, last in zip(edges, edges[1:]):
        owner = "fixed" if any(a <= first and last <= b for a, b in fixed_audio_spans) else (
            "generated" if any(a <= first and last <= b for a, b, _ in generated_audio) else "source")
        expected_audio_spans.append({"samples": [first, last], "source": owner})
    audio_mask_values = None
    if generated_audio:
        try:
            raw_frames = generation_timing(spec.duration)["raw_frames"]
        except ValueError as exc:
            raise CompilationError(str(exc)) from exc
        mask_grants = [(0, raw_frames * 2000, 1.0)] if still_source else generated_audio
        path, requested_mask, decoded_mask = _audio_time_mask(mask_grants, fixed_audio_spans,
                                                               frames=raw_frames, destination=destination)
        bindings["audio_time_mask"] = path
        audio_mask_values = {"format": "FFV1 gbrp16le 8x8 uniform RGB, red channel", "precision": "1/65535",
                             "requested_frame_values": requested_mask, "decoded_frame_values": decoded_mask,
                             "resampled_40hz": _resample_audio_mask(decoded_mask, round(raw_frames * 40 / 24)),
                             "padding": "generated" if still_source else "keep"}
    replacement_audio = None
    if fixed_replacements:
        from .compose import _exact_audio_for_request
        prepared = preparation or {"request": request.value, "assets": [
            {"asset": name, "path": str(path), "status": "resolved"} for name, path in assets.items()]}
        try:
            exact = _exact_audio_for_request(prepared, source=assets[source_id], generated=assets[source_id],
                                             destination=destination / "source-with-fixed-audio.wav",
                                             duration=float(spec.duration), source_offset=float(source.range[0]),
                                             pre_splice_only=True)
        except CompositionError as exc:
            raise CompilationError(str(exc)) from exc
        if exact is None:
            raise CompilationError("fixed replacement audio has no prepared PCM")
        bindings["source_audio_prepared"] = exact[0]
        if len(fixed_replacements) == 1:
            audio_op, replacement = fixed_replacements[0]
            replacement_audio = {
                "asset": replacement.asset,
                "binding": "source_audio_prepared",
                "media_range_seconds": (
                    [float(point) for point in replacement.range] if replacement.range is not None else None
                ),
                "during_seconds": [float(point) for point in audio_op.during],
                "clip_trim": "first delivery-length samples of the selected PCM",
                "spliced_over": "during_seconds",
                "source_window_seconds": frame_load_cap / 24,
                "audio_strength": 0,
                "length_check": "decoded_pcm",
            }
    if scheduled is not None and not schedule.get("baseline_intervals") and not still_source:
        # H3's video loader requires audio even when the original has none.
        # This managed input is model context only; composition retains the original.
        model_source = destination / "prepared-silent-source.mkv"
        command = ["ffmpeg", "-v", "error", "-y", "-i", str(source_path),
                   "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo",
                   "-map", "0:v:0", "-map", "1:a:0", "-c:v", "ffv1", "-c:a", "pcm_s16le",
                   "-fflags", "+bitexact", "-flags:v", "+bitexact", "-flags:a", "+bitexact",
                   "-frames:v", str(round(float(source.range[1]) * 24)),
                   "-t", str(float(source.range[1])), str(model_source)]
        try:
            subprocess.run(command, check=True, capture_output=True)
        except (OSError, subprocess.SubprocessError) as exc:
            raise CompilationError(f"could not prepare silent timeline source: {exc}") from exc
        bindings["source_video"] = model_source
    return {
        "grant_masks": grant_masks,
        "during": during,
        "static_union": static_union,
        "sampler_strength": sampler_strength,
        "mask_path": mask_path,
        "mask_kind": mask_kind,
        "mask_binding": mask_binding,
        "bindings": bindings,
        "requested_audio_grants": requested_audio_grants,
        "scheduled": scheduled,
        "expected_audio_spans": expected_audio_spans,
        "audio_mask_values": audio_mask_values,
        "replacement_audio": replacement_audio,
        "implicit_still_grant": implicit_still_grant,
    }


def _compile_native_masked_edit(
    request: H3Request, assets: Mapping[str, Path], destination: Path, *, branch: str,
    preparation: Mapping[str, Any] | None = None,
    controls_resolved: bool = False,
) -> dict[str, Any]:
    """Compile a regional source-backed edit to native H3 nodes (no LanPaint).

    The source window is encoded by H3V2VGranularFractionalDenoise in spatial
    mode (selected inside strength, outside=0, audio_strength=0, crop disabled)
    between the target latent and the sampler. Bounded mask frames encode the
    edit interval; composition still owns preservation and exact tail trimming.
    """
    from vibecomfy.model_assets import resolve_referenced_assets
    from vibecomfy.security.provenance import Provenance
    from vibecomfy.workflow_bundle import emit_bundle

    from .compose import CompositionError, probe_mask
    from .generation import (
        CHARACTER_SWAP_SHA256,
        LIMITS,
        build_generation_workflow,
        generation_inputs_from_bindings,
        generation_timing,
    )
    from .spec import Region, canonical_spec
    from .static_regions import resolve_static_region

    try:
        spec = canonical_spec(request)
    except H3RequestError as exc:
        raise CompilationError(str(exc)) from exc
    settings = spec.settings
    from .generation import DEFAULT_SIZE
    request_canvas = request.value.get("canvas") or {}
    canvas_size = (request_canvas.get("width", DEFAULT_SIZE[0]), request_canvas.get("height", DEFAULT_SIZE[1]))
    adapter = settings.get("adapter")
    if adapter:
        from .generation import character_swap_asset_sha256
        if (adapter.get("id") not in LIMITS["LoRA"]["adapters"]
                or settings["model"] not in LIMITS["LoRA"]["adapter_models"].get(adapter.get("id"), [])):
            raise CompilationError("Character Swap adapter requires the Ref2VA base model")
        for item in request.value["media"]:
            for edit in item.get("edit", []):
                rectangle = edit.get("mask", {}).get("rectangle")
                rectangle_limit = LIMITS["LoRA"]["limits"]["character_swap_mask_rectangle"]["value"]
                if rectangle is not None and rectangle_limit == "integer pixel coordinates" and any(not float(value).is_integer() for value in rectangle):
                    raise CompilationError(f"Character Swap mask rectangle requires {rectangle_limit}")
        adapter_sha256 = character_swap_asset_sha256()
    passes = spec.sampling_passes()
    if request.value.get("version") != 2 and len(passes) != 1:
        raise CompilationError("native masked edit requires exactly one modifying video operation")
    video_passes = [p for p in passes if p.operation.stream == "video"]
    audio_passes = [p for p in passes if p.operation.stream == "audio" and p.operation.strength > 0]
    references_by_name = {item.name: item for item in spec.refs}
    active_passes = [p for p in video_passes if p.operation.strength > 0]
    if not controls_resolved and len(active_passes) > 1:
        seeds = {p.operation.seed if p.operation.seed is not None else settings["seed"] for p in active_passes}
        reference_sets = {_reference_port_order(tuple(p.operation.refs),
                                                {name: ref.modality for name, ref in references_by_name.items()})
                          for p in active_passes}
        if len(seeds) > 1:
            raise CompilationError("regions per pass: grants with different seeds require separate sequential passes, which this lowering cannot execute")
        if len(reference_sets) > 1:
            raise CompilationError("regions per pass: grants with different reference sets require separate sequential passes, which this lowering cannot execute")
    if not video_passes or any(p.operation.op != "regenerate" or p.operation.stream not in {"video", "audio"} for p in passes):
        raise CompilationError("native masked edit requires modifying video operations")
    operation = (active_passes or video_passes)[0].operation
    source = spec.source
    if source is None:
        raise CompilationError("native masked edit requires one bounded timeline video")
    source_id = source.asset
    if source_id not in assets:
        raise CompilationError(f"native masked edit asset {source_id!r} is missing from preparation")
    frame_load_cap = round((source.range[1] - source.range[0]) * 24)
    if frame_load_cap != round(spec.duration * 24):
        raise CompilationError("native masked edit source window must match output duration")
    contribution = _prepare_source_grants(
        request, assets, destination, spec=spec, passes=passes, video_passes=video_passes,
        audio_passes=audio_passes, operation=operation, frame_load_cap=frame_load_cap,
        canvas_size=canvas_size, preparation=preparation,
    )
    grant_masks = contribution["grant_masks"]
    during = contribution["during"]
    static_union = contribution["static_union"]
    sampler_strength = contribution["sampler_strength"]
    mask_path = contribution["mask_path"]
    mask_kind = contribution["mask_kind"]
    mask_binding = contribution["mask_binding"]
    bindings = contribution["bindings"]
    requested_audio_grants = contribution["requested_audio_grants"]
    scheduled = contribution["scheduled"]
    expected_audio_spans = contribution["expected_audio_spans"]
    audio_mask_values = contribution["audio_mask_values"]
    replacement_audio = contribution["replacement_audio"]
    implicit_still_grant = contribution["implicit_still_grant"]
    references = [references_by_name[name] for name in operation.refs]
    conditioning = None
    if request.value.get("version") == 2:
        selected = tuple(item.occurrence_id for item in references if item.occurrence_id is not None)
        conditioning, reference_bindings = _conditioning_rows(request, assets, selected=selected)
        if adapter:
            required = LIMITS["LoRA"]["limits"]["character_swap_references"]["value"]
            if (
                sum(row["modality"] == "image" for row in conditioning) < required["image"]
                or sum(row["modality"] == "video" for row in conditioning) < required["video"]
            ):
                raise CompilationError("Character Swap effective references: lowering requires at least one video and one image reference")
        bindings.update(reference_bindings)
    else:
        for index, item in enumerate(references):
            if item.asset not in assets:
                raise CompilationError(f"native masked edit reference {item.asset!r} is missing from preparation")
            bindings[f"reference_{index}"] = assets[item.asset]
    try:
        timing = generation_timing(spec.duration)
    except ValueError as exc:
        raise CompilationError(str(exc)) from exc
    prompt = spec.prompt
    seed = operation.seed if operation.seed is not None else settings["seed"]
    turbo = settings["turbo"]
    inputs = generation_inputs_from_bindings(
        references=[f"reference_{index}" for index in range(len(references))],
        prompt=prompt, frames=timing["raw_frames"], model=settings["model"],
        steps=settings["steps"], seed=seed, canvas_size=canvas_size, sampler=settings["sampler"],
        scheduler=settings["scheduler"], guidance=turbo["strength"], turbo_enabled=turbo["enabled"],
        video_shift=settings["video_shift"], audio_shift=settings["audio_shift"],
        adapter_strength=adapter["strength"] if adapter else None,
        character_swap_sha256=adapter_sha256 if adapter else CHARACTER_SWAP_SHA256,
        masked_edit={
            "source_binding": "source_video", "mask_binding": mask_binding, "mask_channel": _MASK_CHANNEL,
            "mask_kind": mask_kind, "strength": sampler_strength,
            "start_time": float(source.range[0]), "frame_load_cap": frame_load_cap,
            "audio_source_binding": "source_audio_prepared" if "source_audio_prepared" in bindings else None,
        },
    )
    if conditioning is not None:
        from dataclasses import replace
        inputs = _with_v2_intent(replace(inputs, conditioning=tuple(conditioning)), request)
        grant_records = [dict(grant) for grant in inputs.grants]
        for grant_record, mask in zip(
            (record for record in grant_records if record["stream"] == "video"),
            grant_masks,
            strict=True,
        ):
            grant_record["region_raster"] = {
                "path": str(mask[0]), "kind": mask[1], "sampler_kind": mask_kind,
                "input_binding": mask_binding, "channel": _MASK_CHANNEL,
                "sampler_strength": sampler_strength,
            }
        placed = tuple({**item, "input_binding": "source_video", "start_time": float(source.range[0]),
                        "frame_count": frame_load_cap,
                        **({"audio_input_binding": "source_audio_prepared"} if "source_audio_prepared" in bindings else {}),
                        **({"audio_mask_binding": "audio_time_mask"} if "audio_time_mask" in bindings else {})}
                       if item.get("occurrence_id") == source.occurrence_id else item
                       for item in inputs.placed)
        inputs = replace(inputs, grants=tuple(grant_records), placed=placed)
    graph = build_generation_workflow(inputs)
    return _publish_masked(graph, request, destination, context={
        "settings": settings,
        "seed": seed,
        "prompt": prompt,
        "bindings": bindings,
        "grant_masks": grant_masks,
        "implicit_still_grant": implicit_still_grant,
        "branch": branch,
        "static_union": static_union,
        "mask_kind": mask_kind,
        "conditioning": conditioning,
        "references": references,
        "during": during,
        "frame_load_cap": frame_load_cap,
        "operation": operation,
        "timing": timing,
        "replacement_audio": replacement_audio,
        "requested_audio_grants": requested_audio_grants,
        "scheduled": scheduled,
        "expected_audio_spans": expected_audio_spans,
        "audio_mask_values": audio_mask_values,
    })


def _publish_masked(graph: Any, request: H3Request, destination: Path, *,
                    context: Mapping[str, Any], active_assets: list[Any] | None = None) -> dict[str, Any]:
    """Publish source/grant evidence for an already sampled graph."""
    from vibecomfy.model_assets import resolve_referenced_assets
    from vibecomfy.security.provenance import Provenance
    from vibecomfy.workflow_bundle import emit_bundle
    from .generation import LIMITS

    settings = context["settings"]
    seed = context["seed"]
    prompt = context["prompt"]
    bindings = context["bindings"]
    grant_masks = context["grant_masks"]
    implicit_still_grant = context["implicit_still_grant"]
    branch = context["branch"]
    static_union = context["static_union"]
    mask_kind = context["mask_kind"]
    conditioning = context["conditioning"]
    references = context["references"]
    during = context["during"]
    frame_load_cap = context["frame_load_cap"]
    operation = context["operation"]
    timing = context["timing"]
    replacement_audio = context["replacement_audio"]
    requested_audio_grants = context["requested_audio_grants"]
    scheduled = context["scheduled"]
    expected_audio_spans = context["expected_audio_spans"]
    audio_mask_values = context["audio_mask_values"]
    turbo = settings["turbo"]
    if active_assets is None:
        active_assets, unresolved = resolve_referenced_assets(graph)
        if unresolved:
            raise CompilationError(f"H3 model requirements are unresolved: {unresolved!r}")
    members = _member_by_binding(facts().build_asset_manifest(bindings))
    active_index = 0
    for permission_path, kind, _, strength, _ in grant_masks:
        if strength <= 0:
            continue
        if kind == "image" and not implicit_still_grant:
            bindings[f"permission_mask_{active_index}"] = permission_path
        active_index += 1
    destination.mkdir(parents=True, exist_ok=True)
    workflow_resource = destination / "native-masked-edit-bundle"
    emit_bundle(graph, workflow_resource / "workflow.py", provenance=Provenance.AGENT_AUTHORED)
    (workflow_resource / "source.json").write_text(json.dumps({
        "kind": "authored_h3_native_masked_edit",
        "node": "H3V2VGranularFractionalDenoise",
        "comfy_commit": facts().comfy_commit(),
    }, sort_keys=True) + "\n", encoding="utf-8")
    workflow_inputs: dict[str, Any] = {
        "model": settings["model"], "steps": settings["steps"], "seed": seed,
        "sampler": settings["sampler"], "scheduler": settings["scheduler"], "prompt": prompt, **members,
    }
    if turbo["enabled"]:
        workflow_inputs["guidance"] = turbo["strength"]
    return _compile_manifest(
        request=request, destination=destination, resource_root=workflow_resource,
        workflow_inputs=workflow_inputs, asset_bindings=bindings,
        capabilities={
            "operation": "transform", "native_v2_branch": branch,
            "source_binding": "source_video",
            "mask_binding": (
                f"union of {len(grant_masks)} static image masks (per-pixel max), bounded to one shared interval"
                if static_union else "per-frame video mask"
                if mask_kind == "video"
                else "mask_0 (static image, spatial, crop disabled, channel " + _MASK_CHANNEL + ")"),
            "audio_binding": ("prepared source with fixed PCM, audio_strength=0" if "source_audio_prepared" in bindings
                              else "source_audio_from_source_video, audio_strength=0"),
            **({"replacement_audio": replacement_audio} if replacement_audio is not None else {}),
            **({"requested_audio_grants": requested_audio_grants,
                "expected_delivered_audio_spans": expected_audio_spans} if requested_audio_grants or scheduled is not None else {}),
            **({"audio_time_mask": audio_mask_values} if audio_mask_values is not None else {}),
            "references": len(conditioning) if conditioning is not None else len(references),
            "reference_order": ([next(item["asset"] for item in request.value["media"] if item["occurrence_id"] == row["occurrence"]) for row in conditioning] if conditioning is not None else [item.asset for item in references]),
            **({"conditioning": conditioning, **_conditioning_summary(conditioning)} if conditioning is not None else {}),
            **({"reference_capacity": LIMITS["reference"]["limits"]["builder_slots"]["value"]["image"]} if conditioning else {}),
            "sampler_mask_precision": "8-bit" if len(grant_masks) > 1 and not static_union else "native",
            "edit_binding": {"during_frames": list(during), "frame_load_cap": frame_load_cap,
                             "strength": operation.strength, "seed": seed, "refs": list(operation.refs)},
            "overrides": ["model", "steps", "seed", "sampler", "guidance", "turbo_lora",
                          "scheduler", "cfg", "video_shift", "audio_shift"],
            "generation_timing": timing,
            "source_frame_fit": {
                "source_window_frames": frame_load_cap,
                "internal_tail_frames": timing["trim_tail_frames"],
                "video_tail": "repeat_last_selected_frame",
                "audio_tail": "silence",
                "video_mask_tail": "preserve" if mask_kind == "video" else "broadcast_static_mask",
            },
            "output_contract": "muxed_av_full_timeline",
            "public_generation": {"modality": "video", "selectors": [
                {"selector": "main-0", "ordinal": 0, "variant_key": "original", "required": True}],
                "internal_outputs": []},
            "connected_model_assets": sorted(str(row["name"]) for row in active_assets),
        },
        limitations=[
            "native masked edit is CPU-verified only; spatial mode on ref2va plus Turbo is unproven on GPU",
            "static boxes, image masks or per-frame mask video; active regions share one reference set and one seed",
            "polygon masks and per-operation adapters are unsupported",
            "long windows use one pass without automatic chunking",
            "zero-reference requests assume MiniMaxH3ReferenceToVideo accepts no ref images (unverified)",
        ],
        profile_id="h3_av.native.v2" if request.value.get("version") == 2 else _PROFILE_ID,
        extra_manifest={"branch": branch, "effective_settings": settings},
    )




def _compile_character_swap_v2(
    request: H3Request,
    assets: Mapping[str, Path],
    destination: Path,
    *,
    branch: str,
    controls_resolved: bool = False,
) -> dict[str, Any]:
    """Compile the opt-in adapter through the current H3 AV generation path.

    Timeline sources stay in the preparation/compose/verify path. The sampling
    graph receives only the typed Character Swap references, so composition
    continues to own the exact source audio and delivery-mask permissions.
    """
    from vibecomfy.security.provenance import Provenance
    from vibecomfy.workflow_bundle import emit_bundle

    from .generation import (
        CHARACTER_SWAP_FILENAME,
        CHARACTER_SWAP_REPOSITORY,
        CHARACTER_SWAP_REVISION,
        LIMITS,
        authored_control_refusal,
        PIKA_REF2VA_FILENAME,
        build_generation_workflow,
        character_swap_asset_sha256,
        generation_inputs_from_bindings,
        generation_timing,
    )

    value = request.value
    settings = effective_settings(request)
    if branch not in {"source_free", "source_backed_v2v"}:
        raise CompilationError(f"character_swap_v1 does not support the {branch} branch")
    if settings["model"] != REF2VA_MODEL:
        raise CompilationError(f"character_swap_v1 requires Ref2VA model {REF2VA_MODEL!r}; the selected model is not changed")
    if settings.get("adapter", {}).get("id") != CHARACTER_SWAP_ID:
        raise CompilationError("character_swap_v1 route is missing its selected adapter")
    try:
        adapter_sha256 = character_swap_asset_sha256()
    except ValueError as exc:
        raise CompilationError(str(exc)) from exc

    # The existing composition engine applies temporal permissions, supports
    # supplied image masks, and preserves source audio. It cannot rasterize
    # rectangle/polygon geometry, so keep those inputs fail-closed.
    for item in value["media"]:
        if item["role"] != "timeline":
            continue
        for edit_index, edit in enumerate(item.get("edit", [])):
            refusal = authored_control_refusal("LoRA", "legacy_adapter", [edit]) if not controls_resolved else None
            if refusal:
                raise CompilationError(refusal)
            if edit.get("stream") == "video":
                mask = edit.get("mask", {})
                if mask.get("full_frame") is not True and not (
                    isinstance(mask, Mapping)
                    and isinstance(mask.get("asset"), str)
                    and mask.get("asset") in assets
                ):
                    raise CompilationError(
                        f"character_swap_v1 media[{item['occurrence_id']}].edit[{edit_index}] "
                        "requires a full_frame mask or a resolved image mask asset; "
                        "rectangle and polygon masks are not rasterized"
                    )
            if edit.get("stream") == "audio" and edit.get("channels", "all") != "all":
                raise CompilationError(
                    f"character_swap_v1 media[{item['occurrence_id']}].edit[{edit_index}] requests channel-specific audio; the current composer supports whole-stream audio intervals only"
                )

    references = [item for item in value["media"] if item["role"] == "reference" and item.get("use") != "replacement"]
    by_id = {item.get("id", item["occurrence_id"]): item["occurrence_id"] for item in references}
    all_occurrences = tuple(item["occurrence_id"] for item in references)
    guide_sets = []
    for item in value["media"]:
        if item["role"] != "timeline":
            continue
        for edit in item.get("edit", []):
            if edit.get("stream") != "video" or edit.get("action") == "preserve" or edit.get("strength", 1) == 0:
                continue
            guide_sets.append(tuple(by_id[name] for name in edit["guides"]) if "guides" in edit else all_occurrences)
    modalities = {item["occurrence_id"]: item.get("modality", "") for item in references}
    if not controls_resolved and len({_reference_port_order(guides, modalities) for guides in guide_sets}) > 1:
        raise CompilationError("regions per pass: grants with different reference sets require separate sequential passes, which this lowering cannot execute")
    selected = guide_sets[0] if guide_sets else None
    conditioning, bindings = _conditioning_rows(request, assets, selected=selected)
    minimum = LIMITS["LoRA"]["limits"]["character_swap_references"]["value"]
    if (
        sum(row["modality"] == "image" for row in conditioning) < minimum["image"]
        or sum(row["modality"] == "video" for row in conditioning) < minimum["video"]
    ):
        raise CompilationError("Character Swap effective references: lowering requires at least one video and one image reference")
    images = [row for row in conditioning if row["modality"] == "image"]
    videos = [row for row in conditioning if row["modality"] == "video"]
    video_reference_rows = [row for row in conditioning if row["modality"] == "video"]
    audio_reference_rows = [row for row in conditioning if row["modality"] == "audio"]

    try:
        timing = generation_timing(value["duration"])
    except ValueError as exc:
        raise CompilationError(str(exc)) from exc
    prompt = _native_v2_prompt(request)
    turbo = settings["turbo"]
    adapter = settings["adapter"]
    from .generation import DEFAULT_SIZE
    request_canvas = value.get("canvas") or {}
    canvas_size = (request_canvas.get("width", DEFAULT_SIZE[0]), request_canvas.get("height", DEFAULT_SIZE[1]))
    inputs = generation_inputs_from_bindings(
        references=[f"reference_{index}" for index in range(len(images))],
        video_references=video_reference_rows,
        audio_references=audio_reference_rows,
        prompt=prompt,
        frames=timing["raw_frames"],
        canvas_size=canvas_size,
        model=settings["model"],
        steps=settings["steps"],
        seed=settings["seed"],
        sampler=settings["sampler"],
        scheduler=settings["scheduler"],
        guidance=turbo["strength"],
        adapter_strength=adapter["strength"],
        turbo_enabled=turbo["enabled"],
        video_shift=settings["video_shift"], audio_shift=settings["audio_shift"],
        character_swap_sha256=adapter_sha256,
    )
    from dataclasses import replace
    inputs = _with_v2_intent(replace(inputs, conditioning=tuple(conditioning)), request)
    graph = build_generation_workflow(inputs)

    return _publish_character_swap(graph, request, bindings, destination, settings=settings,
                                   conditioning=conditioning, timing=timing, branch=branch,
                                   adapter_sha256=adapter_sha256)


def _publish_character_swap(graph: Any, request: H3Request, bindings: Mapping[str, Path],
                            destination: Path, *, settings: Mapping[str, Any],
                            conditioning: list[dict[str, Any]], timing: Mapping[str, Any],
                            branch: str, adapter_sha256: str,
                            active_assets: list[Any] | None = None) -> dict[str, Any]:
    """Publish and verify an already assembled graph; no lowering or sampling."""
    from vibecomfy.security.provenance import Provenance
    from vibecomfy.workflow_bundle import emit_bundle
    from .generation import (CHARACTER_SWAP_FILENAME, CHARACTER_SWAP_REPOSITORY,
                             CHARACTER_SWAP_REVISION, DEFAULT_SIZE, PIKA_REF2VA_FILENAME)

    value = request.value
    prompt = value["prompt"]
    turbo, adapter = settings["turbo"], settings["adapter"]
    images = [row for row in conditioning if row["modality"] == "image"]
    videos = [row for row in conditioning if row["modality"] == "video"]
    # Reconcile the declaration against connected loaders. This prevents a
    # disabled Turbo node from leaving a stale model download requirement.
    from vibecomfy.model_assets import resolve_referenced_assets

    if active_assets is None:
        active_assets, unresolved = resolve_referenced_assets(graph)
        if unresolved:
            raise CompilationError(f"H3 model requirements are unresolved: {unresolved!r}")
    declared_rows = graph.metadata.get("model_assets", [])
    declared_names = {
        str(row["name"]) for row in declared_rows if isinstance(row, Mapping) and isinstance(row.get("name"), str)
    }
    active_names = {str(row["name"]) for row in active_assets}
    requirement_rows = graph.requirements.models
    requirement_names = {
        str(row["name"]) for row in requirement_rows if isinstance(row, Mapping) and isinstance(row.get("name"), str)
    }
    if declared_names != active_names or requirement_names != active_names:
        raise CompilationError("H3 workflow model requirements do not match the connected model chain")
    assets_by_name = {str(row["name"]): dict(row) for row in active_assets}
    adapter_asset = assets_by_name.get(CHARACTER_SWAP_FILENAME)
    if adapter_asset is None or adapter_asset.get("sha256") != adapter_sha256 or adapter_asset.get("hf_revision") != CHARACTER_SWAP_REVISION:
        raise CompilationError("connected Character Swap loader does not resolve to the immutable pinned asset")
    if bool(PIKA_REF2VA_FILENAME in assets_by_name) != bool(turbo["enabled"]):
        raise CompilationError("Turbo loader and managed model requirement disagree")

    bindings_manifest = facts().build_asset_manifest(bindings)
    members = _member_by_binding(bindings_manifest)
    destination.mkdir(parents=True, exist_ok=True)
    workflow_resource = destination / "character-swap-bundle"
    emit_bundle(graph, workflow_resource / "workflow.py", provenance=Provenance.AGENT_AUTHORED)
    (workflow_resource / "source.json").write_text(json.dumps({
        "kind": "authored_h3_character_swap_adapter",
        "node": "MiniMaxH3ReferenceToVideo",
        "comfy_commit": facts().comfy_commit(),
    }, sort_keys=True) + "\n", encoding="utf-8")
    workflow_inputs: dict[str, Any] = {
        "model": settings["model"],
        "steps": settings["steps"],
        "seed": settings["seed"],
        "sampler": settings["sampler"],
        "scheduler": settings["scheduler"],
        "prompt": prompt,
        **members,
    }
    if turbo["enabled"]:
        workflow_inputs["guidance"] = turbo["strength"]
    asset_manifest = _write_asset_bundle(destination / "managed-assets.zip", bindings, workflow_inputs=workflow_inputs)
    workflow_identity = {name: {"path": str(path), "sha256": _sha256(path)} for name, path in {
        "workflow.py": workflow_resource / "workflow.py",
        "workflow.vibe.json": workflow_resource / "workflow.vibe.json",
        "source.json": workflow_resource / "source.json",
    }.items()}
    effective_configuration = {
        "schema_version": 1,
        "base_model": assets_by_name[settings["model"]],
        "adapter": {
            "id": CHARACTER_SWAP_ID,
            "repository": CHARACTER_SWAP_REPOSITORY,
            "revision": CHARACTER_SWAP_REVISION,
            "filename": CHARACTER_SWAP_FILENAME,
            "sha256": adapter_sha256,
            "strength": adapter["strength"],
            "asset": adapter_asset,
        },
        "turbo": {
            "enabled": turbo["enabled"],
            "lora": turbo["lora"],
            "strength": turbo["strength"] if turbo["enabled"] else None,
            "asset": assets_by_name.get(PIKA_REF2VA_FILENAME) if turbo["enabled"] else None,
        },
        "sampling": {key: settings[key] for key in ("steps", "seed", "sampler", "scheduler", "cfg")},
        "model_processing": {
            "attention": "comfy kitchen attention",
            "sigma_shift": {"video": settings["video_shift"], "audio": settings["audio_shift"]},
            "denoise": 1,
        },
        "connected_model_assets": [dict(row) for row in active_assets],
    }
    public_generation = {"modality": "video", "selectors": [
        {"selector": "main-0", "ordinal": 0, "variant_key": "original", "required": True}],
        "internal_outputs": []}
    manifest: dict[str, Any] = {
        "schema_version": 1,
        "kind": "h3_av_compilation",
        "status": "compiled",
        "profile": "h3_av.native.v2",
        "request_digest": request.digest,
        "size": dict(request.value.get("canvas") or {"width": DEFAULT_SIZE[0], "height": DEFAULT_SIZE[1]}),
        "workflow": workflow_identity,
        "workflow_inputs": workflow_inputs,
        "managed_assets": {"path": str(destination / "managed-assets.zip"), "sha256": _sha256(destination / "managed-assets.zip"), "manifest": asset_manifest},
        "capabilities": {
            "operation": "transform",
            "native_v2_branch": branch,
            "character_swap": {"id": CHARACTER_SWAP_ID, "strength": adapter["strength"]},
            "references": len(conditioning),
            "reference_video": len(videos),
            "reference_image": len(images),
            **_conditioning_summary(conditioning),
            "reference_tags": {modality: next(row["tag"] for row in conditioning if row["modality"] == modality) for modality in ("video", "image")},
            "conditioning": conditioning,
            "output_contract": "muxed_av_full_timeline",
            "source_audio": "preserved by existing composition permissions when a timeline video is present",
            "masks": "preserved by normalized native-v2 preparation and existing composition permissions",
            "public_generation": public_generation,
            "overrides": ["model", "steps", "seed", "sampler", "scheduler", "turbo"],
        },
        "limitations": [
            "Character Swap is opt-in; this compilation does not claim inference quality or live GPU acceptance",
            "the source timeline remains a composition baseline; reference conditioning uses the declared video and replacement image",
            "continuation, audio-only timelines, separate timeline audio, and image timeline anchors are unsupported for this adapter",
        ],
        "effective_configuration": effective_configuration,
        "generation_timing": timing,
        "branch": branch,
    }
    digest_payload = {
        **{key: item for key, item in manifest.items() if key not in {"workflow", "managed_assets", "compilation_digest"}},
        "workflow": {name: {"sha256": row["sha256"]} for name, row in workflow_identity.items()},
        "managed_assets": {"sha256": manifest["managed_assets"]["sha256"], "manifest": asset_manifest},
    }
    manifest["compilation_digest"] = hashlib.sha256(_canonical_bytes(digest_payload)).hexdigest()
    manifest_path = destination / "compilation.json"
    manifest_path.write_text(json.dumps(manifest, indent=2, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8")
    manifest["manifest_path"] = str(manifest_path)
    return manifest




def _continuation_bundle(source: Path, destination: Path, settings: Mapping[str, Any]) -> Path:
    """Emit a request-specific copy of the captured continuation graph."""
    import shutil

    from vibecomfy.security.provenance import Provenance
    from vibecomfy.workflow_bundle import emit_bundle, load_bundle

    from .generation import PIKA_REF2VA_FILENAME, _h3_locked_urls, _required_locked_url

    if not settings["turbo"]["enabled"]:
        raise CompilationError("native-v2 continuation cannot disable its Turbo loader")
    bundle = load_bundle(source / "workflow.py", trust=Provenance.USER_CONFIRMED)
    workflow = bundle.workflow.copy()
    turbo_node = workflow.nodes["935"]
    old_name = turbo_node.inputs["lora_name"]
    turbo_node.inputs.update(lora_name=PIKA_REF2VA_FILENAME, strength_model=settings["turbo"]["strength"])
    for node in workflow.nodes.values():
        if node.class_type == "KSamplerSelect":
            node.inputs["sampler_name"] = settings["sampler"]
        if node.class_type == "BasicScheduler":
            node.inputs["scheduler"] = settings["scheduler"]
        if node.class_type == "MiniMaxH3SigmaShift":
            node.inputs.update(shift_video=settings["video_shift"], shift_audio=settings["audio_shift"])
    key = "loras/" + PIKA_REF2VA_FILENAME
    locked = _h3_locked_urls()
    asset = locked[key]
    row = {"name": PIKA_REF2VA_FILENAME, "url": _required_locked_url(locked, key),
           "subdir": "loras", "sha256": asset.sha256.removeprefix("sha256:"),
           "size_bytes": asset.bytes, "hf_revision": asset.revision}
    for inventory in (workflow.requirements.models, workflow.metadata["model_assets"], workflow.metadata["requirements"]["models"]):
        inventory[:] = [row if item.get("name") == old_name else item for item in inventory]
    destination.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source / "workflow.vibe.json", destination / "workflow.vibe.json")
    shutil.copyfile(source / "source.json", destination / "source.json")
    emit_bundle(workflow, destination / "workflow.py", provenance=Provenance.AGENT_AUTHORED)
    return destination


def _compile_legacy_native_v2(
    request: H3Request, assets: Mapping[str, Path], destination: Path,
    preparation: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Bind native-v2 media semantics to existing declared Vibe inputs."""
    from .generation import authored_control_refusal
    branch = branch_for(request)
    settings = effective_settings(request)
    if settings.get("adapter", {}).get("id") == CHARACTER_SWAP_ID:
        active_video_edits = [edit for item in request.value["media"] if item["role"] == "timeline"
                              for edit in item.get("edit", []) if edit.get("stream") == "video"
                              and edit.get("action") != "preserve" and edit.get("strength", 1) > 0]
        if len({edit.get("seed", settings["seed"]) for edit in active_video_edits}) > 1:
            raise CompilationError("regions per pass: grants with different seeds require separate sequential passes, which this lowering cannot execute")
        refusal = authored_control_refusal("LoRA", "legacy_adapter", (
            edit for item in request.value["media"] if item["role"] == "timeline"
            for edit in item.get("edit", [])))
        if refusal:
            raise CompilationError(refusal)
        regional = any(edit.get("stream") == "video" and (
                           edit.get("mask", {}).get("full_frame") is not True
                           or edit.get("strength", 1) != 1 or "seed" in edit)
                       for item in request.value["media"] for edit in item.get("edit", []))
        if branch == "source_backed_v2v" and regional:
            return _compile_native_masked_edit(request, assets, destination, branch=branch, preparation=preparation)
        return _compile_character_swap_v2(request, assets, destination, branch=branch)

    if branch == "source_free":
        return _compile_generation(
            request, assets, destination, profile_id="h3_av.native.v2",
            native_v2_branch=branch, native_settings=settings,
        )

    if branch == "audio_only":
        raise CompilationError(
            "native-v2 audio-only is unsupported by the selected continuation "
            "workflow: its source_video port is video-semantic and feeds "
            "VHS_LoadVideoFFmpeg; no timeline-audio input is bound"
        )

    if branch == "source_backed_v2v":
        return _compile_native_masked_edit(request, assets, destination, branch=branch, preparation=preparation)

    return _compile_continuation_context(request, assets, destination, settings=settings)


def _compile_continuation_context(request: H3Request, assets: Mapping[str, Path], destination: Path,
                                  *, settings: Mapping[str, Any]) -> dict[str, Any]:
    """Lower a measured unchanged prefix and its uncovered suffix."""
    from .generation import LIMITS, authored_control_refusal
    branch = "extension_context"
    refusal = authored_control_refusal("place", "legacy_continuation", (
        edit for item in request.value["media"] for edit in item.get("edit", [])))
    if refusal:
        raise CompilationError(refusal)
    for item in request.value["media"]:
        if item.get("role") != "timeline":
            continue
        prefix = item.get("resolved_range")
        if item.get("modality") != "video" or not isinstance(prefix, list):
            continue
        prefix_samples = (prefix[1] - prefix[0]) * 2000
        for index, edit in enumerate(item.get("edit", [])):
            if edit.get("stream") != "audio" or edit.get("action") != "generate" or edit.get("strength", 1) == 0:
                continue
            first, last = edit["resolved"]["range"]
            # Preserve the base's admitted whole-timeline mix release without
            # changing the captured graph's source-audio policy or masks.
            whole_timeline = (first == 0 and last == int(Fraction(request.value["duration"]) * 48000)
                              and edit.get("channels", "all") == "all" and not edit.get("guides"))
            if whole_timeline:
                continue
            if edit.get("guides") or max(0, first) < min(prefix_samples, last):
                name = f"{item.get('id', item['occurrence_id'])}.edit[{index}]"
                raise CompilationError(
                    f"{name}: audio edits in a continuation prefix and fixed audio replacements "
                    "cannot use the preserved context masks. Edit the prefix in one job, verify "
                    "it, then continue that result in a second job."
                )
    destination.mkdir(parents=True, exist_ok=True)

    timelines = [item for item in request.value["media"] if item["role"] == "timeline"]
    references = [item for item in request.value["media"] if item["role"] == "reference"]
    continuation_limits = LIMITS["place"]["limits"]["continuation_references"]["value"]
    if len(references) > continuation_limits["image"]:
        raise CompilationError(f"continuation references {continuation_limits}: image-reference slots exceeded")
    if any(item.get("modality") != "image" for item in references):
        raise CompilationError("native-v2 continuation graph reference ports accept image references only")
    video_timelines = [item for item in timelines if item.get("modality") == "video"]
    if len(video_timelines) != 1:
        raise CompilationError("native-v2 continuation binding requires one timeline video asset")
    if any(item.get("modality") == "audio" for item in timelines):
        raise CompilationError("native-v2 continuation graph has no separate audio input port")
    source = video_timelines[0]
    if source["resolved_at"]["value"] != 0:
        raise CompilationError(
            "native-v2 continuation requires its timeline video at frame 0"
        )

    source_id = str(source["asset"])
    if source_id not in assets:
        raise CompilationError(f"native-v2 asset {source_id!r} is missing from preparation")
    bindings: dict[str, Path] = {"source_video": assets[source_id]}
    reference_ids: list[str] = []
    for item in references:
        asset_id = str(item["asset"])
        if asset_id not in assets:
            raise CompilationError(f"native-v2 asset {asset_id!r} is missing from preparation")
        reference_ids.append(asset_id)

    for item in request.value["media"]:
        for edit in item.get("edit", []):
            if edit.get("stream") == "video":
                mask = edit.get("mask", {})
                if not isinstance(mask, Mapping) or mask.get("full_frame") is not True:
                    raise CompilationError(
                        "native-v2 continuation graph has no declared spatial-mask input; only full_frame masks are supported"
                    )

    source_range = source.get("resolved_range")
    if not isinstance(source_range, list) or len(source_range) != 2:
        raise CompilationError(
            "native-v2 continuation requires a bounded timeline video range"
        )
    source_start = float(source["range"][0])
    source_frames = int(source_range[1]) - int(source_range[0])
    source_end = Fraction(source_frames, 24)

    try:
        timing = plan_continuation(
            source_end=source_end,
            output_duration=request.value["duration"],
        )
    except ContinuationTimingError as exc:
        raise CompilationError(str(exc)) from exc
    continuation_timing: dict[str, Any] | None = timing.to_dict()
    workflow_duration = timing.workflow_duration

    if reference_ids:
        bindings["reference_0"] = assets[reference_ids[0]]
        bindings["reference_1"] = assets[reference_ids[1] if len(reference_ids) == 2 else reference_ids[0]]
    members = _member_by_binding(facts().build_asset_manifest(bindings))
    workflow_inputs: dict[str, Any] = {
        "model": settings["model"],
        "steps": settings["steps"],
        "seed": settings["seed"],
        "prompt": _native_v2_prompt(request),
        "duration": workflow_duration,
        "source_start": source_start,
        "source_frames": source_frames,
        "source_video": members["source_video"],
    }
    if reference_ids:
        workflow_inputs.update({"reference_0": members["reference_0"], "reference_1": members["reference_1"]})
    resource_root = _REFERENCE_WORKFLOW if reference_ids else Path("workflows/native_h3_continuation")
    resource_root = _continuation_bundle(_pack_root() / resource_root, destination / "continuation-bundle", settings)
    return _compile_manifest(
        request=request,
        destination=destination,
        resource_root=_pack_root() / resource_root,
        workflow_inputs=workflow_inputs,
        asset_bindings=bindings,
        capabilities={
            "operation": "transform",
            "native_v2_branch": branch,
            "source_binding": "source_video",
            "audio_binding": "source_audio_from_source_video",
            "timing_binding": ["source_start", "source_frames", "duration"],
            "edit_binding": "full_frame through graph context",
            "mask_binding": "full_frame through graph context",
            "references": len(reference_ids),
            "reference_capacity": continuation_limits["image"],
            "output_contract": "muxed_av_full_timeline",
            "public_generation": {"modality": "video", "selectors": [
                {"selector": "main-0", "ordinal": 0, "variant_key": "original", "required": True}],
                "internal_outputs": []},
        },
        limitations=[
            "native-v2 branch binding is CPU-verifiable; model quality and GPU compatibility remain unqualified",
            "the selected continuation graph exposes no separate audio or spatial-mask port; audio-only and non-full-frame inputs fail closed",
            "raw H3 output remains internal lineage and must pass composition before publication",
        ],
        continuation_timing=continuation_timing,
        profile_id="h3_av.native.v2",
        extra_manifest={"branch": branch, "effective_settings": settings},
    )


def _native_v2_prompt(request: H3Request) -> str:
    """Keep creative text separate from preparation schedules and graph bindings."""

    return request.value["prompt"]


@dataclass(frozen=True)
class _LegacyCompileJob:
    """Temporary adapter for v1 and preparation records predating resolved jobs."""

    request: H3Request
    preparation: Mapping[str, Any] | None = None


def _validate_job_pass_controls(job: Mapping[str, Any]) -> None:
    """Resolve the one shared seed and reference set from active sealed grants."""
    modalities = {row["occurrence"]: row["modality"] for row in job["conditioning"]}
    video_references: tuple[tuple[str, ...], ...] | None = None
    reference_owner = None
    for grant in job["grants"]:
        if grant["action"] != "generate" or grant["strength"] == 0:
            continue
        if grant.get("seed") is not None and grant["seed"] != job["sampling"]["seed"]:
            raise CompilationError(f"grant {grant['id']} conflicts with the shared sampler seed")
        if grant["stream"] != "video":
            continue
        selected = tuple(row["occurrence"] for row in grant["references"])
        missing = set(selected) - set(modalities)
        if missing:
            raise CompilationError(f"grant {grant['id']} has unresolved references {sorted(missing)}")
        effective = _reference_port_order(selected, modalities)
        if video_references is not None and effective != video_references:
            raise CompilationError(f"grants {reference_owner} and {grant['id']} have different reference sets in one pass")
        video_references, reference_owner = effective, grant["id"]


def _job_lowering_inputs(job: Mapping[str, Any], bindings: Mapping[str, Any], *, continuation: bool
                         ) -> tuple[H3Request, dict[str, Path], dict[str, Any]]:
    """Project sealed integer-clock rows onto the existing lowering interfaces.

    This adapter never reads the author's request or intent. The projection is
    temporary while the lowerings shed their legacy H3Request interfaces.
    Physical locators and provenance belong to bindings, never to job intent.
    """
    from .prepare import _bound_prepared_mask, _remaining_ownership, _subtract_owned_interval

    records = bindings.get("assets")
    occurrences = bindings.get("occurrence_bindings")
    if not isinstance(records, list) or not isinstance(occurrences, list):
        raise CompilationError("job bindings require assets and occurrence_bindings arrays")
    by_asset = {row["asset"]: row for row in records}
    superseded_masks: set[str] = set()
    consumed_assets = {asset_id for row in occurrences
                       for asset_id in (row.get("asset"), row.get("prepared_asset"))
                       if asset_id is not None}
    for grant in job["grants"]:
        mask_id = (grant.get("region") or {}).get("asset")
        if mask_id is None:
            continue
        if _bound_prepared_mask(grant, by_asset) is not None:
            superseded_masks.add(mask_id)
            continue
        consumed_assets.add(mask_id)
        asset = by_asset.get(mask_id, {})
        try:
            actual = _sha256(Path(asset["path"]))
        except (OSError, KeyError, TypeError) as exc:
            raise CompilationError(f"grant {grant['id']} mask asset {mask_id!r} cannot be read") from exc
        expected = grant.get("region_sha256")
        if not isinstance(expected, str) or asset.get("sha256") != expected or actual != expected:
            raise CompilationError(f"grant {grant['id']} mask asset {mask_id!r} differs from its sealed digest")
    # A prepared permission replaces only its original mask locator. Originals
    # still used by another grant or media occurrence retain normal validation.
    assets = _asset_paths({"assets": [row for row in records
                                     if row["asset"] not in superseded_masks - consumed_assets]})
    placed = list(job["placed"])
    grants = list(job["grants"])
    conditioning = {row["occurrence"]: row for row in job["conditioning"]}
    if len(conditioning) != len(job["conditioning"]):
        raise CompilationError("resolved job has duplicate conditioning occurrences")
    seen: set[str] = set()
    media = []
    for binding in occurrences:
        occurrence = binding["occurrence"]
        if occurrence in seen:
            raise CompilationError(f"duplicate occurrence binding {occurrence!r}")
        seen.add(occurrence)
        owners = [row for row in placed if row["occurrence"] == occurrence]
        reference = conditioning.get(occurrence)
        if not owners and reference is None:
            raise CompilationError(f"occurrence {occurrence!r} has no job row")
        prepared_asset = binding.get("prepared_asset", binding["asset"])
        asset = by_asset.get(prepared_asset)
        if asset is None or prepared_asset not in assets:
            raise CompilationError(f"occurrence {occurrence!r} prepared asset is unresolved")
        if binding.get("prepared_sha256") != asset.get("sha256"):
            raise CompilationError(f"occurrence {occurrence!r} prepared bytes changed")
        row = reference if reference is not None else owners[0]
        modality = row.get("modality")
        if modality not in {"image", "video", "audio"}:
            raise CompilationError(f"occurrence {occurrence!r} has no resolved modality")
        item: dict[str, Any] = {"occurrence_id": occurrence, "id": row.get("id", occurrence),
                                "asset": prepared_asset, "modality": modality,
                                "role": "reference" if reference is not None else "timeline"}
        if reference is not None:
            item["use"] = reference.get("use", "conditioning")
            if modality == "video":
                item["audio"] = reference.get("audio", True)
        else:
            primary = next((owner for owner in owners if owner["stream"] == modality), owners[0])
            frame = primary["interval"][0] * 24 // primary["clock"]
            item.update(at={"frame": frame}, resolved_at={"unit": "frames", "value": frame},
                        hard=row.get("hard", False), edit=[])
        if modality != "image":
            clock = 48000 if modality == "audio" else 24
            track = binding.get("tracks", {}).get(modality)
            selected = (track or {}).get("range")
            offset = binding.get("prepared_offsets", {}).get(modality,
                       binding.get("prepared_local_offset", 0))
            if selected is not None:
                count = selected[1] - selected[0]
            elif owners:
                primary = next(owner for owner in owners if owner["stream"] == modality)
                count = primary["interval"][1] - primary["interval"][0]
            else:
                count = None
            if count is not None:
                item["resolved_range"] = [offset, offset + count]
                item["range"] = [Fraction(offset, clock), Fraction(offset + count, clock)]
        media.append(item)
    expected = {row["occurrence"] for row in placed} | set(conditioning)
    if expected != seen:
        raise CompilationError(f"job occurrence bindings are missing {sorted(expected - seen)}")
    by_occurrence = {item["occurrence_id"]: item for item in media}
    for grant in grants:
        item = by_occurrence.get(grant["occurrence"])
        if item is None or item["role"] != "timeline":
            raise CompilationError(f"grant {grant['id']} does not name a placed occurrence")
        clock = 48000 if grant["stream"] == "audio" else 24
        edit = {"stream": grant["stream"], "action": grant["action"],
                "during": [Fraction(value, clock) for value in grant["interval"]],
                "resolved": {"unit": "samples" if clock == 48000 else "frames", "range": list(grant["interval"])},
                "guides": [row["id"] for row in grant["references"]]}
        if grant["stream"] == "video":
            edit["mask"] = grant.get("region") or {"full_frame": True}
            prepared_mask = _bound_prepared_mask(grant, by_asset)
            if prepared_mask is not None:
                # This canonical permission was already resized/thresholded.
                edit["mask"] = {"asset": prepared_mask["asset"]}
        else:
            edit["channels"] = grant.get("channels", "all")
        if grant.get("strength_authored") or grant["strength"] != 1:
            edit["strength"] = grant["strength"]
        if grant.get("seed_authored"):
            edit["seed"] = grant["seed"]
        item["edit"].append(edit)
    settings = {**job["sampling"], "model": job["model"]["base"]}
    adapters = job["model"].get("adapters", [])
    if len(adapters) > 1:
        raise CompilationError("the current adapter lowering supports one adapter")
    if adapters:
        settings["adapter"] = adapters[0]
    value = {"version": 2, "duration": Fraction(job["canvas"]["frames"], 24),
             "canvas": {key: job["canvas"][key] for key in ("width", "height")},
             "prompt": job["prompt"], "settings": settings, "media": media,
             "continuation": continuation, "profile": "h3_av.native.v2", "output_count": 1}
    digest = bindings.get("request_digest")
    if not isinstance(digest, str) or re.fullmatch(r"[0-9a-f]{64}", digest) is None:
        raise CompilationError("job bindings require the prepared request_digest")
    request = H3Request(value=value, digest=digest)
    owners = _remaining_ownership(placed, grants)
    count = job["canvas"]["frames"] * 2000
    generated = [[0, count]]
    for owner, span in owners:
        if owner["stream"] == "audio":
            generated = _subtract_owned_interval(generated, span)
    schedule = {"branch": "extension_context" if continuation else "source_backed_v2v",
                "audio": {"baseline_intervals": [[float(Fraction(row["interval"][0], 48000)),
                                                     float(Fraction(row["interval"][1], 48000))]
                                                    for row in placed if row["stream"] == "audio"],
                          "generated_intervals": [[float(Fraction(a, 48000)), float(Fraction(b, 48000))]
                                                  for a, b in generated]}}
    return request, assets, {"request": value, "assets": records, "mask_schedule": schedule}


def _lower_job_model(state: dict[str, Any]) -> None:
    """Resolve model/adapters into the shared builder input, once per pass."""
    from .generation import GenerationInputs, LIMITS, PIKA_REF2VA_FILENAME, character_swap_asset_sha256, generation_timing

    job, settings = state["job"], state["request"].value["settings"]
    adapter = settings.get("adapter")
    adapter_sha256 = None
    if adapter:
        if (adapter.get("id") not in LIMITS["LoRA"]["adapters"]
                or settings["model"] not in LIMITS["LoRA"]["adapter_models"].get(adapter.get("id"), [])):
            raise CompilationError("Character Swap adapter requires the Ref2VA base model")
        try:
            adapter_sha256 = character_swap_asset_sha256()
        except ValueError as exc:
            raise CompilationError(str(exc)) from exc
    timing = generation_timing(Fraction(job["canvas"]["frames"], 24))
    state.update(settings=settings, timing=timing, adapter_sha256=adapter_sha256)
    state["inputs"] = GenerationInputs(
        canvas={**job["canvas"], "frames": timing["raw_frames"]}, placed=(), grants=(), conditioning=(),
        prompt=job["prompt"], branches=tuple(job.get("branches", ())),
        model={"base": job["model"]["base"], "turbo_filename": PIKA_REF2VA_FILENAME,
               "adapter": ({**adapter, "sha256": adapter_sha256} if adapter else None)},
        sampling={**job["sampling"], "guidance": settings["turbo"]["strength"],
                  "turbo_enabled": settings["turbo"]["enabled"]},
    )


def _lower_job_references(state: dict[str, Any]) -> None:
    """Bind the effective reference slots independently of source and adapter."""
    from PIL import Image
    from .generation import LIMITS

    job, request = state["job"], state["request"]
    active = [grant for grant in job["grants"] if grant["stream"] == "video"
              and grant["action"] == "generate" and grant["strength"] > 0]
    video = [grant for grant in job["grants"] if grant["stream"] == "video" and grant["action"] == "generate"]
    selected = tuple(row["occurrence"] for row in (active or video)[0]["references"]) if (active or video) else None
    conditioning, paths = _conditioning_rows(request, state["assets"], selected=selected)
    for binding, path in paths.items():
        if binding.startswith("reference_"):
            try:
                with Image.open(path) as image:
                    if getattr(image, "n_frames", 1) != 1:
                        raise CompilationError(f"{binding} must be a still image")
                    image.verify()
            except (OSError, ValueError) as exc:
                raise CompilationError(f"{binding} must be a decodable still image") from exc
    if state["settings"].get("adapter"):
        minimum = LIMITS["LoRA"]["limits"]["character_swap_references"]["value"]
        if any(sum(row["modality"] == kind for row in conditioning) < minimum[kind] for kind in ("image", "video")):
            raise CompilationError("Character Swap effective references: lowering requires at least one video and one image reference")
    state.update(conditioning=conditioning, paths=paths)
    state["inputs"] = _with_v2_intent(replace(state["inputs"], conditioning=tuple(conditioning)), request)


def _lower_job_masks(state: dict[str, Any]) -> None:
    """Add source context, permission/strength rasters and fixed PCM artifacts."""
    if not state["source_latent"]:
        return
    from .spec import canonical_spec
    from .generation import LIMITS

    request, assets, destination = state["request"], state["assets"], state["destination"]
    try:
        spec = canonical_spec(request)
    except H3RequestError as exc:
        raise CompilationError(str(exc)) from exc
    passes = spec.sampling_passes()
    video = [item for item in passes if item.operation.stream == "video"]
    audio = [item for item in passes if item.operation.stream == "audio" and item.operation.strength > 0]
    if not video or any(item.operation.op != "regenerate" for item in passes):
        raise CompilationError("native masked edit requires modifying video operations")
    operation = next((item.operation for item in video if item.operation.strength > 0), video[0].operation)
    source = spec.source
    if source is None:
        raise CompilationError("native masked edit requires one bounded timeline video")
    frames = round((source.range[1] - source.range[0]) * 24)
    if frames != state["job"]["canvas"]["frames"]:
        raise CompilationError("native masked edit source window must match output duration")
    if state["settings"].get("adapter"):
        for grant in state["job"]["grants"]:
            rectangle = (grant.get("region") or {}).get("rectangle")
            if rectangle and any(not float(value).is_integer() for value in rectangle):
                raise CompilationError(f"Character Swap mask rectangle requires {LIMITS['LoRA']['limits']['character_swap_mask_rectangle']['value']}")
    size = (state["job"]["canvas"]["width"], state["job"]["canvas"]["height"])
    contribution = _prepare_source_grants(request, assets, destination, spec=spec, passes=passes,
        video_passes=video, audio_passes=audio, operation=operation, frame_load_cap=frames,
        canvas_size=size, preparation=state["preparation"])
    state["paths"].update(contribution["bindings"])
    inputs = state["inputs"]
    grants = [dict(grant) for grant in inputs.grants]
    for grant, raster in zip((grant for grant in grants if grant["stream"] == "video"),
                              contribution["grant_masks"], strict=True):
        grant["region_raster"] = {"path": str(raster[0]), "kind": raster[1],
            "sampler_kind": contribution["mask_kind"], "input_binding": contribution["mask_binding"],
            "channel": _MASK_CHANNEL, "sampler_strength": contribution["sampler_strength"]}
    placed = tuple({**item, "input_binding": "source_video", "start_time": float(source.range[0]),
                    "frame_count": frames,
                    **({"audio_input_binding": "source_audio_prepared"} if "source_audio_prepared" in state["paths"] else {}),
                    **({"audio_mask_binding": "audio_time_mask"} if "audio_time_mask" in state["paths"] else {})}
                   if item.get("occurrence_id") == source.occurrence_id else item for item in inputs.placed)
    state["inputs"] = replace(inputs, grants=tuple(grants), placed=placed)
    contribution.update(settings=state["settings"], seed=state["job"]["sampling"]["seed"],
        prompt=state["job"]["prompt"], bindings=state["paths"], branch=state["branch"],
        conditioning=state["conditioning"], references=spec.refs, frame_load_cap=frames,
        operation=operation, timing=state["timing"])
    state["mask_evidence"] = contribution


def _lower_job_sample(state: dict[str, Any]) -> None:
    """Assemble the same executable graph contributions for every feature set."""
    from .generation import build_generation_workflow
    from vibecomfy.model_assets import resolve_referenced_assets

    try:
        graph = build_generation_workflow(state["inputs"])
    except ValueError as exc:
        raise CompilationError(str(exc)) from exc
    active, unresolved = resolve_referenced_assets(graph)
    if unresolved:
        raise CompilationError(f"H3 model requirements are unresolved: {unresolved!r}")
    declared = {str(row["name"]) for row in graph.metadata.get("model_assets", [])}
    required = {str(row["name"]) for row in graph.requirements.models}
    connected = {str(row["name"]) for row in active}
    if declared != connected or required != connected:
        raise CompilationError("H3 workflow model requirements do not match the connected model chain")
    if len(graph.outputs) != 1 or graph.outputs[0].expected_cardinality != "one":
        raise CompilationError("generation adapter must expose exactly one output")
    state.update(graph=graph, active_assets=active)


def _lower_job_compose(state: dict[str, Any]) -> dict[str, Any]:
    """Seal sampled output plus exact-placement evidence for the composer."""
    from .generation import IMAGE_REFERENCE_CAPACITY
    from vibecomfy.security.provenance import Provenance
    from vibecomfy.workflow_bundle import emit_bundle

    graph, request, destination = state["graph"], state["request"], state["destination"]
    if "mask_evidence" in state:
        return _publish_masked(graph, request, destination, context=state["mask_evidence"], active_assets=state["active_assets"])
    settings, conditioning = state["settings"], state["conditioning"]
    if settings.get("adapter"):
        return _publish_character_swap(graph, request, state["paths"], destination,
            settings=settings, conditioning=conditioning, timing=state["timing"],
            branch=state["branch"], adapter_sha256=state["adapter_sha256"], active_assets=state["active_assets"])
    paths = state["paths"]
    members = _member_by_binding(facts().build_asset_manifest(paths)) if paths else {}
    resource = destination / "generation-bundle"
    emit_bundle(graph, resource / "workflow.py", provenance=Provenance.AGENT_AUTHORED)
    (resource / "source.json").write_text(json.dumps({"kind": "authored_h3_reference_adapter",
        "node": "MiniMaxH3ReferenceToVideo", "comfy_commit": facts().comfy_commit()}, sort_keys=True) + "\n")
    media = {item["occurrence_id"]: item for item in request.value["media"]}
    images = [row for row in conditioning if row["modality"] == "image"]
    audio = [row for row in conditioning if row["modality"] == "audio"]
    workflow_inputs = {key: settings[key] for key in ("model", "steps", "seed", "sampler", "scheduler")}
    workflow_inputs.update(prompt=request.value["prompt"], **members)
    if settings["turbo"]["enabled"]:
        workflow_inputs["guidance"] = settings["turbo"]["strength"]
    return _compile_manifest(request=request, destination=destination, resource_root=resource,
        workflow_inputs=workflow_inputs, asset_bindings=paths, profile_id="h3_av.native.v2",
        capabilities={"operation": "transform", "native_v2_branch": state["branch"],
            "reference_capacity": IMAGE_REFERENCE_CAPACITY, "references": len(images),
            "reference_order": [media[row["occurrence"]]["asset"] for row in images],
            "reference_binding": "ordered image conditioning; Picture 1..N",
            "audio_references": len(audio), "audio_reference_order": [media[row["occurrence"]]["asset"] for row in audio],
            "audio_reference_binding": "ordered standalone audio conditioning; tags follow paired video soundtracks",
            "reference_count_modality": "image", "conditioning": conditioning, **_conditioning_summary(conditioning),
            "generation_timing": state["timing"], "output_contract": "muxed_av_full_timeline",
            "public_generation": {"modality": "video", "selectors": [{"selector": "main-0", "ordinal": 0,
                "variant_key": "original", "required": True}], "internal_outputs": []},
            "validation": "CPU structural; live GPU acceptance pending"},
        limitations=["no timed keyframes or source-free masks", "single pass, up to 3592 frames at 24 fps; outside 124–362 frames is untested"],
        extra_manifest={"effective_settings": settings, "branch": state["branch"]})


def compile_job(job: Any, bindings: Mapping[str, Any], out_dir: str | Path) -> dict[str, Any]:
    """Compile a frozen resolved job and verified occurrence file bindings.

    ``bindings`` contains prepared ``assets`` and ``occurrence_bindings`` rows,
    plus the original ``request_digest`` for compilation provenance. Request
    documents, scheduling flags and authored expressions are not inputs.
    """
    destination = Path(out_dir).expanduser().resolve()
    if isinstance(job, _LegacyCompileJob):
        request = job.request
        from .prepare import has_resolved_job_envelope, validate_resolved_job
        if job.preparation is not None and has_resolved_job_envelope(job.preparation):
            validate_resolved_job(job.preparation)
            return compile_job(job.preparation["job"], {key: job.preparation[key] for key in
                ("assets", "occurrence_bindings", "request_digest")}, destination)
        assets = bindings["asset_paths"]
        destination.mkdir(parents=True, exist_ok=True)
        if request.value.get("version") == 2:
            return _compile_legacy_native_v2(request, assets, destination, preparation=job.preparation)
        operation = request.value["operation"]
        if operation == "generate":
            return _compile_generation(request, assets, destination)
        if operation == "edit":
            return _compile_native_masked_edit(request, assets, destination, branch="source_backed_v2v")
        if operation == "continue":
            return _compile_native(request, assets, destination)
        raise CompilationError(f"unsupported H3 operation: {operation!r}")
    if is_dataclass(job):
        job = asdict(job)
    if not isinstance(job, Mapping):
        raise CompilationError("compile_job requires a resolved GenerationInputs job")
    from .prepare import require_resolved_job_fields
    require_resolved_job_fields(job, error_type=CompilationError)
    _validate_job_pass_controls(job)
    video_owners = [row for row in job["placed"] if row["stream"] == "video"]
    video_occurrences = {row["occurrence"] for row in video_owners}
    if len(video_occurrences) > 1:
        raise CompilationError("the source latent lowering currently requires one placed picture occurrence")
    video_grants = [row for row in job["grants"] if row["stream"] == "video" and row["action"] == "generate"]
    regional = any(not (grant.get("region") or {}).get("full_frame") for grant in video_grants)
    audio_grants = [row for row in job["grants"] if row["stream"] == "audio"
                    and row["action"] == "generate" and row["strength"] > 0]
    placed_prefix = (len(video_owners) == 1 and video_owners[0].get("modality") == "video"
                    and video_owners[0]["interval"][0] == 0
                    and video_owners[0]["interval"][1] < job["canvas"]["frames"])
    from .generation import authored_control_refusal
    refusal = authored_control_refusal("place", "sealed_continuation", job["grants"]) if placed_prefix else None
    if refusal:
        raise CompilationError(refusal)
    continuation = placed_prefix and not video_grants
    adapters = job["model"].get("adapters", [])
    source_latent = bool(video_owners and (not adapters or regional or audio_grants))
    request, assets, preparation = _job_lowering_inputs(job, bindings, continuation=continuation)
    if job["placed"] and not video_owners:
        raise CompilationError("the current paired latent initializer has no timeline-audio input")
    destination.mkdir(parents=True, exist_ok=True)
    if continuation:
        return _compile_continuation_context(request, assets, destination, settings=request.value["settings"])
    if adapters:
        # Preserve the admitted adapter's authored-control refusals before any
        # output artifact is built. Effective per-pass controls remain sealed.
        refusal = authored_control_refusal("LoRA", "sealed_adapter", job["grants"])
        if refusal:
            raise CompilationError(refusal)
        for grant in job["grants"]:
            if grant["stream"] == "audio" and grant.get("channels", "all") != "all":
                raise CompilationError(f"character_swap_v1 grant {grant['id']} requests channel-specific audio; "
                                       "the current composer supports whole-stream audio intervals only")
    state = {"job": job, "request": request, "assets": assets, "preparation": preparation,
             "destination": destination, "source_latent": source_latent,
             "branch": "source_backed_v2v" if video_owners else "source_free"}
    _lower_job_model(state)
    _lower_job_references(state)
    _lower_job_masks(state)
    _lower_job_sample(state)
    return _lower_job_compose(state)


def _compile_native_v2(request: H3Request, assets: Mapping[str, Path], destination: Path,
                       preparation: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Compatibility adapter for callers awaiting CC-1.3 migration."""
    return compile_job(_LegacyCompileJob(request, preparation), {"asset_paths": assets}, destination)


def compile_preparation(preparation: Mapping[str, Any], *, out_dir: str | Path) -> dict[str, Any]:
    """Compile one prepared request into immutable runtime bindings and assets."""
    request = _resolved_request(preparation)
    destination = Path(out_dir).expanduser().resolve()
    destination.mkdir(parents=True, exist_ok=True)
    from .prepare import has_resolved_job_envelope, validate_resolved_job
    if has_resolved_job_envelope(preparation):
        validate_resolved_job(preparation)
        job = preparation["job"]
        result = compile_job(job, {key: preparation[key] for key in
            ("assets", "occurrence_bindings", "request_digest")}, destination)
    else:
        assets = _asset_paths(preparation)
        result = compile_job(_LegacyCompileJob(request, preparation), {"asset_paths": assets}, destination)
    managed = result.get("managed_assets", {})
    records = managed.get("manifest", {}).get("assets", [])
    permission_records = [r for r in records if str(r.get("binding", "")).startswith("permission_mask_")]
    if permission_records and isinstance(preparation.get("mask_schedule"), Mapping):
        import os
        import tempfile
        import uuid
        import zipfile
        if not isinstance(preparation, dict) or not isinstance(preparation.get("assets"), list):
            raise CompilationError("prepared permission masks require mutable preparation assets")
        import copy
        schedule = copy.deepcopy(preparation["mask_schedule"])
        changes = [change for change in schedule["video"]["changes"]
                   if change.get("action") == "generate"]
        previous_ids = {change.get("prepared_mask_asset") for change in changes
                        if change.get("prepared_mask_asset") is not None}
        for index, change in enumerate(changes):
            previous_id = change.get("prepared_mask_asset")
            if previous_id is None:
                continue
            matches = [row for row in preparation["assets"] if row.get("asset") == previous_id]
            if (len(matches) != 1 or matches[0].get("binding") != f"permission_mask_{index}"
                    or matches[0].get("derivation") != {
                        "selector": change.get("area"), "mask_asset": change.get("mask_asset"),
                        "occurrence_id": change.get("occurrence_id"), "index": change.get("index")}):
                raise CompilationError("prepared permission cannot be associated with its scheduled grant")
        existing_ids = {row.get("asset") for row in preparation["assets"]}
        # Keep the composition handoff current without accumulating stale records.
        new_assets = [row for row in preparation["assets"]
                      if row.get("asset") not in previous_ids]
        existing_ids.difference_update(previous_ids)
        published: list[Path] = []
        try:
            with zipfile.ZipFile(managed["path"]) as archive:
                for record in permission_records:
                    binding = record["binding"]
                    index = int(binding.removeprefix("permission_mask_"))
                    if index >= len(changes):
                        raise CompilationError("prepared permission cannot be associated with its scheduled grant")
                    payload = archive.read(record["member"])
                    if hashlib.sha256(payload).hexdigest() != record["sha256"]:
                        raise CompilationError(f"managed permission mask {binding} failed integrity validation")
                    path = destination / (binding + ".png")
                    # Never replace a file held by a prior handoff, even if a
                    # later permission in this compilation fails to publish.
                    if path.is_file():
                        path = destination / f"{binding}-{uuid.uuid4().hex}.png"
                    temporary = None
                    try:
                        with tempfile.NamedTemporaryFile(dir=destination, prefix=f".{binding}-", delete=False) as handle:
                            temporary = Path(handle.name)
                            handle.write(payload)
                        os.replace(temporary, path)
                        published.append(path)
                    finally:
                        if temporary is not None:
                            temporary.unlink(missing_ok=True)
                    change = changes[index]
                    asset_id = binding
                    suffix = 1
                    while asset_id in existing_ids:
                        asset_id = f"{binding}_{suffix}"
                        suffix += 1
                    existing_ids.add(asset_id)
                    change["prepared_mask_asset"] = asset_id
                    new_assets.append({"asset": asset_id, "binding": binding, "member": record["member"],
                        "path": str(path), "status": "resolved", "sha256": record["sha256"], "size": len(payload),
                        "derivation": {"selector": change.get("area"), "mask_asset": change.get("mask_asset"),
                                       "occurrence_id": change.get("occurrence_id"), "index": change.get("index")}})
            for record in permission_records:
                index = int(record["binding"].removeprefix("permission_mask_"))
                if index >= len(changes):
                    raise CompilationError("prepared permission does not match a scheduled grant")
            schedule["digest"] = hashlib.sha256(json.dumps(
                {key: value for key, value in schedule.items() if key != "digest"},
                sort_keys=True, separators=(",", ":"),
            ).encode("utf-8")).hexdigest()
            preparation.update({"assets": new_assets, "mask_schedule": schedule})
        except BaseException:
            for path in published:
                path.unlink(missing_ok=True)
            raise
    return result


def _compile_generation(
    request: H3Request,
    assets: Mapping[str, Path],
    destination: Path,
    *,
    profile_id: str = _PROFILE_ID,
    native_v2_branch: str | None = None,
    native_settings: Mapping[str, Any] | None = None,
    audio_references: list[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    from PIL import Image
    from vibecomfy.security.provenance import Provenance
    from vibecomfy.workflow_bundle import emit_bundle

    from .generation import (
        IMAGE_REFERENCE_CAPACITY,
        build_generation_workflow,
        generation_inputs_from_bindings,
        generation_timing,
    )

    native_v2 = request.value.get("version") == 2
    conditioning = None
    if native_v2:
        conditioning, bindings = _conditioning_rows(request, assets)
        by_occurrence = {item["occurrence_id"]: item for item in request.value["media"]}
        references = [by_occurrence[row["occurrence"]] for row in conditioning if row["modality"] == "image"]
        audio_references = [by_occurrence[row["occurrence"]] for row in conditioning if row["modality"] == "audio"]
    else:
        references = request.value["references"]
        audio_references = list(audio_references or [])
        bindings = {f"reference_{index}": assets[item["asset"]] for index, item in enumerate(references)}
        bindings.update({f"audio_reference_{index}": assets[item["asset"]] for index, item in enumerate(audio_references)})
    for binding_name, path in bindings.items():
        if not binding_name.startswith("reference_"):
            continue
        try:
            with Image.open(path) as image:
                if getattr(image, "n_frames", 1) != 1:
                    raise CompilationError(f"{binding_name} must be a still image")
                image.verify()
        except (OSError, ValueError) as exc:
            raise CompilationError(f"{binding_name} must be a decodable still image") from exc
    manifest = _write_asset_bundle(destination / "managed-assets.zip", bindings) if bindings else None
    members = _member_by_binding(manifest) if manifest is not None else {}
    image_members = [members[f"reference_{index}"] for index in range(len(references))]
    if native_settings is None:
        native_settings = _v1_native_settings(request.value["overrides"])
        settings = {key: native_settings[key] for key in ("model", "steps", "seed", "sampler")}
        settings["guidance"] = native_settings["turbo"]["strength"]
        scheduler = native_settings["scheduler"]
        turbo_enabled = True
        adapter_strength = None
    else:
        settings = {
            "model": native_settings["model"],
            "steps": native_settings["steps"],
            "seed": native_settings["seed"],
            "sampler": native_settings["sampler"],
            "guidance": native_settings["turbo"]["strength"],
        }
        scheduler = native_settings["scheduler"]
        turbo_enabled = native_settings["turbo"]["enabled"]
        adapter_strength = native_settings.get("adapter", {}).get("strength")
    timing = generation_timing(request.value["duration"] if native_v2 else request.value["output"]["duration"])
    prompt = request.value["prompt"] if native_v2 else request.value["content"]["prompt"]
    from .generation import DEFAULT_SIZE
    request_canvas = request.value.get("canvas") or {}
    canvas_size = (request_canvas.get("width", DEFAULT_SIZE[0]), request_canvas.get("height", DEFAULT_SIZE[1]))
    inputs = generation_inputs_from_bindings(
        references=image_members, prompt=prompt,
        audio_references=[{"binding": f"audio_reference_{index}", "resolved_range": item.get("resolved_range")} for index, item in enumerate(audio_references)],
        frames=timing["raw_frames"], model=settings["model"],
        canvas_size=canvas_size,
        steps=settings["steps"], seed=settings["seed"],
        sampler=settings["sampler"], guidance=settings["guidance"],
        scheduler=scheduler, turbo_enabled=turbo_enabled,
        video_shift=native_settings["video_shift"], audio_shift=native_settings["audio_shift"],
        adapter_strength=adapter_strength,
    )
    if conditioning is not None:
        from dataclasses import replace
        inputs = _with_v2_intent(replace(inputs, conditioning=tuple(conditioning)), request)
    graph = build_generation_workflow(inputs)
    if len(graph.outputs) != 1 or graph.outputs[0].expected_cardinality != "one":
        raise CompilationError("generation adapter must expose exactly one output")
    resource = destination / "generation-bundle"
    emit_bundle(graph, resource / "workflow.py", provenance=Provenance.AGENT_AUTHORED)
    (resource / "source.json").write_text(json.dumps({
        "kind": "authored_h3_reference_adapter", "node": "MiniMaxH3ReferenceToVideo",
        "comfy_commit": facts().comfy_commit(),
    }, sort_keys=True) + "\n")
    capabilities = {
        "operation": "generate",
        "reference_capacity": IMAGE_REFERENCE_CAPACITY,
        "references": len(references),
        "reference_order": [item["asset"] for item in references],
        "reference_binding": "ordered image conditioning; Picture 1..N",
        "audio_references": len(audio_references),
        "audio_reference_order": [item["asset"] for item in audio_references],
        "audio_reference_binding": "ordered standalone audio conditioning; tags follow paired video soundtracks",
        "reference_count_modality": "image",
        **({"conditioning": conditioning, **_conditioning_summary(conditioning)} if conditioning is not None else {}),
        "generation_timing": timing,
        "output_contract": "muxed_av_full_timeline",
        "public_generation": {"modality": "video", "selectors": [
            {"selector": "main-0", "ordinal": 0, "variant_key": "original", "required": True}],
            "internal_outputs": []},
        "validation": "CPU structural; live GPU acceptance pending",
    }
    extra_manifest = {"effective_settings": native_settings}
    if native_v2_branch is not None:
        capabilities.update({"operation": "transform", "native_v2_branch": native_v2_branch})
        extra_manifest["branch"] = native_v2_branch
    workflow_inputs = {**settings, "prompt": prompt, **members}
    workflow_inputs["scheduler"] = scheduler
    if native_settings is not None:
        if not turbo_enabled:
            workflow_inputs.pop("guidance", None)
    return _compile_manifest(
        request=request, destination=destination, resource_root=resource,
        workflow_inputs=workflow_inputs, asset_bindings=bindings,
        capabilities=capabilities,
        limitations=["no timed keyframes or source-free masks", "single pass, up to 3592 frames at 24 fps; outside 124–362 frames is untested"],
        profile_id=profile_id,
        extra_manifest=extra_manifest,
    )


__all__ = ["CompilationError", "compile_job", "compile_preparation"]

"""General single-pass H3 reference-to-AV adapter; no project or fixture inputs.

Node contract: ComfyUI 423cbd20511becb1f16122ab518e92e58bfa03d9,
comfy_extras/nodes_minimax_h3.py, MiniMaxH3ReferenceToVideo.
"""
import hashlib
import json
import os
import re
from copy import deepcopy
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import Any, Mapping, TypedDict

from .engine_facts import facts
from .timing import frame_index, smallest_h3_run_at_least


class _BuilderSlotValues(TypedDict):
    image: int
    video: int
    audio: int


class _JobLengthFrameValues(TypedDict):
    min: int
    max: int
    stride: int


_BUILDER_SLOT_VALUES: _BuilderSlotValues = {"image": 9, "video": 3, "audio": 3}
_JOB_LENGTH_FRAME_VALUES: _JobLengthFrameValues = {"min": 5, "max": 3600, "stride": 17}

DEFAULT_SIZE = (1024, 576)
CHARACTER_SWAP_ID = "character_swap_v1"
REF2VA_MODEL = "minimax_h3_ref2va_pruned_int8_convrot.safetensors"

# The limits are grouped by the request lever that owns each rule.
LIMITS = {
    "place": {
        "family": "Output",
        "shared_fields": {"asset": {"required": True}, "at": {"required": True}, "range": {"default": None}},
        "params": {"modality": {"default": "inferred"}, "hard": {"default": False}},
        "conflicts": [{"pair_kind": "arrangement_limit", "features": ["continuation=true", "media[].edit"], "reason": "a video edit overlaps the continuation prefix", "fix": "Edit the prefix in one job, then continue the result in a second job.", "source_kind": "astrid_rule", "source_ref": "Plan 66 CC-2"}],
        "node_requirements": [{'when': 'continuation', 'source': 'ComfyUI-H3-Motion-Context-MultiRef', 'repository': 'https://github.com/seitanism/ComfyUI-H3-Motion-Context-MultiRef.git', 'commit': '361624fb406b63eb6694442eac6c895fc1533a70', 'classes': ['MiniMaxH3AVExtensionController', 'MiniMaxH3AVSourceAudioModeParam', 'MiniMaxH3AVStartModeParam', 'MiniMaxH3AudioVAECompatibility', 'MiniMaxH3CropTo32', 'MiniMaxH3CustomKeyframes', 'MiniMaxH3FinalizeVHSOutput', 'MiniMaxH3GeneratedAVMaskedContext', 'MiniMaxH3LastActiveVHSPreviewBarrier', 'MiniMaxH3ReferenceToVideo', 'MiniMaxH3SigmaShift', 'MiniMaxH3SourceAudioPolicy', 'MiniMaxH3SourceAudioRegenLength', 'MiniMaxH3SourceAudioRegenMask', 'MiniMaxH3StartCanvasSelector', 'MiniMaxH3StartMaskedContext', 'MiniMaxH3StreamLiveExtensionAVToVHS', 'MiniMaxH3Validate24FPSVideo'], 'source_kind': 'astrid_rule', 'source_ref': 'Plan 66 CC-2'}, {'when': 'continuation', 'source': 'ComfyUI-VideoHelperSuite', 'repository': 'https://github.com/Kosinkadink/ComfyUI-VideoHelperSuite.git', 'commit': '4ee72c065db22c9d96c2427954dc69e7b908444b', 'classes': ['VHS_LoadVideoFFmpeg', 'VHS_VideoCombine'], 'source_kind': 'astrid_rule', 'source_ref': 'Plan 66 CC-2'}],
        "source_kind": "astrid_rule",
        "source_ref": "Plan 66 CC-2",
        "status": "compiles",
        "control_rules": {
            "legacy_continuation": {"pair_kind": "request_validation", "features": ["continuation=true", "media[].edit[].seed or strength"], "reason": "per-operation controls are not bound", "fix": "Remove the per-operation controls or use separate jobs.", "seed": "present", "strength": "present", "boundary": "_compile_continuation_context", "message": "continuation=true does not support media[].edit[].strength or media[].edit[].seed; remove those controls or use separate jobs.", "source_kind": "astrid_rule", "source_ref": "Plan 66 CC-1.2"},
            "sealed_continuation": {"pair_kind": "request_validation", "features": ["continuation=true", "media[].edit[].seed or strength"], "reason": "per-operation controls are not bound", "fix": "Remove the per-operation controls or use separate jobs.", "seed": "authored", "strength": "authored", "boundary": "compile_job", "message": "continuation=true does not support media[].edit[].strength or media[].edit[].seed; remove those controls or use separate jobs.", "source_kind": "astrid_rule", "source_ref": "Plan 66 CC-1.2"},
        },
        "limits": {
            "continuation_references": {"value": {"image": 2, "video": 0, "audio": 0}, "source_kind": "astrid_rule", "source_ref": "Plan 64 SR-3"},
            "continuation_canvas": {"value": list(DEFAULT_SIZE), "source_kind": "astrid_rule", "source_ref": "Plan 64 SR-3"},
            "timeline_image_frame": {"value": 0, "source_kind": "astrid_rule", "source_ref": "Plan 64 SR-3"},
        },
    },
    "edit": {
        "family": "Output",
        "shared_fields": {"stream": {"required": True}, "during": {"required": True}, "mask": {"default": {"full_frame": True}, "when": "video"}, "strength": {"default": 1}},
        "params": {"action": {"default": "generate"}, "keep": {"default": False}, "guides": {"default": "all conditioning references for generated video; otherwise none"}, "channels": {"default": "all"}, "seed": {"default": None}},
        "conflicts": [
            {"pair_kind": "request_validation", "features": ["media[].edit[].seed", "another media[].edit[].seed"], "reason": "different seeds cannot share a pass", "fix": "Use separate sequential passes.", "message": "{first} and {second} conflict on shared sampler field seed: {first_value} versus {second_value}; different seeds require separate sequential passes", "source_kind": "astrid_rule", "source_ref": "Plan 64 SR-3"},
            {"pair_kind": "request_validation", "features": ["media[].edit[].guides", "another media[].edit[].guides"], "reason": "different reference sets cannot share a pass", "fix": "Use separate sequential passes.", "message": "{first} and {second} conflict on reference set {first_value} versus {second_value}: different reference sets require separate sequential passes", "source_kind": "astrid_rule", "source_ref": "Plan 64 SR-3"},
        ],
        "node_requirements": [{"when": "masked_edit", "source_kind": "astrid_rule", "source_ref": "Plan 66 CC-2", "source": "ComfyUI-H3-Motion-Context-MultiRef", "repository": "https://github.com/seitanism/ComfyUI-H3-Motion-Context-MultiRef.git", "commit": "361624fb406b63eb6694442eac6c895fc1533a70", "classes": ["H3V2VGranularFractionalDenoise"]}, {"when": "masked_edit_audio_mask", "source_kind": "astrid_rule", "source_ref": "Plan 66 CC-2", "source": "ComfyUI-H3-Motion-Context-MultiRef", "repository": "https://github.com/seitanism/ComfyUI-H3-Motion-Context-MultiRef.git", "commit": "361624fb406b63eb6694442eac6c895fc1533a70", "classes": ["MiniMaxH3SetAVNoiseMask"]}, {"when": "masked_edit", "source_kind": "astrid_rule", "source_ref": "Plan 66 CC-2", "source": "ComfyUI-VideoHelperSuite", "repository": "https://github.com/Kosinkadink/ComfyUI-VideoHelperSuite.git", "commit": "4ee72c065db22c9d96c2427954dc69e7b908444b", "classes": ["VHS_LoadVideoFFmpeg"]}],
        "source_kind": "astrid_rule",
        "source_ref": "Plan 66 CC-2",
        "status": "compiles",
        "limits": {
            "video_grant_strength": {"value": [0, 1], "source_kind": "astrid_rule", "source_ref": "Plan 64 SR-3"},
            "audio_grant_strength": {"value": [0, 1], "source_kind": "astrid_rule", "source_ref": "Plan 64 SR-2"},
            "regions_per_pass": {"value": {"seeds": 1, "reference_sets": 1}, "source_kind": "astrid_rule", "source_ref": "Plan 64 SR-3"},
        },
    },
    "guide": {
        "family": "Context",
        "shared_fields": {"asset": {"required": True}, "at": {"required": True}, "range": {"default": None}},
        "params": {"guides": {"default": "all conditioning references for generated video; otherwise none"},
                   "role": {"value": "guide", "status": "unavailable",
                            "fix": "Timed guides are awaiting their compiled proof and recipes."},
                   "modality": {"default": "inferred"}},
        "conflicts": [],
        "node_requirements": [{"when": "video_guide", "source_kind": "astrid_rule", "source_ref": "Plan 68 CC-4",
                               "source": "ComfyUI-VideoHelperSuite", "repository": "https://github.com/Kosinkadink/ComfyUI-VideoHelperSuite.git",
                               "commit": "4ee72c065db22c9d96c2427954dc69e7b908444b", "classes": ["VHS_LoadVideoFFmpeg"]}],
        "source_kind": "astrid_rule",
        "source_ref": "Plan 66 CC-2",
        "status": "compiles",
        "limits": {
            "picture_clip_frames": {"value": {"single": [1, 4], "first": 5, "stride": 17},
                                    "source_kind": "node_schema", "source_ref": "ComfyUI@6bfaacc67c2103481e5f0c84d75257cd0581d86a/comfy_extras/nodes_minimax_h3.py#MiniMaxH3AddGuide"},
            "audio_ticks_per_second": {"value": 40, "source_kind": "node_schema",
                                       "source_ref": "ComfyUI@6bfaacc67c2103481e5f0c84d75257cd0581d86a/comfy_extras/nodes_minimax_h3.py#MiniMaxH3AddGuide"},
        },
    },
    "reference": {
        "family": "Context",
        "shared_fields": {"asset": {"required": True}, "range": {"default": None}},
        "params": {"modality": {"default": "inferred"}, "audio": {"default": True, "when": "video"}},
        "conflicts": [],
        "node_requirements": [{"when": "video_reference", "source_kind": "astrid_rule", "source_ref": "Plan 66 CC-2", "source": "ComfyUI-VideoHelperSuite", "repository": "https://github.com/Kosinkadink/ComfyUI-VideoHelperSuite.git", "commit": "4ee72c065db22c9d96c2427954dc69e7b908444b", "classes": ["VHS_LoadVideoFFmpeg"]}],
        "source_kind": "astrid_rule",
        "source_ref": "Plan 66 CC-2",
        "status": "compiles",
        "encoders": {
            "FirstFrame": {
                "node": "MiniMaxH3ImageToVideo",
                "inputs": {"image": 1, "video": 0, "audio": 0},
                "image_port": "first_frame",
                "status": "compiles",
                "verification": "Graph compilation only; live node compatibility is unverified.",
                "source_kind": "astrid_rule",
                "source_ref": "Plan 66 CC-15",
                "node_provenance": "astrid/packs/h3_av/workflows/lanpaint_h3_av_generalized/workflow.py#105::104 (schema marked unresolved)",
            },
        },
        "limits": {
            "builder_slots": {"value": _BUILDER_SLOT_VALUES, "source_kind": "node_schema", "source_ref": "vibecomfy@55c3948212d23cf037fae8a4c6faad77d33e7279/porting/cache/object_info/comfy_core@cpu-runtime.json#MiniMaxH3ReferenceToVideo.inputs.optional.ref_images,ref_videos,ref_audios.template.max"},
            "clip_seconds": {"value": [2, 15], "source_kind": "astrid_rule", "source_ref": "Plan 64 SR-2"},
            "modality_seconds": {"value": 15, "source_kind": "astrid_rule", "source_ref": "Plan 64 SR-2"},
            "conditioning_files": {"value": 12, "source_kind": "astrid_rule", "source_ref": "Plan 64 SR-2"},
        },
    },
    "prompt": {
        "family": "Context",
        "shared_fields": {},
        "params": {"prompt": {"required": True}},
        "conflicts": [],
        "node_requirements": [],
        "source_kind": "astrid_rule",
        "source_ref": "Plan 66 CC-2",
        "status": "compiles",
        "limits": {
        },
    },
    "LoRA": {
        "family": "Process",
        "shared_fields": {"strength": {"default": 1.0}, "phase": {"status": "unavailable", "fix": "Remove settings.adapter.phase.", "source_kind": "astrid_rule", "source_ref": "Plan 66 CC-2"}},
        "params": {"id": {"required": True}},
        "conflicts": [{"pair_kind": "capability_limit", "features": ["settings.adapter.id=character_swap_v1", "continuation=true"], "reason": "character_swap_v1 does not support continuation", "fix": "Remove settings.adapter or continue the result in a separate job.", "source_kind": "astrid_rule", "source_ref": "Plan 64 SR-3"}, {"pair_kind": "capability_limit", "features": ["settings.adapter.id=character_swap_v1", "settings.model"], "reason": "settings.adapter requires its supported base model", "fix": "Select the supported settings.model or remove settings.adapter.", "source_kind": "astrid_rule", "source_ref": "Plan 64 SR-3"}, {"pair_kind": "capability_limit", "features": ["settings.adapter.id=character_swap_v1", "media[].role=timeline with modality=audio"], "reason": "character_swap_v1 does not support an audio-only timeline", "fix": "Remove the adapter or use a supported video timeline.", "source_kind": "astrid_rule", "source_ref": "Plan 64 SR-3"}, {"pair_kind": "capability_limit", "features": ["settings.adapter.id=character_swap_v1", "media[].role=timeline with modality other than video"], "reason": "character_swap_v1 supports at most one video timeline source; separate timeline audio or image anchors are unsupported", "fix": "Remove the adapter or use a single video timeline.", "source_kind": "astrid_rule", "source_ref": "Plan 64 SR-3"}, {"pair_kind": "capability_limit", "features": ["settings.adapter.id=character_swap_v1", "multiple media[].role=timeline videos"], "reason": "character_swap_v1 supports at most one timeline video source", "fix": "Remove the adapter or use a single video timeline.", "source_kind": "astrid_rule", "source_ref": "Plan 64 SR-3"}],
        "node_requirements": [],
        "source_kind": "astrid_rule",
        "source_ref": "Plan 66 CC-2",
        "status": "compiles",
        "control_rules": {
            "legacy_adapter": {"pair_kind": "request_validation", "features": ["settings.adapter.id=character_swap_v1", "media[].edit[].seed or nondefault strength"], "reason": "per-operation controls are not bound", "fix": "Remove the per-operation controls or remove the adapter.", "seed": "present", "strength": "nondefault", "boundary": "_compile_legacy_native_v2 and _compile_character_swap_v2", "message": "character_swap_v1 does not bind per-operation strength or seed", "source_kind": "astrid_rule", "source_ref": "Plan 66 CC-1.2"},
            "sealed_adapter": {"pair_kind": "request_validation", "features": ["settings.adapter.id=character_swap_v1", "media[].edit[].seed or nondefault strength"], "reason": "per-operation controls are not bound", "fix": "Remove the per-operation controls or remove the adapter.", "seed": "authored", "strength": "nondefault", "boundary": "compile_job", "message": "character_swap_v1 does not bind per-operation strength or seed", "source_kind": "astrid_rule", "source_ref": "Plan 66 CC-1.2"},
        },
        "adapters": [CHARACTER_SWAP_ID],
        "adapter_models": {CHARACTER_SWAP_ID: [REF2VA_MODEL]},
        "limits": {
            "adapter_strength": {"value": [0, 2], "source_kind": "astrid_rule", "source_ref": "Plan 64 SR-3"},
            "character_swap_references": {"value": {"video": 1, "image": 1, "additional": "allowed but untested"}, "source_kind": "astrid_rule", "source_ref": "Plan 64 SR-3"},
            "character_swap_mask_rectangle": {"value": "integer pixel coordinates", "source_kind": "astrid_rule", "source_ref": "Plan 64 SR-3"},
        },
    },
    "control": {
        "family": "Process",
        "shared_fields": {"asset": {"required": True}},
        "params": {},
        "conflicts": [],
        "node_requirements": [],
        "source_kind": "astrid_rule",
        "source_ref": "Plan 66 CC-2",
        "status": "unavailable",
        "fix": "Remove the control media item or use a supported reference.",
        "limits": {
        },
    },
    "settings": {
        "family": "Process",
        "shared_fields": {},
        "params": {"model": {"default": REF2VA_MODEL}, "steps": {"default": 8}, "seed": {"default": 123456789}, "sampler": {"default": "res_multistep"}, "scheduler": {"default": "simple"}, "cfg": {"default": 1.0}, "video_shift": {"default": 12.0}, "audio_shift": {"default": 3.0}, "turbo": {"default": {"enabled": True, "strength": 1.0, "lora": "pika_flex_8step"}}},
        "conflicts": [],
        "node_requirements": [{"when": "generated_builder", "source_kind": "astrid_rule", "source_ref": "Plan 66 CC-2", "source": "ComfyUI-H3-Motion-Context-MultiRef", "repository": "https://github.com/seitanism/ComfyUI-H3-Motion-Context-MultiRef.git", "commit": "361624fb406b63eb6694442eac6c895fc1533a70", "classes": ["MiniMaxH3AudioVAECompatibility"]}, {"when": "generated_builder", "source_kind": "astrid_rule", "source_ref": "Plan 66 CC-2", "source": "ComfyUI-VideoHelperSuite", "repository": "https://github.com/Kosinkadink/ComfyUI-VideoHelperSuite.git", "commit": "4ee72c065db22c9d96c2427954dc69e7b908444b", "classes": ["VHS_VideoCombine"]}],
        "source_kind": "astrid_rule",
        "source_ref": "Plan 66 CC-2",
        "status": "compiles",
        "limits": {
            "cfg": {"value": [1, 1], "source_kind": "astrid_rule", "source_ref": "Plan 64 SR-2"},
            "shift": {"value": {"min": 0}, "source_kind": "astrid_rule", "source_ref": "Plan 64 SR-2"},
            "turbo_strength": {"value": {"min": 0}, "source_kind": "astrid_rule", "source_ref": "Plan 64 SR-2"},
            "steps": {"value": [1, 200], "source_kind": "astrid_rule", "source_ref": "Plan 64 SR-2"},
            "seed": {"value": [0, 2**64 - 1], "source_kind": "astrid_rule", "source_ref": "Plan 64 SR-2"},
            "canvas_dimension": {"value": {"min": 32, "max": 16384, "multiple": 32}, "source_kind": "node_schema", "source_ref": "vibecomfy@55c3948212d23cf037fae8a4c6faad77d33e7279/porting/cache/object_info/comfy_core@cpu-runtime.json#MiniMaxH3ReferenceToVideo.inputs.required.width,height"},
            "job_length_frames": {"value": _JOB_LENGTH_FRAME_VALUES, "source_kind": "astrid_rule", "source_ref": "Plan 64 SR-2"},
            "job_duration_seconds": {"value": [124 / 24, 362 / 24], "source_kind": "astrid_rule", "source_ref": "Plan 64 SR-2", "warning": "Outside 124–362 frames is outside the tested range."},
        },
    },
}
# These are compiler-owned operations, not provider patches. The footprint
# describes managed ComfyUI patch surfaces only; H3 remains the sole mask writer.
for _kind, _row in LIMITS.items():
    _row["footprint"] = {
        "writes": ([{"surface": "weights:*", "mode": "chain", "scope": "global"}]
                   if _kind == "LoRA" else []),
        "requirements": [], "refuses": [], "cost": 0,
        "runtime_hooks": [], "self_clocking": False, "node_classes": [],
    }
del _kind, _row


def authored_control_refusal(kind: str, rule_name: str, edits: Any) -> str | None:
    """Evaluate the table's authored-control rule at its declared boundary."""
    rule = LIMITS[kind]["control_rules"][rule_name]
    for edit in edits:
        for field in ("seed", "strength"):
            mode = rule[field]
            if ((mode == "present" and field in edit)
                    or (mode == "authored" and edit.get(f"{field}_authored"))
                    or (mode == "nondefault" and edit.get(field, 1) != 1)):
                return rule["message"]
    return None


def describe_capabilities(snapshot: Any = None) -> dict[str, Any]:
    """Return the admission table after verifying its node pins against the host."""
    if snapshot is None:
        from .contributions import assemble_snapshot
        snapshot = assemble_snapshot(LIMITS)
    rows = snapshot.as_dict()["capabilities"]
    sources = facts().custom_node_sources()
    for row in rows.values():
        for requirement in row["node_requirements"]:
            if "source" not in requirement:
                continue  # Provider schema carries explicit repository/commit pins.
            pin = sources.get(requirement["source"])
            if (pin is None or pin.repository != requirement["repository"]
                    or pin.revision != requirement["commit"]):
                raise ValueError(f"capability node requirement {requirement['source']!r} does not match the worker pins")
    actions = {}
    for provider in snapshot.as_dict()['providers']:
        for action in provider['fields'].get('actions', []):
            actions.setdefault(action, {'providers': []})['providers'].append(
                {'id': provider['id'], 'api': provider['api'], 'provenance': provider['provenance']})
    if actions:
        rows['preprocessing_actions'] = actions
    return rows


IMAGE_REFERENCE_CAPACITY = _BUILDER_SLOT_VALUES["image"]
VIDEO_REFERENCE_CAPACITY = _BUILDER_SLOT_VALUES["video"]
CHARACTER_SWAP_REPOSITORY = "akatz-ai/MiniMax-H3-Character-Swap-LoRA"
CHARACTER_SWAP_REVISION = "62407e0cc8089c363abd9ce4b0b27662abb237af"
CHARACTER_SWAP_FILENAME = "h3_character_swap_pro4500_1000.safetensors"
CHARACTER_SWAP_SHA256 = "4b2a3f420ae804c0aa3422761ff84dbd1bf52eef6900ffab6d2e66df63cb4e79"
# Pinned Hugging Face resolve HEAD: x-linked-size, x-linked-etag, x-repo-commit.
CHARACTER_SWAP_SIZE_BYTES = 155110320
PIKA_REF2VA_FILENAME = "pika_h3_flex_turbo_8step_hd_ref2va.safetensors"
TURBO_FILENAME = "minimax_h3_fl2v_turbo_8step_v1.0_comfyui_bf16.safetensors"
_T9_MODEL_SUBSTITUTE_MODE = "deterministic_cpu_model_boundary_v1"
_T9_MODEL_SUBSTITUTE_PURPOSE = "h3_character_swap_public_runtime_cpu_acceptance_v1"
_CANDIDATE_MANIFEST_SCHEMA = "astrid-h3-candidate-source-manifest/v1"
_T9_FIXTURE_RELATIVE_PATH = "tests/fixtures/h3_cpu/approved_character_swap_cpu_boundary.py"


def _validated_synthetic_fixture_path(substitute: Mapping[str, Any], source_files: Mapping[str, Any]) -> Path:
    """Resolve the explicitly pinned fixture independently of installed code."""
    raw_path = substitute.get("source_path")
    if not isinstance(raw_path, str) or not raw_path:
        raise ValueError("approved T9 fixture source is unavailable or aliased")
    path = Path(raw_path)
    if (not path.is_absolute() or path.is_symlink() or not path.is_file()
            or any(parent.is_symlink() for parent in path.parents)
            or path.resolve(strict=True) != path):
        raise ValueError("approved T9 fixture source is unavailable or aliased")
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    if source_files.get(_T9_FIXTURE_RELATIVE_PATH) != digest:
        raise ValueError("T9 fixture source does not match the selected candidate pin")
    if substitute.get("source_sha256") != "sha256:" + digest:
        raise ValueError("T9 profile source digest differs from the approved fixture")
    return path


def _character_swap_asset_identity() -> tuple[str, int]:
    """Return the production LoRA pin, or a source-bound T9 test asset digest.

    Production callers do not need an environment setting and always receive
    ``CHARACTER_SWAP_SHA256``. The override exists only for the explicit,
    synthetic CPU boundary. It verifies the candidate manifest, the exact
    fixture source, and the synthetic file against the readiness profile's
    digest-bound model-root inventory before returning a different digest.
    """
    raw_profile = os.environ.get("ASTRID_H3_T9_MODEL_SUBSTITUTE_PROFILE")
    if raw_profile is None:
        return CHARACTER_SWAP_SHA256, CHARACTER_SWAP_SIZE_BYTES
    if not raw_profile:
        raise ValueError("T9 model substitute profile path is empty")

    profile_path = Path(raw_profile)
    if not profile_path.is_absolute() or profile_path.is_symlink() or not profile_path.is_file():
        raise ValueError("T9 model substitute profile must be an absolute regular non-symlink file")
    try:
        profile = json.loads(profile_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("T9 model substitute profile is unreadable") from exc
    if not isinstance(profile, Mapping):
        raise ValueError("T9 model substitute profile must be an object")
    if profile.get("schema_version") != "hc03-worker-readiness.v1" or profile.get("status") != "ready":
        raise ValueError("T9 model substitute profile is not a ready profile")
    substitute = profile.get("t9_model_substitute")
    if not isinstance(substitute, Mapping) or (
        substitute.get("approved") is not True
        or substitute.get("mode") != _T9_MODEL_SUBSTITUTE_MODE
        or substitute.get("purpose") != _T9_MODEL_SUBSTITUTE_PURPOSE
    ):
        raise ValueError("T9 model substitute profile does not identify the approved synthetic boundary")

    candidate_raw = os.environ.get("ASTRID_H3_CANDIDATE_MANIFEST")
    if not isinstance(candidate_raw, str) or not candidate_raw:
        raise ValueError("T9 digest override requires ASTRID_H3_CANDIDATE_MANIFEST")
    candidate_path = Path(candidate_raw)
    if not candidate_path.is_absolute() or candidate_path.is_symlink() or not candidate_path.is_file():
        raise ValueError("T9 candidate manifest must be an absolute regular non-symlink file")
    if substitute.get("candidate_manifest_path") != str(candidate_path.resolve(strict=True)):
        raise ValueError("T9 profile candidate manifest path differs from the selected candidate")
    candidate_bytes = candidate_path.read_bytes()
    candidate_digest = hashlib.sha256(candidate_bytes).hexdigest()
    if substitute.get("candidate_manifest_sha256") != candidate_digest:
        raise ValueError("T9 profile candidate manifest digest differs from the selected candidate")
    try:
        candidate = json.loads(candidate_bytes)
    except json.JSONDecodeError as exc:
        raise ValueError("T9 candidate manifest is invalid JSON") from exc
    if not isinstance(candidate, Mapping) or (
        candidate.get("schema") != _CANDIDATE_MANIFEST_SCHEMA
        or candidate.get("synthetic_inference") is not True
        or candidate.get("synthetic_inference_classification") != "synthetic-inference-only"
    ):
        raise ValueError("T9 digest override requires a synthetic-only H3 candidate manifest")
    source_files = candidate.get("source_files")
    if not isinstance(source_files, Mapping):
        raise ValueError("T9 candidate manifest has no source file pins")

    astrid_root = Path(__file__).resolve().parents[4]
    _validated_synthetic_fixture_path(substitute, source_files)

    for relative in (
        "astrid/packs/h3_av/shared/generation.py",
        "astrid/packs/h3_av/shared/compile.py",
    ):
        path = astrid_root / relative
        if path.is_symlink() or not path.is_file():
            raise ValueError(f"T9 source pin target is unavailable or aliased: {relative}")
        if source_files.get(relative) != hashlib.sha256(path.read_bytes()).hexdigest():
            raise ValueError(f"T9 source file does not match the selected candidate pin: {relative}")

    model_asset = substitute.get("model_asset")
    if not isinstance(model_asset, Mapping) or model_asset.get("name") != CHARACTER_SWAP_FILENAME:
        raise ValueError("T9 model asset must name the pinned Character Swap LoRA")
    digest_value = model_asset.get("sha256")
    if not isinstance(digest_value, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", digest_value):
        raise ValueError("T9 model asset digest is malformed")
    size = model_asset.get("size")
    if isinstance(size, bool) or not isinstance(size, int):
        raise ValueError("T9 model asset size is malformed")
    if size <= 0:
        raise ValueError("T9 model asset size must be positive")
    if model_asset.get("subdir") != "loras":
        raise ValueError("T9 model asset must be bound under the loras directory")

    launch = profile.get("launch")
    model_root = launch.get("model_root") if isinstance(launch, Mapping) else None
    if not isinstance(model_root, Mapping):
        raise ValueError("T9 profile has no digest-bound model root")
    try:
        bound_model_root = facts().bind_model_root(model_root)
    except ValueError as exc:
        raise ValueError("T9 model-root inventory is not an exact file binding") from exc
    if bound_model_root.qualification_identity is not None:
        raise ValueError("T9 synthetic model root must not claim a deployment qualification identity")
    matches = [
        row for row in bound_model_root.inventory
        if row.get("name") == CHARACTER_SWAP_FILENAME
        and row.get("subdir") == "loras"
    ]
    if len(matches) != 1:
        raise ValueError("T9 model-root inventory must contain exactly one Character Swap LoRA")
    row = matches[0]
    model_path = bound_model_root.path / "loras" / CHARACTER_SWAP_FILENAME
    if model_path.is_symlink() or not model_path.is_file():
        raise ValueError("T9 synthetic Character Swap LoRA is unavailable or aliased")
    actual_digest = "sha256:" + hashlib.sha256(model_path.read_bytes()).hexdigest()
    actual_size = model_path.stat().st_size
    if (
        digest_value != actual_digest
        or size != actual_size
        or row.get("sha256") != actual_digest
        or row.get("size") != actual_size
    ):
        raise ValueError("T9 synthetic LoRA does not match its profile and model-root inventory")
    return actual_digest.removeprefix("sha256:"), actual_size


def character_swap_asset_sha256() -> str:
    """Return the existing source-validated production or T9 fixture digest."""
    return _character_swap_asset_identity()[0]


def character_swap_asset_size_bytes(digest: str) -> int | None:
    """A production size never describes a synthetic structural-test digest."""
    if digest == CHARACTER_SWAP_SHA256:
        return CHARACTER_SWAP_SIZE_BYTES
    if os.environ.get('ASTRID_H3_T9_MODEL_SUBSTITUTE_PROFILE') is None:
        return None  # An explicit structural test may supply only a digest.
    validated_digest, size = _character_swap_asset_identity()
    if digest != validated_digest:
        raise ValueError('Character Swap size does not match the validated asset digest')
    return size


def _h3_locked_urls() -> dict[str, Any]:
    return dict(facts().locked_models())


def _locked_asset(models: Mapping[str, Any], destination: str, **kwargs: Any) -> Any:
    """A ModelAsset carrying the lock's own url, digest and size."""
    from vibecomfy.templates import ModelAsset
    model = models[destination] if destination in models else None
    url = _required_locked_url(models, destination)
    digest = model.sha256.removeprefix("sha256:")
    return ModelAsset(url=url, sha256=digest, size_bytes=model.bytes, **kwargs)


def _required_locked_url(models: Mapping[str, Any], destination: str) -> str:
    model = models.get(destination)
    if model is None:
        raise ValueError(f"H3 model lock is missing destination: {destination}")
    if (model.url is not None or not isinstance(model.repository, str) or not model.repository
            or not isinstance(model.path, str) or not model.path
            or not isinstance(model.revision, str)
            or not re.fullmatch(r"[0-9a-f]{40}", model.revision)):
        raise ValueError(f"H3 model lock entry must have a pinned Hugging Face source: {destination}")
    return f"https://huggingface.co/{model.repository}/resolve/{model.revision}/{model.path}"


def generation_timing(duration: Fraction | int | float) -> dict[str, Any]:
    frames = frame_index(duration, "output.duration")
    length = _JOB_LENGTH_FRAME_VALUES
    if frames < length["min"] or frames > length["max"]:
        raise ValueError("job length frames 5..3600: requested duration exceeds the node grid")
    raw = smallest_h3_run_at_least(frames)
    if raw > length["max"]:
        raise ValueError("job length frames 5..3600: requested duration exceeds the node grid")
    return {"fps": 24, "requested_frames": frames, "raw_frames": raw,
            "trim_tail_frames": raw - frames, "duration": frames / 24}


@dataclass(frozen=True)
class GenerationInputs:
    canvas: Mapping[str, Any]
    placed: tuple[Mapping[str, Any], ...]
    grants: tuple[Mapping[str, Any], ...]
    conditioning: tuple[Mapping[str, Any], ...]
    prompt: str
    model: Mapping[str, Any]
    sampling: Mapping[str, Any]
    passes: tuple[Mapping[str, Any], ...] = ()
    branches: tuple[Mapping[str, Any], ...] = ()
    contribution_snapshot: Mapping[str, Any] | None = None
    guides: tuple[Mapping[str, Any], ...] = ()



def generation_inputs_from_bindings(*, references: list[str], prompt: str, frames: int,
                                    model: str, steps: int, seed: int,
                                    canvas_size: tuple[int, int] = DEFAULT_SIZE,
                                    sampler: str = "res_multistep", guidance: float = 0.95,
                                    scheduler: str = "simple", video_references: list[dict[str, Any]] | None = None,
                                    audio_references: list[dict[str, Any]] | None = None,
                                    adapter_strength: float | None = None, turbo_enabled: bool = True,
                                    character_swap_sha256: str = CHARACTER_SWAP_SHA256,
                                    turbo_filename: str = PIKA_REF2VA_FILENAME,
                                    video_shift: float = 12.0, audio_shift: float = 3.0,
                                    masked_edit: dict[str, Any] | None = None) -> GenerationInputs:
    """Adapt the existing binding interface while callers migrate to resolved inputs."""
    rows = []
    for i, binding in enumerate(references):
        rows.append({"occurrence": binding, "modality": "image", "trim": None,
                     "input_binding": {"binding": binding, "port": f"ref_images.ref_image_{i}"}, "tag": f"<Picture {i + 1}>"})
    audio_index = 0
    for i, reference in enumerate(video_references or []):
        input_binding = dict(reference)
        input_binding.setdefault("binding", f"video_reference_{i}")
        input_binding["port"] = f"ref_videos.ref_video_{i}"
        if input_binding.get("audio", True):
            audio_index += 1
            input_binding["soundtrack"] = {"port": f"ref_video_audios.ref_video_audio_{i}", "tag": f"<Audio {audio_index}>"}
        rows.append({"occurrence": input_binding["binding"], "modality": "video", "trim": None,
                     "input_binding": input_binding, "tag": f"<Video {i + 1}>"})
    for i, reference in enumerate(audio_references or []):
        input_binding = dict(reference)
        input_binding.setdefault("binding", f"audio_reference_{i}")
        input_binding["port"] = f"ref_audios.ref_audio_{i}"
        audio_index += 1
        rows.append({"occurrence": input_binding["binding"], "modality": "audio", "trim": input_binding.get("resolved_range"),
                     "input_binding": input_binding, "tag": f"<Audio {audio_index}>"})
    return GenerationInputs(
        canvas={"width": canvas_size[0], "height": canvas_size[1], "frames": frames},
        placed=({"occurrence": "legacy-source", "input_binding": masked_edit["source_binding"],
                 "start_time": masked_edit["start_time"], "frame_count": masked_edit["frame_load_cap"]},) if masked_edit else (),
        grants=({"stream": "video", "interval": [0, masked_edit["frame_load_cap"]],
                 "source_occurrence": "legacy-source", "region_raster": {"input_binding": masked_edit["mask_binding"],
                 "channel": masked_edit["mask_channel"], "kind": masked_edit.get("mask_kind", "image"),
                 "sampler_strength": masked_edit.get("strength", 1)}, "strength": masked_edit.get("strength", 1),
                 "seed": seed, "references": []},) if masked_edit else (), conditioning=tuple(rows),
        prompt=prompt, model={"base": model, "turbo_filename": turbo_filename, "adapter": ({"id": CHARACTER_SWAP_ID, "strength": adapter_strength,
                              "sha256": character_swap_sha256,
                              "size_bytes": character_swap_asset_size_bytes(character_swap_sha256)} if adapter_strength is not None else None)},
        sampling={"steps": steps, "seed": seed, "sampler": sampler, "guidance": guidance,
                  "scheduler": scheduler, "turbo_enabled": turbo_enabled,
                  "video_shift": video_shift, "audio_shift": audio_shift},
    )

@dataclass(frozen=True)
class _GraphLowering:
    name: str
    requires: tuple[str, ...]
    apply: Any


def _execute_graph_lowerings(lowerings: tuple[_GraphLowering, ...]):
    """Run fixed graph stages against their actual previously produced handles."""
    state: dict[str, Any] = {}
    for lowering in lowerings:
        missing = tuple(name for name in lowering.requires if name not in state)
        if missing:
            raise ValueError(f"generation graph lowering {lowering.name} requires missing handles {missing}")
        produced = lowering.apply(state)
        if not isinstance(produced, Mapping):
            raise ValueError(f"generation graph lowering {lowering.name} must return a handle mapping")
        state.update(produced)
    if "workflow" not in state:
        raise ValueError("generation graph lowerings did not produce a finalized workflow")
    return state["workflow"]


def _generation_lowerings(callbacks: Mapping[str, Any]) -> tuple[_GraphLowering, ...]:
    """Return the fixed executable graph contribution order."""
    return (
        _GraphLowering("model", (), callbacks["model"]),
        _GraphLowering("references", ("clip", "video_vae", "audio"), callbacks["references"]),
        _GraphLowering("masks", ("target", "shifted", "video_vae", "audio"), callbacks["masks"]),
        _GraphLowering("sample", ("sampling_model", "sampling_latent", "target", "video_vae", "audio"), callbacks["sample"]),
        _GraphLowering("compose", ("sampled", "video_vae", "audio"), callbacks["compose"]),
    )


def _model_asset_record(asset: Any) -> dict[str, Any]:
    row = {'name': asset.filename, 'url': asset.url, 'subdir': asset.subdir,
           'sha256': asset.sha256, 'size_bytes': asset.size_bytes}
    if asset.target_path is not None:
        row['target_path'] = asset.target_path
    if asset.hf_revision is not None:
        row['hf_revision'] = asset.hf_revision
    if asset.gated:
        row['gated'] = True
    return row


def select_native_model_pins(locked_models: Mapping[str, Any], job: Mapping[str, Any], *,
                             captured_models: list[Mapping[str, Any]] | None = None,
                             captured_turbo_name: str | None = None) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    """Pure single native selection authority for admission and graph building.

    Host lock values and the selected job are explicit inputs. Captured bundle
    inventory is supplied as data by its existing loader, never loaded here.
    """
    from vibecomfy.templates import ModelAsset
    sampling, model = job['sampling'], job['model']
    turbo_enabled = sampling.get('turbo_enabled', sampling.get('turbo', {}).get('enabled', True))
    turbo_filename = model.get('turbo_filename', PIKA_REF2VA_FILENAME)
    if captured_models is not None:
        asset = locked_models['loras/' + turbo_filename]
        row = {'name': turbo_filename, 'url': _required_locked_url(locked_models, 'loras/' + turbo_filename),
               'subdir': 'loras', 'sha256': asset.sha256.removeprefix('sha256:'),
               'size_bytes': asset.bytes, 'hf_revision': asset.revision}
        return {}, {str(index): dict(row if item.get('name') == captured_turbo_name else item)
                    for index, item in enumerate(captured_models)}
    adapters = model.get('adapters', [model['adapter']] if model.get('adapter') else [])
    adapter = adapters[0] if adapters else None
    adapter_strength = adapter.get('strength', 1) if adapter else None
    character_swap_sha256 = adapter.get('sha256', CHARACTER_SWAP_SHA256) if adapter else CHARACTER_SWAP_SHA256
    names = {
        "model": ("diffusion_models", "minimax_h3_ref2va_pruned_int8_convrot.safetensors"),
        "clip": ("text_encoders", "qwen3vl_32b_minimax_h3_int8_convrot.safetensors"),
        "video_vae": ("vae", "minimax_h3_video_vae_int8_convrot.safetensors"),
        "audio_vae": ("vae", "minimax_h3_audio_vae_fp32.safetensors"),
    }
    model_assets = {
        key: _locked_asset(locked_models, f"{subdir}/{name}", subdir=subdir)
        for key, (subdir, name) in names.items()
    }
    if turbo_enabled:
        model_assets["turbo_lora"] = _locked_asset(
            locked_models, f"loras/{turbo_filename}", filename=turbo_filename, subdir="loras")
    if adapter_strength is not None:
        model_assets["character_swap_lora"] = ModelAsset(
            filename=CHARACTER_SWAP_FILENAME,
            url=(f"https://huggingface.co/{CHARACTER_SWAP_REPOSITORY}/resolve/"
                 f"{CHARACTER_SWAP_REVISION}/{CHARACTER_SWAP_FILENAME}"),
            subdir="loras",
            sha256=character_swap_sha256,
            hf_revision=CHARACTER_SWAP_REVISION,
            size_bytes=adapter.get("size_bytes", CHARACTER_SWAP_SIZE_BYTES if character_swap_sha256 == CHARACTER_SWAP_SHA256 else None),
        )
    return names, {key: _model_asset_record(asset) for key, asset in model_assets.items()}


def native_runtime_requirements() -> dict[str, Any]:
    """The existing worker contract, shared by admission and graph emission."""
    return {
        "comfy_commit": facts().comfy_commit(),
        "comfy_version": "==0.36.0",
        "packages": {"torch": "==2.10.0+cu130", "comfy-kitchen": "==0.2.35", "comfy-aimdo": "==0.5.5"},
        "launch_flags": ["--use-ck-attention", "--disable-comfy-compiler"],
    }


def guide_crop(modality: str, frame: int, source_range: list[int], delivered_frames: int,
               *, label: str) -> dict[str, Any]:
    """Measure a guide against the delivered canvas, not the rounded sample tail.

    Source ranges are half-open native picture frames or 48 kHz PCM samples.
    A PCM trim is bounded to whole 40 Hz audio-latent ticks; no decoded
    adherence or exact output is claimed by this calculation.
    """
    if (type(frame) is not int or not 0 <= frame < delivered_frames):
        if modality == "audio":
            raise ValueError(f"{label}: guide starts past the delivered audio track or before zero")
        raise ValueError(f"{label}: guide frame is outside the delivered canvas")
    if (not isinstance(source_range, list) or len(source_range) != 2
            or any(type(t) is not int for t in source_range)
            or not 0 <= source_range[0] < source_range[1]):
        raise ValueError(f"{label}: guide requires a measured source interval")
    count = source_range[1] - source_range[0]
    if modality == "audio":
        ticks = LIMITS["guide"]["limits"]["audio_ticks_per_second"]["value"]
        remaining = round(Fraction(delivered_frames * ticks, 24)) - Fraction(frame * ticks, 24)
        available_ticks = remaining.numerator // remaining.denominator
        if available_ticks < 1:
            raise ValueError(f"{label}: guide starts past the delivered audio track")
        samples_per_tick = 48000 // ticks
        retained_samples = min(count, available_ticks * samples_per_tick)
        return {"retained_image_frames": None,
                "audio_crop": {"source_samples": count, "retained_samples": retained_samples,
                               "remaining_ticks": available_ticks,
                               "max_retained_ticks": min(available_ticks, (count + samples_per_tick - 1) // samples_per_tick),
                               "cropped": retained_samples < count}}
    if modality not in {"image", "video"}:
        raise ValueError(f"{label}: guide modality must be image, video or audio")
    if modality == "image" and count != 1:
        raise ValueError(f"{label}: image guide must be a single still")
    lattice = LIMITS["guide"]["limits"]["picture_clip_frames"]["value"]
    retained = 1 if count < lattice["first"] else lattice["first"] + ((count - lattice["first"]) // lattice["stride"]) * lattice["stride"]
    if frame + retained > delivered_frames:
        raise ValueError(f"{label}: {retained}-frame guide clip at frame {frame} would overrun the delivered canvas")
    return {"retained_image_frames": retained, "audio_crop": None}


def chain_guides(wf, guides, positive, latent, video_vae, audio_vae):
    """Lower ordered timed soft guides, sharing the same target latent."""
    from vibecomfy.nodes.core import LoadAudio, LoadImage, TrimAudioDuration
    from vibecomfy.nodes.videohelpersuite import VHS_LoadVideoFFmpeg
    from vibecomfy.templates import node

    for index, guide in enumerate(guides):
        binding = guide["binding"]
        modality = guide["modality"]
        if modality == "image":
            loader = LoadImage(image="", _id=binding)
            field = "image"
            media = loader.out("IMAGE")
        elif modality == "video":
            field = "video"
            loader = VHS_LoadVideoFFmpeg(
                custom_height=0, custom_width=0, force_rate=24, format="AnimateDiff",
                frame_load_cap=guide["retained_image_frames"],
                start_time=guide["source_range"][0] / 24, video="",
                videopreview={"hidden": False, "paused": False, "params": {}, "muted": False},
                _id=binding)
            media = loader.out("IMAGE")
        elif modality == "audio":
            field = "audio"
            loader = LoadAudio(audio="", _id=binding)
            media = TrimAudioDuration(audio=loader.out("audio"),
                                      start_index=guide["source_range"][0] / 48000,
                                      duration=guide["audio_crop"]["retained_samples"] / 48000).out("AUDIO")
        else:
            raise ValueError(f"unsupported timed guide modality {modality!r}")
        wf.register_input(binding, binding, field, "", type="CHOICE", default="", required=True, media_semantics=modality)
        if modality == "audio":
            guide_inputs = {"audio": media, "audio_vae": audio_vae}
            names, types = ["audio", "audio_vae"], ["AUDIO", "VAE"]
        else:
            guide_inputs = {"image": media, "vae": video_vae}
            names, types = ["image", "vae"], ["IMAGE", "VAE"]
        positive = node("MiniMaxH3AddGuide", _id=f"timed_guide_{index}", _outputs=("positive",),
                        _native_ports={"native_input_names": ["positive", "latent", "frame_idx", *names],
                                       "native_input_types": ["CONDITIONING", "LATENT", "INT", *types],
                                       "native_output_names": ["positive"], "native_output_types": ["CONDITIONING"]},
                        positive=positive, latent=latent, frame_idx=guide["resolved_frame"],
                        **guide_inputs).out("positive")
    return positive


def build_generation_workflow(inputs: GenerationInputs):
    """Build ordinary H3 nodes and one muxed sink, ready for canonical emission.

    ``masked_edit`` (keys ``source_binding``, ``start_time``, ``frame_load_cap``,
    ``mask_binding``, ``mask_channel``, optional ``mask_kind="video"`` and ``strength`` in 0..1) inserts the native spatial V2V node
    between the target latent and the sampler; it also permits zero references.
    The loader remains bounded to the requested source window. Only the planned
    H3 rounding tail is extended (last video frame, silent audio, black video masks);
    a genuinely short decoded source still fails the native node's fit checks.

    Graph shape depends only on reference list length. Filenames remain managed
    run bindings, not graph defaults; ordered slots bind Picture 1..N without
    implicit keyframe constraints.
    """
    references = [row["input_binding"]["binding"] for row in inputs.conditioning if row["modality"] == "image"]
    video_references = [dict(row["input_binding"]) for row in inputs.conditioning if row["modality"] == "video"]
    audio_references = [dict(row["input_binding"]) for row in inputs.conditioning if row["modality"] == "audio"]
    branches = inputs.branches or ({"encoder": "Omni"},)
    if len(branches) != 1:
        raise ValueError("generation currently supports exactly one branch")
    encoder = branches[0].get("encoder")
    if encoder not in ("Omni", "FirstFrame"):
        raise ValueError(f"unsupported branch encoder: {encoder!r}")
    if encoder == "FirstFrame" and (len(references) != 1 or video_references or audio_references):
        raise ValueError("FirstFrame requires exactly one image and no video or audio references")
    prompt = inputs.prompt
    frames = inputs.canvas["frames"]
    model = inputs.model["base"]
    adapter = inputs.model.get("adapter")
    adapter_strength = adapter["strength"] if adapter else None
    character_swap_sha256 = adapter.get("sha256", CHARACTER_SWAP_SHA256) if adapter else CHARACTER_SWAP_SHA256
    steps = inputs.sampling["steps"]
    seed = inputs.sampling["seed"]
    sampler = inputs.sampling.get("sampler", "res_multistep")
    guidance = inputs.sampling.get("guidance", 0.95)
    scheduler = inputs.sampling.get("scheduler", "simple")
    turbo_enabled = inputs.sampling.get("turbo_enabled", True)
    turbo_filename = inputs.model.get("turbo_filename", PIKA_REF2VA_FILENAME)
    video_shift = inputs.sampling.get("video_shift", 12.0)
    audio_shift = inputs.sampling.get("audio_shift", 3.0)
    spatial = next((grant for grant in inputs.grants if grant.get("stream") == "video" and grant.get("source_occurrence") and isinstance(grant.get("region_raster"), Mapping) and grant["region_raster"].get("input_binding")), None)
    masked_edit = None
    if spatial:
        source = next(item for item in inputs.placed if item.get("occurrence", item.get("occurrence_id")) == spatial["source_occurrence"])
        raster = spatial["region_raster"]
        masked_edit = {"source_binding": source["input_binding"], "start_time": source["start_time"],
                       "frame_load_cap": source["frame_count"], "mask_binding": raster["input_binding"],
                       "mask_channel": raster["channel"], "mask_kind": raster.get("sampler_kind", raster["kind"]),
                       "strength": raster["sampler_strength"],
                       **({"audio_source_binding": source["audio_input_binding"]} if source.get("audio_input_binding") else {}),
                       **({"audio_mask_binding": source["audio_mask_binding"]} if source.get("audio_mask_binding") else {})}
    from vibecomfy.nodes.core import (
        AudioConcat,
        BasicGuider,
        BasicScheduler,
        CLIPLoader,
        CropMask,
        EmptyAudio,
        EmptyImage,
        ImageBatch,
        ImageFromBatch,
        KSamplerSelect,
        LoadAudio,
        LoadImage,
        LoraLoaderModelOnly,
        RandomNoise,
        RepeatImageBatch,
        SamplerCustomAdvanced,
        TrimAudioDuration,
        UNETLoader,
        VAEDecode,
        VAEDecodeAudio,
        VAELoader,
    )
    from vibecomfy.nodes.videohelpersuite import VHS_LoadVideoFFmpeg, VHS_VideoCombine
    from vibecomfy.templates import ModelAsset, OutputSpec, ReadyMetadata, new_workflow, node

    if not 0 <= len(references) <= IMAGE_REFERENCE_CAPACITY:
        raise ValueError("this adapter supports at most nine image references")
    video_references = list(video_references or [])
    length = _JOB_LENGTH_FRAME_VALUES
    if frames < length["min"] or smallest_h3_run_at_least(frames) > length["max"]:
        raise ValueError("job length frames 5..3600: requested length exceeds the node grid")
    audio_references = list(audio_references or [])
    if len(video_references) > VIDEO_REFERENCE_CAPACITY:
        raise ValueError("this adapter requires at most three video references")
    if len(audio_references) > _BUILDER_SLOT_VALUES["audio"]:
        raise ValueError("this adapter supports at most three standalone audio references")
    names, model_pins = select_native_model_pins(_h3_locked_urls(), {'model': inputs.model, 'sampling': inputs.sampling})
    model_assets = {key: ModelAsset(filename=row['name'], **{name: value for name, value in row.items() if name != 'name'})
                    for key, row in model_pins.items()}
    if inputs.contribution_snapshot is not None:
        # The caller passes the already verified snapshot record; no assembly.
        snapshot_record = inputs.contribution_snapshot['document']
        expected = next(row['fields'].get('models', []) for row in snapshot_record['providers'] if row['id'] == 'h3_av.settings')
        if list(model_pins.values()) != expected:
            raise ValueError('native model pins differ from the admitted contribution snapshot')
    sources = facts().custom_node_sources()
    motion = sources["ComfyUI-H3-Motion-Context-MultiRef"]
    video_helper = sources["ComfyUI-VideoHelperSuite"]
    metadata = ReadyMetadata.build(
        capability="video", template_id="h3_av_reference_generation",
        models=model_assets,
        requirements={
            "runtime": native_runtime_requirements(),
            "custom_node_refs": [
                {"slug": "ComfyUI-H3-Motion-Context-MultiRef", "source": "git",
                 "url": motion.repository,
                 "commit": motion.revision,
                 "classes": ["MiniMaxH3AudioVAECompatibility"]
                            + (["H3V2VGranularFractionalDenoise"] if masked_edit else [])
                            + (["MiniMaxH3SetAVNoiseMask"] if masked_edit and masked_edit.get("audio_mask_binding") else [])},
                {"slug": "ComfyUI-VideoHelperSuite", "source": "git",
                 "url": video_helper.repository,
                 "commit": video_helper.revision,
                 "classes": (["VHS_LoadVideoFFmpeg"] if video_references or masked_edit or any(row["modality"] == "video" for row in inputs.guides) else []) + ["VHS_VideoCombine"]},
            ],
        },
    )
    with new_workflow(metadata, source_path=__file__) as wf:
        def lower_model(state):
            unet = UNETLoader(unet_name=model, weight_dtype="default", _id="model")
            clip = CLIPLoader(clip_name=names["clip"][1], type="minimax", device="default")
            video_vae = VAELoader(vae_name=names["video_vae"][1])
            audio_vae = VAELoader(vae_name=names["audio_vae"][1])
            audio = node("MiniMaxH3AudioVAECompatibility", _outputs=("audio_vae",), audio_vae=audio_vae.out("VAE"))
            attention = node("ModelAttentionBackend", _outputs=("MODEL",), model=unet.out("MODEL"), attention="comfy kitchen attention")
            upstream = attention.out("MODEL")
            if adapter_strength is not None:
                character_swap = LoraLoaderModelOnly(
                    model=upstream, lora_name=CHARACTER_SWAP_FILENAME,
                    strength_model=adapter_strength, _id="character_swap",
                )
                upstream = character_swap.out("MODEL")
            if turbo_enabled:
                turbo = LoraLoaderModelOnly(
                    model=upstream, lora_name=turbo_filename,
                    strength_model=guidance, _id="turbo_lora",
                )
                upstream = turbo.out("MODEL")
            shifted = node("MiniMaxH3SigmaShift", _outputs=("MODEL",), model=upstream, shift_audio=audio_shift, shift_video=video_shift)
            return {"clip": clip, "video_vae": video_vae, "audio": audio, "shifted": shifted}

        def lower_references(state):
            clip = state["clip"]
            video_vae = state["video_vae"]
            audio = state["audio"]
            refs = {}
            for index in range(len(references)):
                ident = f"reference_{index}"
                # Canonical emission deliberately clears media defaults. Keep the
                # template unbound and supply filenames only via managed run inputs
                # so emitting/reloading cannot change the graph's semantic digest.
                loaded = LoadImage(image="", _id=ident)
                wf.register_input(ident, ident, "image", "", type="CHOICE", default="", required=True, media_semantics="image")
                refs[f"ref_images.ref_image_{index}"] = loaded.out("IMAGE")
            video_audio_inputs: set[str] = set()
            for index, reference in enumerate(video_references):
                ident = str(reference.get("binding", f"video_reference_{index}"))
                loader = VHS_LoadVideoFFmpeg(
                    custom_height=0,
                    custom_width=0,
                    force_rate=24,
                    format="AnimateDiff",
                    frame_load_cap=int(reference.get("frame_load_cap", 0)),
                    start_time=float(reference.get("start_time", 0.0)),
                    video="",
                    videopreview={"hidden": False, "paused": False, "params": {}, "muted": False},
                    _id=ident,
                )
                wf.register_input(ident, ident, "video", "", type="CHOICE", default="", required=True, media_semantics="video")
                refs[f"ref_videos.ref_video_{index}"] = loader.out("IMAGE")
                if reference.get("audio", True):
                    audio_port = f"ref_video_audios.ref_video_audio_{index}"
                    refs[audio_port] = loader.out(2)
                    video_audio_inputs.add(audio_port)
            for index, reference in enumerate(audio_references):
                ident = str(reference.get("binding", f"audio_reference_{index}"))
                loader = LoadAudio(audio="", _id=ident)
                wf.register_input(ident, ident, "audio", "", type="CHOICE", default="", required=True, media_semantics="audio")
                audio_output = loader.out("audio")
                selected = reference.get("resolved_range")
                if isinstance(selected, list):
                    audio_output = TrimAudioDuration(audio=audio_output, start_index=float(selected[0]) / 48000, duration=float(selected[1] - selected[0]) / 48000).out("AUDIO")
                refs[f"ref_audios.ref_audio_{index}"] = audio_output
            if encoder == "FirstFrame":
                # The captured native workflow describes these ports; its schema
                # is marked unresolved, so live node compatibility remains unverified.
                target = node("MiniMaxH3ImageToVideo", _id="target", _outputs=("positive", "LATENT"),
                              _native_ports={
                                  "native_input_names": ["clip", "vae", "first_frame", "last_frame", "prompt", "width", "height", "length"],
                                  "native_input_types": ["CLIP", "VAE", "IMAGE", "IMAGE", "STRING", "INT", "INT", "INT"],
                                  "native_input_optional": [False, False, True, True, False, False, False, False],
                                  "native_output_names": ["positive", "LATENT"],
                                  "native_output_types": ["CONDITIONING", "LATENT"],
                              },
                              clip=clip.out("CLIP"), vae=video_vae.out("VAE"),
                              first_frame=refs["ref_images.ref_image_0"], prompt=prompt,
                              width=inputs.canvas["width"], height=inputs.canvas["height"], length=frames)
                return {"target": target, "positive": target.out("positive"), "references": refs}
            # Retain the pinned define_schema contract: the offline schema predates
            # this node. Declare only the exact dynamic reference ports used here.
            target_inputs = ["clip", "vae", "audio_vae", "prompt", "width", "height", "length", "ref_image_size", *refs]
            target = node("MiniMaxH3ReferenceToVideo", _id="target", _outputs=("positive", "LATENT"),
                          _native_ports={
                              "native_input_names": target_inputs,
                              "native_input_types": ["CLIP", "VAE", "VAE", "STRING", "INT", "INT", "INT", "COMBO", *["AUDIO" if name in video_audio_inputs or name.startswith("ref_audios.") else "IMAGE" for name in refs]],
                              "native_output_names": ["positive", "LATENT"],
                              "native_output_types": ["CONDITIONING", "LATENT"],
                          },
                          clip=clip.out("CLIP"), vae=video_vae.out("VAE"), audio_vae=audio.out("audio_vae"),
                          prompt=prompt, width=inputs.canvas["width"], height=inputs.canvas["height"], length=frames, ref_image_size="match", **refs)
            return {"target": target, "positive": target.out("positive"), "references": refs}

        def lower_masks(state):
            target = state["target"]
            shifted = state["shifted"]
            video_vae = state["video_vae"]
            audio = state["audio"]
            sampling_model = shifted.out("MODEL")
            sampling_latent = target.out("LATENT")
            if masked_edit:
                from vibecomfy.nodes.core import LoadImageMask
                source = VHS_LoadVideoFFmpeg(
                    custom_height=0, custom_width=0, force_rate=24, format="AnimateDiff",
                    frame_load_cap=int(masked_edit["frame_load_cap"]),
                    start_time=float(masked_edit["start_time"]), video="",
                    videopreview={"hidden": False, "paused": False, "params": {}, "muted": False},
                    # Match the existing vibecomfy.run source-node contract used
                    # by the packaged H3 continuation workflows.
                    _id="99",
                )
                wf.register_input(masked_edit["source_binding"], "99", "video", "",
                                  type="CHOICE", default="", required=True, media_semantics="video")
                source_frames = source.out("IMAGE")
                source_audio = source.out(2)
                if masked_edit.get("audio_source_binding"):
                    ident = masked_edit["audio_source_binding"]
                    prepared_audio = LoadAudio(audio="", _id=ident)
                    wf.register_input(ident, ident, "audio", "", type="CHOICE", default="", required=True, media_semantics="audio")
                    source_audio = prepared_audio.out("audio")
                source_count = int(masked_edit["frame_load_cap"])
                tail_frames = frames - source_count
                if source_count < 1 or tail_frames < 0:
                    raise ValueError("masked edit source window must contain 1..target frames")
                if tail_frames:
                    # Append a fixed R-N tail, never pad-to-length: missing requested
                    # frames must remain missing when the native node checks R.
                    last = ImageFromBatch(image=source_frames, batch_index=source_count - 1, length=1)
                    tail = RepeatImageBatch(image=last.out("IMAGE"), amount=tail_frames)
                    source_frames = ImageBatch(image1=source_frames, image2=tail.out("IMAGE")).out("IMAGE")
                    silence = EmptyAudio(duration=tail_frames / 24, sample_rate=44100, channels=2)
                    source_audio = AudioConcat(audio1=source_audio, audio2=silence.out("AUDIO"),
                                               direction="after").out("AUDIO")
                if masked_edit.get("mask_kind") == "video":
                    # Binary mask video: read the RED channel of the IMAGE output. The VHS MASK
                    # output is alpha-derived and must not be used.
                    mask_loader = VHS_LoadVideoFFmpeg(
                        custom_height=0, custom_width=0, force_rate=24, format="AnimateDiff",
                        frame_load_cap=int(masked_edit["frame_load_cap"]),
                        start_time=0.0, video="",
                        videopreview={"hidden": False, "paused": False, "params": {}, "muted": False},
                        _id=masked_edit["mask_binding"],
                    )
                    wf.register_input(masked_edit["mask_binding"], masked_edit["mask_binding"], "video", "",
                                      type="CHOICE", default="", required=True, media_semantics="video")
                    mask_frames = mask_loader.out("IMAGE")
                    if tail_frames:
                        # The internal tail grants no additional edit permissions.
                        preserve = EmptyImage(width=inputs.canvas["width"], height=inputs.canvas["height"], batch_size=tail_frames, color=0)
                        mask_frames = ImageBatch(image1=mask_frames, image2=preserve.out("IMAGE")).out("IMAGE")
                    mask = node("ImageToMask", _outputs=("MASK",), image=mask_frames,
                                channel=masked_edit["mask_channel"])
                else:
                    mask = LoadImageMask(image="", channel=masked_edit["mask_channel"], _id=masked_edit["mask_binding"])
                    wf.register_input(masked_edit["mask_binding"], masked_edit["mask_binding"], "image", "",
                                      type="CHOICE", default="", required=True, media_semantics="image")
                v2v_inputs = ["latent", "model", "vae", "audio_vae", "source_frames", "source_audio", "source_fps",
                              "mode", "global_strength", "inside_strength", "outside_strength", "audio_strength",
                              "source_fit", "crop", "mask_temporal_reduce", "invert_mask", "source_mask"]
                v2v = node("H3V2VGranularFractionalDenoise", _id="masked_edit",
                           _outputs=("LATENT", "MODEL", "diagnostics"),
                           _native_ports={
                               "native_input_names": v2v_inputs,
                               "native_input_types": ["LATENT", "MODEL", "VAE", "VAE", "IMAGE", "AUDIO", "FLOAT",
                                                      "COMBO", "FLOAT", "FLOAT", "FLOAT", "FLOAT", "COMBO", "COMBO",
                                                      "COMBO", "BOOLEAN", "MASK"],
                               "native_output_names": ["latent", "model", "diagnostics"],
                               "native_output_types": ["LATENT", "MODEL", "STRING"],
                           },
                           latent=target.out("LATENT"), model=shifted.out("MODEL"), vae=video_vae.out("VAE"),
                           audio_vae=audio.out("audio_vae"), source_frames=source_frames,
                           source_audio=source_audio, source_fps=24.0, mode="spatial",
                           global_strength=0.9995, inside_strength=masked_edit.get("strength", 1), outside_strength=0, audio_strength=0,
                           source_fit="start", crop="disabled", mask_temporal_reduce="max", invert_mask=False,
                           source_mask=mask.out("MASK"))
                sampling_model = v2v.out("MODEL")
                sampling_latent = v2v.out("LATENT")
                if masked_edit.get("audio_mask_binding"):
                    ident = masked_edit["audio_mask_binding"]
                    audio_mask_loader = VHS_LoadVideoFFmpeg(
                        custom_height=0, custom_width=0, force_rate=24, format="AnimateDiff",
                        frame_load_cap=frames, start_time=0.0, video="",
                        videopreview={"hidden": False, "paused": False, "params": {}, "muted": False}, _id=ident)
                    wf.register_input(ident, ident, "video", "", type="CHOICE", default="", required=True, media_semantics="video")
                    red = node("ImageToMask", _outputs=("MASK",), image=audio_mask_loader.out("IMAGE"), channel="red")
                    scalar = CropMask(mask=red.out("MASK"), x=0, y=0, width=1, height=1)
                    av_mask = node("MiniMaxH3SetAVNoiseMask", _id="audio_time_mask_apply", _outputs=("latent",),
                                   _native_ports={"native_input_names": ["latent", "audio_mask"],
                                                  "native_input_types": ["LATENT", "MASK"],
                                                  "native_output_names": ["latent"], "native_output_types": ["LATENT"]},
                                   latent=v2v.out("LATENT"), audio_mask=scalar.out("MASK"))
                    sampling_latent = av_mask.out("latent")
            return {"sampling_model": sampling_model, "sampling_latent": sampling_latent,
                    "video_vae": video_vae, "audio": audio}

        def lower_sample(state):
            sampling_model = state["sampling_model"]
            sampling_latent = state["sampling_latent"]
            target = state["target"]
            schedule = BasicScheduler(model=sampling_model, scheduler=scheduler, steps=steps, denoise=1.0, _id="schedule")
            selected = KSamplerSelect(sampler_name=sampler, _id="sampler")
            noise = RandomNoise(noise_seed=seed, _id="noise")
            guider = BasicGuider(model=sampling_model, conditioning=chain_guides(
                wf, inputs.guides, target.out("positive"), target.out("LATENT"),
                state["video_vae"].out("VAE"), state["audio"].out("audio_vae")))
            sampled = SamplerCustomAdvanced(guider=guider.out("GUIDER"), latent_image=sampling_latent,
                                           noise=noise.out("NOISE"), sampler=selected.out("SAMPLER"), sigmas=schedule.out("SIGMAS"))
            return {"sampled": sampled, "video_vae": state["video_vae"], "audio": state["audio"]}

        def lower_compose(state):
            sampled = state["sampled"]
            video_vae = state["video_vae"]
            audio = state["audio"]
            video = VAEDecode(samples=sampled.out("OUTPUT"), vae=video_vae.out("VAE"))
            sound = VAEDecodeAudio(samples=sampled.out("OUTPUT"), vae=audio.out("audio_vae"))
            movie = VHS_VideoCombine(images=video.out("IMAGE"), audio=sound.out("AUDIO"),
                                    frame_rate=24, loop_count=0, filename_prefix="h3_av/generated",
                                    format="video/h264-mp4", pingpong=False, save_output=True,
                                    crf=19, pix_fmt="yuv420p", save_metadata=False, trim_to_audio=False)
            input_rows = [
                ("prompt", "target", "prompt", prompt, "STRING"),
                ("model", "model", "unet_name", model, "CHOICE"),
                ("steps", "schedule", "steps", steps, "INT"),
                ("seed", "noise", "noise_seed", seed, "INT"),
                ("sampler", "sampler", "sampler_name", sampler, "COMBO"),
                ("scheduler", "schedule", "scheduler", scheduler, "COMBO"),
            ]
            if turbo_enabled:
                input_rows.append(("guidance", "turbo_lora", "strength_model", guidance, "FLOAT"))
            for name, ident, field, value, kind in input_rows:
                wf.register_input(name, ident, field, value, type=kind, default=value)
            return {"workflow": wf.finalize({}, outputs=[OutputSpec(
                node=movie, output_type="VHS_VideoCombine", name="video", artifact_kind="video",
                mime_type="video/mp4", filename_prefix="h3_av/generated", expected_cardinality="one",
            )])}

        callbacks = {"model": lower_model, "references": lower_references,
                     "masks": lower_masks, "sample": lower_sample, "compose": lower_compose}
        return _execute_graph_lowerings(_generation_lowerings(callbacks))

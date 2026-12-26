#!/usr/bin/env python3
"""Generate images from text prompts using local (vibecomfy) or cloud (fal) backends.


v2: model → mode → backend taxonomy.  ``--mode`` is required.
Backend dispatch goes through ``BackendAdapter``.
Features are validated per-mode.
"""

from __future__ import annotations

from astrid.core.model_catalog.schema import BackendSpec, ModeSpec, ModelEntry
from astrid.pack_api import AstridError
from astrid.pack_api import guard_canonical_entrypoint
from astrid.core.pack.entrypoint import warn_if_unledgered

guard_canonical_entrypoint('generation.generate_image')
import argparse
import hashlib
import json
import logging
import random
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from astrid.core._shared.result_manifest import complete_output_metadata
from astrid.pack_api import add_choice_arg
from astrid.pack_api import write_json_atomic
from astrid.core.generation import GENERATION_RESULT_KEY
from astrid.core.generation.storage_policy import (
    CLOUD_EDIT_STORAGE_POLICY,
    CLOUD_I2I_STORAGE_POLICY,
    CLOUD_T2I_STORAGE_POLICY,
    CLOUD_UNIFIED_EDIT_STORAGE_POLICY,
    ImageStoragePolicyError,
)
from astrid.core.generation.backends import (
    BackendAdapter,
    GenerationBackendRegistry,
    GenerationResult,
    load_default_generation_backend_registry,
)
from astrid.core.generation.backends.codex import codex_unavailable_reason
from astrid.pack_api import ModelRegistry
from astrid.core.util.png_metadata import embed_png_text
from astrid.packs.generation.shared._common import (
    _PROMPT_ENTRY_CONTROL_KEYS,
    _available_backend_ids,
    _check_required,
    _create_backend_adapter,
    _drop_unsupported,
    _feature_is_missing,
    _load_prompts,
    _managed_step_from_environment,
    _manifest_path_for_run_dir,
    _normalise_prompts,
    _resolve_seed,
    build_generation_manifest,
)
from astrid.packs.generation.shared._common import (
    _build_requested_params as _build_requested_params_base,
)
from astrid.packs.generation.shared._common import (
    _coerce_args as _coerce_args_base,
)
from astrid.packs.generation.shared._common import (
    _request_to_argv as _request_to_argv_base,
)
from astrid.packs.generation.actions.generate_image.task_adapter import (
    validate_shot_generation_recipe,
)

logger = logging.getLogger(__name__)

CODEX_BACKEND_ID = "codex"

_IMAGE_CLI_FEATURES: tuple[str, ...] = (
    "prompt",
    "negative_prompt",
    "seed",
    "count",
    "size",
    "image_ref",
    "mask_ref",
    "strength",
    "guidance_scale",
    "steps",
    "upscale_mode",
    "upscale_factor",
    "target_resolution",
    "noise_scale",
    "prompt_mode",
    "extra_refs",
)

_IMAGE_ARGV_FLAG_NAMES: tuple[str, ...] = (
    "mode",
    "prompt",
    "prompts_file",
    "model",
    "codex_model",
    "reasoning",
    "image_ref",
    "mask_ref",
    "execution",
    "style_ref",
    "brand_ref",
    "prompt_mode",
    "extra_refs",
    "count",
    "seed",
    "negative_prompt",
    "size",
    "quality",
    "background",
    "timeout",
    "strength",
    "guidance_scale",
    "steps",
    "upscale_mode",
    "upscale_factor",
    "target_resolution",
    "noise_scale",
    "env_file",
    "loras",
    "shot_generation_recipe",
    "jobs",
    "n",
    "output_format",
    "output_compression",
    "moderation",
) + tuple(f"image_ref_{index:02d}" for index in range(16))


# ---------------------------------------------------------------------------
# Thin wrappers that fill in image-specific parameters
# ---------------------------------------------------------------------------


def _build_requested_params(
    args: argparse.Namespace,
    *,
    prompt_text: str | None,
    prompt_entry: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Merge prompt-entry and CLI feature values into canonical params (image)."""
    return _build_requested_params_base(
        args,
        prompt_text=prompt_text,
        prompt_entry=prompt_entry,
        cli_features=_IMAGE_CLI_FEATURES,
        feature_transforms={"extra_refs": json.loads},
    )


def _request_to_argv(request: Any) -> list[str]:
    """Translate an executor-style request object into CLI argv (image)."""
    return _request_to_argv_base(request, _IMAGE_ARGV_FLAG_NAMES)


def _coerce_args(
    args_or_request: argparse.Namespace | list[str] | tuple[str, ...] | Any | None,
) -> argparse.Namespace:
    """Return a parsed args namespace from CLI argv, a namespace, or a request (image)."""
    return _coerce_args_base(args_or_request, build_parser, _IMAGE_ARGV_FLAG_NAMES)


# ---------------------------------------------------------------------------
# Image-only: LoRA parsing (comma-separated, '@' separator for path@scale)
# ---------------------------------------------------------------------------


def _parse_loras_arg(raw: str | None) -> list[str | dict[str, Any]]:
    """Parse the ``--loras`` CLI value into a list for the backend.

    Format: comma-separated tokens.  Each token is either:
    * A registry id (kebab-case, no ``@`` or ``://``) → passed as a str
    * A ``path@scale`` spec (URL or path containing ``://`` or ``.safetensors``
      followed by ``@`` and a float) → passed as ``{\"path\": ..., \"scale\": ...}``
    """
    if not raw or not raw.strip():
        return []
    result: list[str | dict[str, Any]] = []
    for token in raw.split(","):
        token = token.strip()
        if not token:
            continue
        # Check for path@scale syntax
        if "@" in token and ("://" in token or ".safetensors" in token):
            parts = token.rsplit("@", 1)
            path = parts[0].strip()
            try:
                scale = float(parts[1].strip())
            except (ValueError, IndexError):
                scale = 1.0
            result.append({"path": path, "scale": scale})
        else:
            # Registry id
            result.append(token)
    return result


# ---------------------------------------------------------------------------
# Image-only: Codex availability
# ---------------------------------------------------------------------------


def _resolve_codex_availability(
    args: argparse.Namespace,
) -> None:
    """Fail closed when explicitly requested Codex is unavailable."""
    if args.execution != CODEX_BACKEND_ID:
        return
    reason = codex_unavailable_reason()
    if reason is None:
        return
    recovery = (
        "install or enable Codex and retry, or submit a new request explicitly "
        "targeted to the cloud backend"
    )
    raise AstridError(
        f"Codex backend requested but unavailable ({reason})",
        recovery_command=recovery,
        code="CODEX_BACKEND_UNAVAILABLE",
        field="execution",
        fix=recovery,
    )


def _codex_entry(mode_name: str) -> tuple[ModelEntry, ModeSpec]:
    """Catalog-free entry for Codex execution.

    Codex drives its own ``image_generation`` tool, so no catalog
    ``(model, mode)`` cell selects anything: ``codex_model`` (when given)
    is the Codex model, and the backend reports the model it actually
    used. The entry therefore carries no catalog id, and receipts built
    from it record no catalog model.
    """
    requires = ("prompt",) if mode_name == "t2i" else ("prompt", "image_ref")
    supports = tuple(dict.fromkeys([
        *_IMAGE_CLI_FEATURES,
        "timeout",
        "reasoning",
        "quality",
        "background",
        "style_ref",
        "brand_ref",
        "codex_model",
        "diagnostics_retention_seconds",
    ]))
    mode_spec = ModeSpec(
        supports=supports,  # type: ignore[arg-type]
        requires=requires,  # type: ignore[arg-type]
        backends={"codex": BackendSpec(endpoint="codex/gpt-image")},
    )
    return ModelEntry(id="", modality="image", modes={mode_name: mode_spec}), mode_spec


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Generate images from text prompts via local or cloud backends.",
    )
    add_choice_arg(
        p,
        "--mode",
        values=("t2i", "i2i", "edit", "inpaint", "outpaint", "upscale"),
        required=True,
        help="Generation mode: t2i (text-to-image), i2i (image-to-image), "
        "edit (instruction-guided edit), inpaint, outpain, upscale.  "
        "Only t2i, i2i, edit are wired so far.",
    )
    prompt_group = p.add_mutually_exclusive_group()
    prompt_group.add_argument(
        "--prompt",
        help="Text prompt for generation.",
    )
    prompt_group.add_argument(
        "--prompts-file",
        type=Path,
        help="JSONL file of prompts (one object per line).",
    )
    p.add_argument(
        "--model",
        required=False,
        default=None,
        help="Model ID from the registry (e.g. 'z-image', 'flux-dev'). "
        "Required except for --execution codex, where a catalog model is "
        "ignored (with a warning); use --codex-model for the Codex model.",
    )
    p.add_argument("--codex-model", default=None)
    p.add_argument("--reasoning", choices=("low", "medium", "high", "xhigh"), default="high")
    p.add_argument(
        "--image-ref",
        dest="image_ref",
        help="Reference image path or URL for i2i/edit modes.",
    )
    p.add_argument("--style-ref", help="Additional Codex style reference image.")
    p.add_argument("--jobs", help=argparse.SUPPRESS)
    p.add_argument("--n", type=int, default=None, help=argparse.SUPPRESS)
    p.add_argument("--output-format", default=None)
    p.add_argument("--output-compression", type=int, default=None)
    p.add_argument("--moderation", default=None)
    for index in range(16):
        p.add_argument(f"--image-ref-{index:02d}", dest=f"image_ref_{index:02d}", default=None)
    p.add_argument("--brand-ref", help="Additional Codex brand reference image.")
    p.add_argument("--prompt-mode", choices=("agent", "verbatim"), default=None)
    p.add_argument("--extra-refs", default=None, help=argparse.SUPPRESS)
    p.add_argument(
        "--mask-ref",
        dest="mask_ref",
        help="Mask image path or URL for the bounded inpaint edit profile.",
    )
    p.add_argument(
        "--execution",
        required=True,
        help="Backend: 'local' (vibecomfy) or 'cloud' (fal).",
    )
    p.add_argument(
        "--storage-policy-version",
        dest="storage_policy_version",
        default=None,
        help=argparse.SUPPRESS,
    )
    p.add_argument(
        "--count",
        type=int,
        default=1,
        help="Number of images to generate (default 1).",
    )
    p.add_argument(
        "--seed",
        type=int,
        default=None,
        help="Deterministic seed (base_seed + i for sequential images).",
    )
    p.add_argument(
        "--negative-prompt",
        dest="negative_prompt",
        help="Text describing what to avoid.",
    )
    p.add_argument(
        "--size",
        help="Output dimensions, e.g. '1024x1024' or fal size preset.",
    )
    add_choice_arg(
        p,
        "--quality",
        values=("low", "medium", "high", "auto"),
        catalog="generation-codex-quality",
        default=None,
        help="Codex quality hint folded into the prompt (hint only).",
    )
    add_choice_arg(
        p,
        "--background",
        values=("transparent", "opaque", "auto"),
        catalog="generation-codex-background",
        default=None,
        help="Codex background hint folded into the prompt (hint only).",
    )
    p.add_argument(
        "--timeout",
        type=int,
        default=300,
        help="Codex per-image timeout seconds (default 300).",
    )
    p.add_argument(
        "--diagnostics-retention-seconds",
        type=int,
        default=None,
        help="Codex diagnostics managed-output retention in seconds (default 900).",
    )
    p.add_argument(
        "--strength",
        type=float,
        default=None,
        help="Denoising strength for i2i mode (0.0-1.0).",
    )
    p.add_argument(
        "--guidance-scale",
        type=float,
        dest="guidance_scale",
        default=None,
        help="Classifier-free guidance scale.",
    )
    p.add_argument(
        "--steps",
        type=int,
        default=None,
        help="Number of sampling steps.",
    )
    add_choice_arg(
        p,
        "--upscale-mode",
        values=("factor", "target"),
        catalog="generation-upscale-mode",
        default=None,
        help="Upscale mode: 'factor' (multiply dimensions) or 'target' (target resolution).",
    )
    p.add_argument(
        "--upscale-factor",
        type=float,
        default=None,
        help="Upscale factor (1-10) when --upscale-mode is 'factor' (e.g. 4 for 4x).",
    )
    add_choice_arg(
        p,
        "--target-resolution",
        values=("720p", "1080p", "1440p", "2160p"),
        catalog="generation-target-resolution",
        default=None,
        help="Target resolution when --upscale-mode is 'target'.",
    )
    p.add_argument(
        "--noise-scale",
        type=float,
        default=None,
        help="Noise scale (0-1) for the upscaler.",
    )
    p.add_argument(
        "--out",
        type=Path,
        default=None,
        help="Explicit output/staging directory (required; the runtime supplies this for managed tasks).",
    )
    p.add_argument(
        "--env-file",
        type=Path,
        help="Env file holding FAL_KEY (for cloud execution).",
    )
    p.add_argument(
        "--loras",
        default=None,
        help="Comma-separated LoRA registry ids and/or path@scale specs "
        "(e.g. 'flux-realism' or 'https://...lora.safetensors@0.8').",
    )
    p.add_argument(
        "--shot-generation-recipe",
        dest="shot_generation_recipe",
        type=json.loads,
        default=None,
        help="Validated frozen shot-generation recipe JSON.",
    )
    return p


# ---------------------------------------------------------------------------
# core entrypoints
# ---------------------------------------------------------------------------


def generate_core(
    args_or_request: argparse.Namespace | list[str] | tuple[str, ...] | Any | None,
) -> GenerationResult:
    args = _coerce_args(args_or_request)

    if args.out in (None, ""):
        raise AstridError(
            "generation.generate_image requires an explicit --out staging directory; "
            "invoke through the SDK/runtime for managed output",
            recovery_command="invoke generation.generate_image with a runtime project, or pass --out for explicit isolated tooling",
        )

    mode_name: str = args.mode  # explicit --mode required

    # --- load backend registry ----------------------------------------------
    try:
        backend_registry = load_default_generation_backend_registry()
    except Exception as exc:
        raise AstridError(
            f"Failed to load generation backend registry: {exc}",
            recovery_command="ensure generation backend packages are installed and retry",
        ) from exc

    # Codex needs no catalog model: a supplied one is ignored (warned and
    # kept out of every receipt), unless a shot recipe binds a catalog
    # model, in which case the catalog entry is still resolved for recipe
    # validation below.
    is_codex = args.execution == CODEX_BACKEND_ID
    recipe = getattr(args, "shot_generation_recipe", None)
    catalog_free_codex = is_codex and recipe is None
    warnings: list[dict[str, str]] = []
    if catalog_free_codex and args.model:
        ignored = args.model
        logger.warning(
            "ignoring catalog model %r for Codex execution; "
            "use --codex-model to select the Codex model",
            ignored,
        )
        warnings.append({
            "feature": "model",
            "reason": (
                "ignored for Codex execution: a catalog model is not a "
                "Codex model; use codex_model instead"
            ),
        })

    registry = None
    if catalog_free_codex:
        entry, mode_spec = _codex_entry(mode_name)
    else:
        if not args.model:
            if is_codex and recipe is not None:
                raise AstridError(
                    "shot_generation_recipe with Codex execution requires "
                    "a catalog --model bound by the recipe",
                    recovery_command="supply --model matching the recipe, or omit the recipe for a catalog-free Codex request",
                )
            raise AstridError(
                "--model is required for this execution",
                recovery_command="supply a catalog model ID, or use --execution codex for a catalog-free Codex request",
            )
        # --- load registry ---------------------------------------------------
        try:
            registry = ModelRegistry.load_default()
        except Exception as exc:
            raise AstridError(
                f"Failed to load model registry: {exc}",
                recovery_command="ensure model registry packages are installed and retry",
            ) from exc

        # --- validate (model, mode) pair exists ------------------------------
        try:
            entry, mode_spec = registry.get_by_mode(args.model, mode_name)
        except KeyError as exc:
            raise AstridError(
                f"Error: {exc}",
                recovery_command="check available models and modes with --help and retry with a valid (model, mode) pair",
            ) from exc
    # Receipts never record a catalog model for Codex execution.
    receipt_model = "" if is_codex else entry.id
    display_model = entry.id or "codex"

    if args.execution == "openai":
        from astrid.core.generation.backends.openai import OpenAIBackend
        if "openai" not in mode_spec.backends:
            raise AstridError("selected model/mode has no OpenAI backend")
        if args.jobs is None:
            raise AstridError("managed OpenAI execution requires authenticated frozen jobs")
        return OpenAIBackend(env_file=args.env_file).generate(
            entry, mode_name, vars(args), args.out.expanduser().resolve() / "images"
        )

    bounded_profile = getattr(args, "storage_policy_version", None)
    bounded_profiles = {
        CLOUD_T2I_STORAGE_POLICY.version: (None, "t2i"),
        CLOUD_I2I_STORAGE_POLICY.version: ("z-image", "i2i"),
        CLOUD_EDIT_STORAGE_POLICY.version: ("qwen-image-edit-2511", "edit"),
        CLOUD_UNIFIED_EDIT_STORAGE_POLICY.version: (None, None),
    }
    selected_storage_policy = None
    if bounded_profile is not None:
        expected_identity = bounded_profiles.get(bounded_profile)
        identity_matches = (
            expected_identity is not None
            and (
                expected_identity[1] is None
                or (
                    expected_identity[1] == mode_name
                    and (expected_identity[0] is None or expected_identity[0] == entry.id)
                )
            )
        )
        if not identity_matches or args.execution != "cloud":
            raise AstridError(
                f"storage policy {bounded_profile!r} does not match the admitted model/mode/backend",
                recovery_command="use the capability's declared storage policy",
            )
        selected_storage_policy = {
            CLOUD_T2I_STORAGE_POLICY.version: CLOUD_T2I_STORAGE_POLICY,
            CLOUD_I2I_STORAGE_POLICY.version: CLOUD_I2I_STORAGE_POLICY,
            CLOUD_EDIT_STORAGE_POLICY.version: CLOUD_EDIT_STORAGE_POLICY,
            CLOUD_UNIFIED_EDIT_STORAGE_POLICY.version: CLOUD_UNIFIED_EDIT_STORAGE_POLICY,
        }[bounded_profile]

    dropped_features: list[str] = []
    _resolve_codex_availability(args)
    if recipe is not None:
        validate_shot_generation_recipe(
            recipe,
            model=getattr(entry, "id", args.model),
            mode=mode_name,
            execution=getattr(args, "execution", None),
            resolved_settings=vars(args),
        )
    # --- check backend availability for --execution --------------------------
    if not catalog_free_codex and not registry.backend_available(args.model, mode_name, args.execution):
        available = ", ".join(_available_backend_ids(mode_spec))
        raise AstridError(
            f"model {args.model!r} mode {mode_name!r} has no "
            f"{args.execution!r} backend",
            valid_options=list(_available_backend_ids(mode_spec)),
            recovery_command=f"choose one of the available backends: {available}",
        )

    if selected_storage_policy is CLOUD_T2I_STORAGE_POLICY:
        try:
            selected_storage_policy.validate_task_request(
                model=entry.id,
                mode=mode_name,
                execution=args.execution,
                params=vars(args),
            )
        except ImageStoragePolicyError as exc:
            raise AstridError(
                str(exc),
                recovery_command=(
                    "use a typed cloud t2i request within the declared count "
                    "and size bounds"
                ),
            ) from exc
    elif (
        selected_storage_policy is CLOUD_UNIFIED_EDIT_STORAGE_POLICY
        and isinstance(getattr(args, "image_ref", None), Mapping)
    ):
        # GenericPackHost performs this descriptor admission before it
        # materializes CAS inputs. Standalone SDK callers may still supply a
        # typed descriptor, but the subprocess receives the host-materialized
        # path and must validate that path in the provider-boundary pass below.
        try:
            selected_storage_policy.validate_admission_request(
                model=entry.id,
                mode=mode_name,
                execution=args.execution,
                params=vars(args),
            )
        except ImageStoragePolicyError as exc:
            raise AstridError(
                str(exc),
                recovery_command="use one admitted source-only, Klein, or source-plus-mask edit profile",
            ) from exc

    # --- setup output directory ----------------------------------------------
    out = args.out.expanduser().resolve()
    images_dir = out / "images"
    images_dir.mkdir(parents=True, exist_ok=True)

    # --- load prompts --------------------------------------------------------
    if args.prompts_file:
        prompts = _load_prompts(args.prompts_file, entry.id, mode_name)
    else:
        # Prompt-less modes (e.g. upscale) do not require --prompt; the
        # model entry declares that via its `requires` list.
        if not args.prompt and "prompt" in mode_spec.requires:
            raise AstridError(
                "either --prompt or --prompts-file is required",
                recovery_command="provide --prompt 'your text' or --prompts-file path/to/prompts.jsonl",
            )
        prompts = [{"prompt": args.prompt, "model": entry.id}]

    # --- build adapter (dispatch through BackendAdapter) -------------
    adapter = _create_backend_adapter(
        backend_registry,
        args.execution,
        env_file=args.env_file,
    )
    # A host-admitted managed operation binds its provider call ID durably here.
    managed = _managed_step_from_environment()

    # --- resolve image_ref path (for manifest tracking) ----------------------
    image_ref_resolved: str | None = None
    if args.image_ref:
        ref = args.image_ref
        ref_path = Path(ref)
        if ref_path.exists():
            image_ref_resolved = str(ref_path.resolve())
        else:
            image_ref_resolved = ref

    # --- sequential N=1 generation loop -------------------------------------
    loras_parsed = _parse_loras_arg(args.loras)
    all_outputs: list[dict[str, Any]] = []
    generated_paths: list[Path] = []
    raw_count = args.count
    if (
        selected_storage_policy is not None
        and selected_storage_policy is not CLOUD_T2I_STORAGE_POLICY
        and raw_count != selected_storage_policy.max_count
    ):
        raise AstridError(
            "bounded cloud image profile requires one output for the whole task",
            recovery_command="use --count 1 for the declared bounded image profile",
        )
    count = max(1, raw_count or 1)
    prompt_text: str | None = None
    implicit_base_seed = (
        random.randint(0, 2**31 - 1)
        if selected_storage_policy is CLOUD_T2I_STORAGE_POLICY
        and args.seed is None
        else None
    )
    first_seed: int | None = None
    final_seed: int = 0
    model_actual: str = ""
    cost_usd: float | None = None
    duration_ms: int = 0
    request_id: str | None = None
    source_urls: list[str] | None = None
    all_applied_features: list[str] = []
    result_error = None
    bounded_policy = None

    for i in range(count):
        # Determine the prompt entry for this iteration
        if args.prompts_file:
            prompt_entry = prompts[i % len(prompts)]
            prompt_text = prompt_entry["prompt"]

            # Per-entry model override — re-validate (model, mode, backend)
            entry_override_model: str = prompt_entry.get("model", entry.id)
            if not catalog_free_codex and entry_override_model != args.model:
                # Mode field already validated in _normalise_prompts
                # (FLAG-004): skip row with warning if override fails validation
                skip_reason: str | None = None
                try:
                    entry, mode_spec = registry.get_by_mode(
                        entry_override_model, mode_name
                    )
                except KeyError as exc:
                    skip_reason = str(exc)
                if skip_reason is None and not registry.backend_available(
                    entry_override_model, mode_name, args.execution
                ):
                    available = ", ".join(sorted(mode_spec.backends))
                    skip_reason = (
                        f"model {entry_override_model!r} mode "
                        f"{mode_name!r} has no {args.execution!r} backend. "
                        f"Available: {available}"
                    )
                if skip_reason is not None:
                    logger.warning(
                        "skipping row %d (%r): %s",
                        i, prompt_text, skip_reason,
                    )
                    continue

            requested_params = _build_requested_params(
                args,
                prompt_text=prompt_text,
                prompt_entry=prompt_entry,
            )
            try:
                _check_required(
                    mode_spec,
                    mode_name,
                    entry.id or display_model,
                    requested_params,
                )
            except SystemExit as exc:
                logger.warning(
                    "skipping row %d (%r): %s",
                    i, prompt_text, exc.code,
                )
                continue
            params, extra_warns, extra_drops = _drop_unsupported(
                mode_spec,
                mode_name,
                entry.id or display_model,
                requested_params,
            )
            if args.execution == CODEX_BACKEND_ID:
                for control in ("prompt_mode", "extra_refs"):
                    if control in requested_params:
                        params[control] = requested_params[control]
            warnings.extend(extra_warns)
            dropped_features.extend(extra_drops)
            requested_seed = params.get("seed", args.seed)
            if requested_seed is None and implicit_base_seed is not None:
                requested_seed = implicit_base_seed
            seed = _resolve_seed(requested_seed, i)
        else:
            prompt_text = args.prompt
            requested_params = _build_requested_params(args, prompt_text=prompt_text)
            _check_required(mode_spec, mode_name, entry.id or display_model, requested_params)
            params, extra_warns, extra_drops = _drop_unsupported(
                mode_spec,
                mode_name,
                entry.id or display_model,
                requested_params,
            )
            if args.execution == CODEX_BACKEND_ID:
                for control in ("prompt_mode", "extra_refs"):
                    if control in requested_params:
                        params[control] = requested_params[control]
            warnings.extend(extra_warns)
            dropped_features.extend(extra_drops)
            requested_seed = args.seed
            if requested_seed is None and implicit_base_seed is not None:
                requested_seed = implicit_base_seed
            seed = _resolve_seed(requested_seed, i)

        if first_seed is None:
            first_seed = seed

        # --- build canonical params dict for adapter -------------------------
        params["seed"] = seed
        # Backend adapters must receive the execution identity that was
        # admitted at the task boundary.  In particular, the bounded cloud
        # i2i policy must not depend on a CLI-only value that was dropped by
        # the generic feature compiler.
        params["execution"] = args.execution
        params["count"] = 1  # N=1 per loop iteration
        if bounded_profile is not None:
            params["storage_policy_version"] = bounded_profile
        if loras_parsed:
            params["loras"] = loras_parsed
        if args.execution == CODEX_BACKEND_ID:
            params["timeout"] = args.timeout
            params["reasoning"] = args.reasoning
            params["diagnostics_retention_seconds"] = args.diagnostics_retention_seconds
            if args.codex_model:
                params["model"] = args.codex_model
            for reference_key in ("style_ref", "brand_ref"):
                if getattr(args, reference_key, None):
                    params[reference_key] = getattr(args, reference_key)
            if args.quality:
                params["quality"] = args.quality
            if args.background:
                params["background"] = args.background

        if bounded_profile is not None:
            bounded_policy = selected_storage_policy
            try:
                bounded_policy.validate_request(
                    model=entry.id,
                    mode=mode_name,
                    execution=args.execution,
                    params=params,
                )
            except ImageStoragePolicyError as exc:
                raise AstridError(
                    str(exc),
                    recovery_command="use one bounded cloud image output with explicit dimensions",
                ) from exc
        else:
            bounded_policy = None

        # --- dispatch to adapter ------------------------------------
        dispatch = {"managed": managed} if managed is not None else {}
        try:
            result: GenerationResult = adapter.generate(
                entry=entry,
                mode=mode_name,
                params=params,
                out_dir=images_dir,
                **dispatch,
            )
            generated_paths.extend(result.image_paths)

            # Convert GenerationResult to manifest output dicts
            for image_index, img_path in enumerate(result.image_paths):
                rel = str(img_path.relative_to(out))
                # Embed Astrid metadata as astrid_* tEXt chunks (PR-017).
                _embed_fields: dict[str, str] = {
                    "prompt": prompt_text or getattr(args, "prompt", ""),
                    "negative_prompt": getattr(args, "negative_prompt", None) or "",
                    "model_actual": result.model_actual,
                    "seed": str(seed),
                    "request_id": result.request_id or "",
                    "created": datetime.now(timezone.utc).isoformat(),
                }
                if receipt_model:
                    _embed_fields["model"] = receipt_model
                if params.get("loras"):
                    _embed_fields["loras"] = str(params["loras"])
                embed_png_text(img_path, _embed_fields)

                if bounded_policy is not None:
                    try:
                        bounded_policy.validate_final_output(
                            img_path,
                            index=len(generated_paths) - 1,
                        )
                    except ImageStoragePolicyError as exc:
                        raise AstridError(str(exc), recovery_command="retry with a smaller bounded image") from exc

                # Embedding metadata mutates the PNG, so settle the final bytes.
                content_hash = (
                    "sha256:"
                    + hashlib.sha256(img_path.read_bytes()).hexdigest()
                )
                output_entry: dict[str, Any] = {
                    "path": rel,
                    "name": "generated_images",
                    "ordinal": len(all_outputs),
                    "role": "result",
                    "is_primary": not all_outputs,
                    "content_hash": content_hash,
                    "bytes": img_path.stat().st_size,
                }
                if image_index < len(result.output_metadata):
                    output_entry.update(result.output_metadata[image_index])
                all_outputs.append(output_entry)

            final_seed = result.seed_used
            model_actual = result.model_actual
            cost_usd = result.cost_usd
            duration_ms = result.duration_ms
            request_id = result.request_id
            source_urls = result.source_urls
            result_error = result.error
            if result.applied_features:
                all_applied_features = list(result.applied_features)
        except BaseException:
            if all_outputs:
                try:
                    manifest_seed = (
                        first_seed
                        if selected_storage_policy is CLOUD_T2I_STORAGE_POLICY
                        and count > 1
                        and first_seed is not None
                        else final_seed
                    )
                    inputs, request = _build_inputs_request(
                        args, entry, mode_name, manifest_seed, prompt_text, image_ref_resolved,
                        receipt_model=receipt_model,
                    )
                    manifest = build_generation_manifest(
                        kind="generation.generate_image",
                        inputs=inputs,
                        outputs=all_outputs,
                        created=datetime.now(timezone.utc).isoformat(),
                        warnings=warnings,
                        modality=entry.modality,
                        model=receipt_model,
                        mode_used=mode_name,
                        model_actual=model_actual,
                        execution=args.execution,
                        request=request,
                        seed=manifest_seed,
                        dropped_features=dropped_features if dropped_features else None,
                        applied_features=all_applied_features if all_applied_features else None,
                        cost_usd=cost_usd,
                        duration_ms=duration_ms,
                        request_id=request_id,
                        source_urls=source_urls,
                    )
                    manifest_path = out / "manifest.json"
                    if loras_parsed:
                        manifest["loras"] = loras_parsed
                    if result.backend_metadata:
                        manifest["backend_metadata"] = result.backend_metadata
                    # Route output metadata through the shared contract.
                    manifest["outputs"] = complete_output_metadata(
                        manifest["outputs"], root_dir=out,
                    )
                    write_json_atomic(manifest_path, manifest)
                    if bounded_policy is not None:
                        try:
                            bounded_policy.validate_manifest(manifest_path)
                        except ImageStoragePolicyError:
                            manifest_path.unlink(missing_ok=True)
                except Exception:
                    pass
            raise

    # --- emit manifest -------------------------------------------------------
    manifest_seed = (
        first_seed
        if selected_storage_policy is CLOUD_T2I_STORAGE_POLICY
        and count > 1
        and first_seed is not None
        else final_seed
    )
    inputs, request = _build_inputs_request(
        args, entry, mode_name, manifest_seed, prompt_text, image_ref_resolved,
        receipt_model=receipt_model,
    )
    manifest = build_generation_manifest(
        kind="generation.generate_image",
        inputs=inputs,
        outputs=all_outputs,
        created=datetime.now(timezone.utc).isoformat(),
        warnings=warnings,
        modality=entry.modality,
        model=receipt_model,
        mode_used=mode_name,
        model_actual=model_actual,
        execution=args.execution,
        request=request,
        seed=manifest_seed,
        dropped_features=dropped_features if dropped_features else None,
        applied_features=all_applied_features if all_applied_features else None,
        cost_usd=cost_usd,
        duration_ms=duration_ms,
        request_id=request_id,
        source_urls=source_urls,
    )
    manifest_path = out / "manifest.json"
    if loras_parsed:
        manifest["loras"] = loras_parsed
    if result.backend_metadata:
        manifest["backend_metadata"] = result.backend_metadata
    # Route output metadata through the shared contract.
    manifest["outputs"] = complete_output_metadata(
        manifest["outputs"], root_dir=out,
    )
    write_json_atomic(manifest_path, manifest)
    if bounded_policy is not None:
        try:
            bounded_policy.validate_manifest(manifest_path)
        except ImageStoragePolicyError as exc:
            raise AstridError(str(exc), recovery_command="retry with a smaller bounded image") from exc

    generation_result = GenerationResult(
        image_paths=generated_paths,
        seed_used=final_seed,
        model_actual=model_actual,
        cost_usd=cost_usd,
        duration_ms=duration_ms,
        applied_features=list(all_applied_features),
        dropped_features=list(dropped_features),
        request_id=request_id,
        source_urls=source_urls,
        error=result_error,
        manifest=manifest,
        run_dir=out,
    )
    return generation_result


def _build_inputs_request(
    args: argparse.Namespace,
    entry: Any,
    mode_name: str,
    seed: int,
    prompt_text: str | None,
    image_ref_resolved: str | None,
    *,
    receipt_model: str | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Build inputs and request dicts for the image generation manifest."""
    requested_prompt = prompt_text or getattr(args, "prompt", None)
    request: dict[str, Any] = {
        "prompt": requested_prompt,
        "negative_prompt": getattr(args, "negative_prompt", None),
        "seed": seed,
        "count": max(1, args.count or 1),
        "size": getattr(args, "size", None),
        "mask_ref": getattr(args, "mask_ref", None),
        "image_ref_resolved": image_ref_resolved,
    }
    inputs: dict[str, Any] = {
        "mode": mode_name,
        "execution": args.execution,
        "prompt": requested_prompt,
        "seed": seed,
        "count": max(1, args.count or 1),
    }
    model_for_receipt = receipt_model if receipt_model is not None else entry.id
    if model_for_receipt:
        inputs["model"] = model_for_receipt
    for key in ("negative_prompt", "size", "image_ref", "mask_ref", "strength", "guidance_scale", "steps"):
        val = getattr(args, key, None)
        if val is not None:
            inputs[key] = val
    if args.execution == CODEX_BACKEND_ID:
        request["reasoning"] = inputs["reasoning"] = args.reasoning
        if args.diagnostics_retention_seconds is not None:
            request["diagnostics_retention_seconds"] = inputs["diagnostics_retention_seconds"] = args.diagnostics_retention_seconds
        if args.codex_model:
            request["codex_model"] = inputs["codex_model"] = args.codex_model
    if image_ref_resolved is not None:
        inputs["image_ref_resolved"] = image_ref_resolved
    recipe = getattr(args, "shot_generation_recipe", None)
    if recipe is not None:
        inputs["shot_generation_recipe"] = recipe
        request["shot_generation_recipe"] = recipe
    return inputs, request


# ---------------------------------------------------------------------------
# SDK / CLI entrypoints
# ---------------------------------------------------------------------------


def run_sdk(argv: list[str] | None = None) -> dict[str, Any]:
    """In-process entrypoint returning a JSON-safe payload dict.

    On success returns ``{GENERATION_RESULT_KEY: result, \"returncode\": 0}``.
    On failure returns a JSON-safe diagnostic with a non-zero ``returncode``,
    preserving the original exception type and message for the caller.

    Subprocess / CLI compatibility is preserved through ``main()`` and the
    ``__main__`` guard at the bottom of this module.
    """
    try:
        result = generate_core(argv)
    except AstridError as exc:
        diagnostic: dict[str, Any] = {
            "type": "AstridError",
            "cause": exc.cause,
            "recovery_command": exc.recovery_command,
        }
        if exc.valid_options:
            diagnostic["valid_options"] = exc.valid_options
        return {"returncode": 1, "error": diagnostic}
    except SystemExit as exc:
        code = exc.code
        if isinstance(code, int) and code != 0:
            returncode = code
        elif code and str(code):
            returncode = 1
        else:
            returncode = 0
        return {
            "returncode": returncode,
            "error": {
                "type": "SystemExit",
                "message": str(code) if code else "",
            },
        }
    except Exception as exc:
        return {
            "returncode": 1,
            "error": {
                "type": type(exc).__name__,
                "message": str(exc),
            },
        }
    return {"returncode": 0, GENERATION_RESULT_KEY: result}


def main(argv: list[str] | None = None) -> int:
    warn_if_unledgered()
    result = generate_core(argv)
    manifest_path = _manifest_path_for_run_dir(result.run_dir)
    print(f"manifest={manifest_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Build-time ``/object_info`` projection sealed into a rented image (133/M9).

The Modal image is built without the model Volume mounted, so a ComfyUI
``/object_info`` read at build time returns **empty** model-filename dropdowns
(``ckpt_name``, ``lora_name``, ...).  M9 captures ``/object_info`` exactly once
at image build into ``/astrid-baked/object-info.json`` and seals its SHA-256
into the baked manifest *and* into the paid-request build commitment, so a
rebuilt image cannot reuse a prior approval.

Because the Volume is unmounted during the build, dropdown values are
normalized to :data:`PLACEHOLDER` here.  ``check_job`` validates model
filenames separately against the CPU ``sync_models`` Volume inventory, and
parity is defined as ``live == sealed + inventory`` (see :func:`parity_holds`).

This module is pure: no network, no GPU, no ComfyUI.  It is the shared home for
the projection, its digest and the fail-closed refusal shape; the image build
and ``check_job`` both consume it.

Whose seal a build commitment binds (133/R1.1b): the *selected deployment's*.
A submitting host has no ``/astrid-baked`` to speak for the deployment it is
about to pay for, so the machine that resolves the deployment hands off the
digest the deployment's own image manifest sealed
(:func:`deployment_seal_handoff`) and :func:`sealed_object_info_sha256` binds
that first. The manifest on the local disk is read only where no deployment was
handed off: inside a baked image it *is* the deployment's, and a genuinely
local job with none binds no seal.
"""
from __future__ import annotations

import hashlib
import json
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Any, Iterable, Iterator, Mapping, Sequence

#: Where the image build writes the captured projection.
BAKED_DIR = "/astrid-baked"
OBJECT_INFO_NAME = "object-info.json"
MANIFEST_NAME = "baked-manifest.json"
SCHEMA = "astrid.baked-manifest/v1"

#: Stands in for a dropdown value that is empty because the model Volume is not
#: mounted during image build.  Never a real filename (``\x00`` is illegal in a
#: path), so a normalized value can never be mistaken for a shipped model.
PLACEHOLDER = "\x00unmounted\x00"

#: ComfyUI input names whose value is a model filename chosen from a dropdown.
MODEL_DROPDOWN_INPUTS = frozenset({
    "ckpt_name", "lora_name", "unet_name", "vae_name", "clip_name",
    "clip_vision_name", "clip_vision_output_name", "control_net_name",
    "style_model_name", "gligen_name", "model_name", "diffusion_model_name",
    "ipadapter_file", "text_encoder_name", "upscale_model_name",
    "sam_model_name", "detector_model_name", "bbox_detector_name",
    "grounding_dino_model_name", "ultralytics_model_name",
})


class BakedManifestError(ValueError):
    """The baked manifest or the sealed projection is missing, malformed or tampered."""


def canonical_bytes(value: Any) -> bytes:
    """Deterministic UTF-8 encoding used for every digest in this module."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")


def _dropdown_options(spec: Any) -> list[Any] | None:
    """Return the options list of a ComfyUI dropdown input, or ``None``."""
    if isinstance(spec, (list, tuple)) and spec and isinstance(spec[0], list):
        return spec[0]
    return None


def _normalize_spec(spec: Any, name: str) -> tuple[Any, bool]:
    """Normalize one input spec; return ``(spec, changed)``."""
    options = _dropdown_options(spec)
    if options is None or name not in MODEL_DROPDOWN_INPUTS:
        return spec, False
    # Drop the values, keep the spec's trailing metadata (index 1+).
    tail = list(spec[1:])
    return [[PLACEHOLDER], *tail], True


def normalize_object_info(object_info: Mapping[str, Any]) -> tuple[dict[str, Any], dict[str, int]]:
    """Return a deep copy with model-filename dropdowns replaced by :data:`PLACEHOLDER`.

    Also returns per-class provenance: how many inputs were normalized in each
    node class, so the manifest can record where the projection was rewritten.
    """
    if not isinstance(object_info, Mapping):
        raise BakedManifestError("object_info must be a mapping")
    normalized: dict[str, Any] = {}
    provenance: dict[str, int] = {}
    for class_name, spec in object_info.items():
        if not isinstance(spec, Mapping):
            normalized[class_name] = spec
            continue
        node = dict(spec)
        count = 0
        for bucket_name in ("input",):
            bucket = node.get(bucket_name)
            if not isinstance(bucket, Mapping):
                continue
            new_bucket: dict[str, Any] = {}
            for group_name, group in bucket.items():
                if not isinstance(group, Mapping):
                    new_bucket[group_name] = group
                    continue
                new_group: dict[str, Any] = {}
                for input_name, input_spec in group.items():
                    replacement, changed = _normalize_spec(input_spec, input_name)
                    count += int(changed)
                    new_group[input_name] = replacement
                new_bucket[group_name] = new_group
            node[bucket_name] = new_bucket
        normalized[class_name] = node
        if count:
            provenance[class_name] = count
    return normalized, provenance


def object_info_sha256(object_info: Mapping[str, Any]) -> str:
    """Seal digest of the *normalized* projection: ``sha256:<hex>``."""
    normalized, _ = normalize_object_info(object_info)
    return "sha256:" + hashlib.sha256(canonical_bytes(normalized)).hexdigest()


def write_baked_manifest(path: str | Path, *, object_info_sha256: str,
                         provenance: Mapping[str, int] | None = None,
                         required_nodes: Iterable[str] = ()) -> dict[str, Any]:
    """Write the sealed manifest the image build and ``check_job`` both read."""
    _validate_seal(object_info_sha256)
    document = {
        "schema": SCHEMA,
        "object_info_path": OBJECT_INFO_NAME,
        "object_info_sha256": object_info_sha256,
        "provenance": dict(sorted((provenance or {}).items())),
        "required_nodes": sorted(set(required_nodes)),
    }
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(canonical_bytes(document) + b"\n")
    return document


def read_baked_manifest(path: str | Path) -> dict[str, Any]:
    """Read and validate a sealed manifest; refuse a missing or tampered one."""
    target = Path(path)
    try:
        document = json.loads(target.read_text(encoding="utf-8"))
    except OSError as exc:
        raise BakedManifestError(f"baked manifest is missing ({target})") from exc
    except (ValueError, UnicodeDecodeError) as exc:
        raise BakedManifestError("baked manifest is malformed") from exc
    if not isinstance(document, Mapping) or document.get("schema") != SCHEMA:
        raise BakedManifestError("baked manifest has an unknown schema")
    _validate_seal(document.get("object_info_sha256"))
    if not isinstance(document.get("object_info_path"), str) or not document["object_info_path"]:
        raise BakedManifestError("baked manifest names no object-info path")
    return dict(document)


def read_sealed_object_info(baked_dir: str | Path) -> tuple[dict[str, Any], dict[str, Any]]:
    """Read ``/astrid-baked`` and verify the projection still matches its seal."""
    root = Path(baked_dir)
    manifest = read_baked_manifest(root / MANIFEST_NAME)
    projection_path = root / manifest["object_info_path"]
    try:
        projection = json.loads(projection_path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise BakedManifestError(f"sealed object-info is missing ({projection_path})") from exc
    except (ValueError, UnicodeDecodeError) as exc:
        raise BakedManifestError("sealed object-info is malformed") from exc
    if object_info_sha256(projection) != manifest["object_info_sha256"]:
        raise BakedManifestError("sealed object-info differs from its manifest digest")
    return manifest, projection


def _live_dropdown_values(object_info: Mapping[str, Any]) -> dict[str, set[str]]:
    """Every dropdown value present in a live ``/object_info``, by input name."""
    seen: dict[str, set[str]] = {}
    for spec in object_info.values():
        if not isinstance(spec, Mapping):
            continue
        bucket = spec.get("input")
        if not isinstance(bucket, Mapping):
            continue
        for group in bucket.values():
            if not isinstance(group, Mapping):
                continue
            for name, input_spec in group.items():
                if name not in MODEL_DROPDOWN_INPUTS:
                    continue
                options = _dropdown_options(input_spec)
                if options is None:
                    continue
                seen.setdefault(name, set()).update(str(value) for value in options)
    return seen


def parity_holds(*, live: Mapping[str, Any], sealed: Mapping[str, Any],
                 inventory: Iterable[str]) -> bool:
    """``live == sealed + inventory`` per model-filename input.

    ``sealed`` is the build-time projection (dropdown values collapsed to
    :data:`PLACEHOLDER`); ``inventory`` is the CPU ``sync_models`` Volume
    filename set.  The live Volume may therefore *add* loader filenames the
    build could not see, but must never lose one or invent one.
    """
    sealed_norm, _ = normalize_object_info(sealed)
    sealed_values = _live_dropdown_values(sealed_norm)
    live_values = _live_dropdown_values(live)
    stock = {str(name) for name in inventory}
    for name, values in live_values.items():
        expected = (sealed_values.get(name, set()) - {PLACEHOLDER}) | stock
        if values != expected:
            return False
    # A sealed input that vanished entirely is drift too.
    for name in sealed_values:
        if name not in live_values:
            return False
    return True


def cpu_import_failed(*, node: str, pack: str, error_class: str,
                      then_argv: Sequence[str]) -> dict[str, Any]:
    """The fail-closed refusal for a node that cannot be imported on the CPU.

    Import uncertainty is never permission to spend: the caller refuses the job
    and names a human-boundary recovery step in ``fixes[].then_argv``.
    """
    if not (node and pack and error_class):
        raise BakedManifestError("cpu_import_failed requires node, pack and error class")
    if not then_argv:
        raise BakedManifestError("cpu_import_failed requires a recovery argv")
    return {
        "reason": "cpu_import_failed",
        "node": node,
        "pack": pack,
        "error_class": error_class,
        "fixes": [{"kind": "human", "then_argv": [str(part) for part in then_argv]}],
    }


def bind_object_info(proposal: Mapping[str, Any], *, object_info_sha256: str) -> dict[str, Any]:
    """Fold the sealed projection digest into a build-commitment proposal.

    The paid request commits to ``build_commitment`` (see
    :func:`astrid.core.generation.placement.paid_request_sha256`), so binding the
    projection here is what makes a rebuilt image unable to reuse a prior
    approval: a different ``object_info_sha256`` yields a different ``digest``.
    """
    _validate_seal(object_info_sha256)
    if not isinstance(proposal, Mapping) or not isinstance(proposal.get("digest"), str):
        raise BakedManifestError("build commitment proposal has no digest")
    bound = dict(proposal)
    bound["digest"] = "sha256:" + hashlib.sha256(canonical_bytes({
        "namespace": proposal.get("namespace"),
        "digest": proposal["digest"],
        "object_info_sha256": object_info_sha256,
    })).hexdigest()
    bound["object_info_sha256"] = object_info_sha256
    return bound


def sealed_object_info_sha256(baked_dir: str | Path | None = None) -> str | None:
    """The sealed projection digest an H3 build commitment binds, or ``None`` when none is known.

    The selected deployment's own seal comes first: a machine that read the
    deployment's image manifest hands it off with :func:`deployment_seal_handoff`,
    and what that deployment sealed is what the commitment must bind, whatever
    this host has on disk. Otherwise the manifest at ``baked_dir`` (default
    :data:`BAKED_DIR`) is read where one exists: inside a baked image it is the
    deployment's own manifest, and a genuinely local job with none binds no
    seal, as before.
    """
    handed_off = _DEPLOYMENT_SEAL.get()
    if handed_off is not None:
        _validate_seal(handed_off)
        return handed_off
    manifest_path = Path(BAKED_DIR if baked_dir is None else baked_dir) / MANIFEST_NAME
    if not manifest_path.exists():
        return None
    return read_baked_manifest(manifest_path)["object_info_sha256"]


#: The seal of the selected deployment, handed off by the machine that read it from the
#: deployment itself. ``None`` wherever no machine handed one off.
_DEPLOYMENT_SEAL: ContextVar[str | None] = ContextVar("astrid_deployment_seal", default=None)


def deployment_seal() -> str | None:
    """The seal the selected deployment reported, while a machine's handoff is in force."""
    return _DEPLOYMENT_SEAL.get()


@contextmanager
def deployment_seal_handoff(seal: str) -> Iterator[None]:
    """Scope ``seal`` as the selected deployment's own sealed projection digest.

    A machine that resolved a deployment hands off what the deployment's image
    manifest sealed, so a build commitment proposed on the submitting host binds
    *that* digest rather than whatever this host has at ``/astrid-baked``. The
    handoff lasts only inside the block: it never outlives the attempt that
    established it.
    """
    _validate_seal(seal)
    token = _DEPLOYMENT_SEAL.set(seal)
    try:
        yield
    finally:
        _DEPLOYMENT_SEAL.reset(token)


def is_seal(value: Any) -> bool:
    """Whether ``value`` is a sealed projection digest: ``sha256:<64 lower hex>``."""
    return (isinstance(value, str) and value.startswith("sha256:")
            and len(value) == len("sha256:") + 64
            and all(ch in "0123456789abcdef" for ch in value[len("sha256:"):]))


def _validate_seal(value: Any) -> None:
    if not is_seal(value):
        raise BakedManifestError("object_info_sha256 must be 'sha256:<64 hex>'")

"""The runtime-data-root deployment pin registry of the ``modal`` machine (Plan 146 DP-1).

The deployed worker is no longer pinned by a literal in the pack source. The pin
lives as JSON under ``resolve_runtime_data_root() / "deployments"`` — outside every
repository root, so recording or redeploying the worker never changes the pack's own
identity (``pack_digest``). An operator selects one approved deployment by an opaque,
allowlisted profile name (``^[a-z0-9][a-z0-9_-]{0,63}$``); nothing selects a
deployment by a raw path or by an ``image_id`` some caller happened to know.

One profile document names the approved builds of one profile. Each build is filed
under the canonical key of its ``build_identity``:

    {
      "schema": "astrid.cloud_tools.deployment-registry/v1",
      "profile": "h3",
      "app": "astrid-cloud-tools", "environment": "main", "function": "run_job",
      "cache_volume": "astrid-r18-h3av-weights", "max_run_seconds": 600,
      "deployments": {
        "<build_identity key>": {
          "build_identity": {"base_engine_revision": "...", "recipe": "linux-x86_64-cu130",
                             "overlay_code_digest": "sha256:...", "gpu": "L40S"},
          "image_id": "im-...",
          "baked_manifest_sha256": "sha256:...",
          "object_info_sha256": "sha256:...",
          "price_card": {"usd_micros_per_second": 0, "setup_usd_micros": 0,
                         "storage_usd_micros": 0, "transfer_usd_micros": 0},
          "approved_at": "2026-12-26T00:00:00Z",
          "source": "astrid cloud_tools deploy --profile h3"
        }
      }
    }

``build_identity`` is what a call is bound to: the recipe/base-engine revision, the
overlay's image identity and the pinned GPU. ``gpu`` is part of it, so a build that
only changes the GPU is a different, separately-approved build.

Nothing here deploys, builds an image, spends money or reads a credential: it reads
and validates a document an operator recorded and returns the flat record the machine
and its transport consume. ``active`` is the one entry point the machine uses; it
resolves the profile named by ``ASTRID_MODAL_DEPLOYMENT_PROFILE`` (the operator CLI's
``--profile``) and falls back to the unpinned record that refuses every submission.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path
from typing import Any, Mapping

from astrid.packs.cloud_tools.transport import DEPLOYMENT_FIELDS

#: The directory under the runtime data root that holds the profile documents.
REGISTRY_DIRNAME = "deployments"
#: The variable an operator names the profile with; the CLI's ``--profile`` sets it.
PROFILE_ENV = "ASTRID_MODAL_DEPLOYMENT_PROFILE"
#: A profile name is opaque and allowlisted: never a path, never an image ID a caller knows.
PROFILE_NAME = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
SCHEMA = "astrid.cloud_tools.deployment-registry/v1"
#: The image fields a call is bound to. ``gpu`` is part of the identity.
BUILD_IDENTITY_FIELDS = ("base_engine_revision", "recipe", "overlay_code_digest", "gpu")
#: The four approved prices a build's price card carries.
PRICE_FIELDS = ("usd_micros_per_second", "setup_usd_micros", "storage_usd_micros", "transfer_usd_micros")
#: The deployment-wide header a profile document carries beside its builds.
HEADER_FIELDS = ("app", "environment", "function", "cache_volume", "max_run_seconds")
#: The fields one approved build stores.
ENTRY_FIELDS = frozenset({"build_identity", "image_id", "baked_manifest_sha256", "object_info_sha256",
                          "price_card", "approved_at", "source"})
_SEAL = re.compile(r"^sha256:[0-9a-f]{64}$")

#: The unpinned record every submission refuses against until a profile is selected.
_UNPINNED = {
    "app": "astrid-cloud-tools",
    "environment": "main",
    "function": "run_job",
    "image_id": None,
    "cache_volume": "astrid-r18-h3av-weights",
    "gpu": "L40S",
    "max_run_seconds": 600,
    "usd_micros_per_second": None,
    "setup_usd_micros": None,
    "storage_usd_micros": None,
    "transfer_usd_micros": None,
    "baked_manifest_sha256": None,
    "object_info_sha256": None,
    "build_identity": None,
}


class DeploymentPinRefused(ValueError):
    """A profile cannot be selected, or its document is not a valid deployment pin."""


def registry_directory(data_root: str | Path | None = None) -> Path:
    """The directory the deployment profiles live in, under the runtime data root."""
    if data_root is None:
        from astrid.sdk.storage_root import resolve_runtime_data_root

        data_root = resolve_runtime_data_root()
    return Path(data_root) / REGISTRY_DIRNAME


def profile_path(profile: str, *, data_root: str | Path | None = None) -> Path:
    """The file one named profile must live at.

    The name is allowlisted first, so it can never be a path: a caller that passes
    ``../outside`` or ``images/im-1`` is refused for naming a profile, not for naming
    a file that happens to be missing.
    """
    if not isinstance(profile, str) or PROFILE_NAME.match(profile) is None:
        raise DeploymentPinRefused(
            "a deployment profile is an opaque allowlisted name "
            "(^[a-z0-9][a-z0-9_-]{0,63}$), never a path or an image ID")
    return registry_directory(data_root) / f"{profile}.json"


def build_identity(*, base_engine_revision: str, recipe: str, overlay_code_digest: str,
                   gpu: str) -> dict[str, str]:
    """One build identity, validated: the four image fields a call is bound to."""
    identity = {"base_engine_revision": base_engine_revision, "recipe": recipe,
                "overlay_code_digest": overlay_code_digest, "gpu": gpu}
    return _validate_identity(identity)


def identity_key(identity: Mapping[str, Any]) -> str:
    """The canonical key one build identity is filed under: a sha256 over its JSON."""
    validated = _validate_identity(identity)
    body = json.dumps(validated, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def select(profile: str, *, build_identity: Mapping[str, Any] | None = None,
           data_root: str | Path | None = None) -> dict[str, Any]:
    """The approved deployment record of ``profile``, from the runtime-data-root registry.

    A profile with exactly one approved build needs no build identity. A profile with
    several requires the caller to name the build identity it expects; an identity no
    build is filed under is refused rather than silently resolved to a near miss.
    """
    document = read_document(profile, data_root=data_root)
    deployments = document["deployments"]
    if build_identity is None:
        if len(deployments) != 1:
            raise DeploymentPinRefused(
                f"deployment profile {profile!r} records {len(deployments)} approved builds; "
                "name the build identity to select")
        key = next(iter(deployments))
    else:
        key = identity_key(build_identity)
        if key not in deployments:
            raise DeploymentPinRefused(
                f"deployment profile {profile!r} records no approved build for that build identity")
    entry = _validate_entry(key, deployments[key])
    return _record(profile, document, entry)


def read_document(profile: str, *, data_root: str | Path | None = None) -> dict[str, Any]:
    """Read and validate one profile document, or refuse for the caller to fix."""
    path = profile_path(profile, data_root=data_root)
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        raise DeploymentPinRefused(f"no deployment profile {profile!r} is recorded at {path}") from exc
    except OSError as exc:
        raise DeploymentPinRefused(f"deployment profile {profile!r} could not be read: {exc}") from exc
    try:
        document = json.loads(text)
    except ValueError as exc:
        raise DeploymentPinRefused(f"deployment profile {profile!r} is not JSON: {exc}") from exc
    return _validate_document(document, profile)


def active(*, environ: Mapping[str, str] | None = None,
           data_root: str | Path | None = None) -> dict[str, Any]:
    """The selected deployment record: the profile the environment names, else unpinned.

    With no profile named, the unpinned record refuses every submission and names the
    missing pin, exactly as the pack did before a profile was recorded.
    """
    environ = os.environ if environ is None else environ
    profile = str(environ.get(PROFILE_ENV, "")).strip()
    if not profile:
        return dict(_UNPINNED)
    return select(profile, data_root=data_root)


def quote_pin(*, expected_profile: str | None = None,
              expected_record: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """The selected build, complete price comparison and identity for a read-only review.

    The mapping also carries the environment export the offline status check
    needs, so a caller can hand both to the operator it asks to review.
    """
    from astrid.core.generation.placement import compare_pricing
    from astrid.packs.cloud_tools import reference_pricing

    profile = os.environ.get(PROFILE_ENV, "").strip()
    if not profile:
        raise DeploymentPinRefused("an operator must select an approved deployment profile")
    record = select(profile)
    if ((expected_profile is not None and profile != expected_profile)
            or (expected_record is not None and record != expected_record)):
        raise DeploymentPinRefused("the selected deployment changed during the quote")
    reference = reference_pricing.reference_summary(record["gpu"], max_run_seconds=record["max_run_seconds"])
    card = {name: record[name] for name in PRICE_FIELDS}
    source = f"the pinned deployment record ({PROFILE_ENV}={profile})"
    surface = compare_pricing(profile=profile, gpu=record["gpu"], source=source,
                              pinned_price_card=card, reference=reference,
                              max_run_seconds=record["max_run_seconds"]).as_dict()
    # Cover the full record, including the seals and routing fields that the
    # status summary does not display. A changed reference also needs a re-quote.
    body = json.dumps([profile, record, reference], sort_keys=True, separators=(",", ":"), allow_nan=False)
    return {"pinned": True, "profile": profile, "image_id": record["image_id"],
            "gpu": record["gpu"], "build_identity": record["build_identity"], "source": source,
            "price_card": card, "reference": reference, "surface": surface,
            "env": {PROFILE_ENV: profile},
            "quote_pin": hashlib.sha256(body.encode("utf-8")).hexdigest()}


def unpinned() -> dict[str, Any]:
    """A copy of the unpinned record, for a caller that wants the refusing pin on its own."""
    return dict(_UNPINNED)


# -- validation ------------------------------------------------------------------------------------


def _validate_identity(value: Any) -> dict[str, str]:
    if not isinstance(value, Mapping) or set(value) != set(BUILD_IDENTITY_FIELDS):
        raise DeploymentPinRefused("a build identity names exactly " + ", ".join(BUILD_IDENTITY_FIELDS))
    for name in BUILD_IDENTITY_FIELDS:
        if not isinstance(value[name], str) or not value[name].strip():
            raise DeploymentPinRefused(f"a build identity lacks {name}")
    if _SEAL.match(value["overlay_code_digest"]) is None:
        raise DeploymentPinRefused("a build identity's overlay_code_digest must be 'sha256:<64 hex>'")
    return {name: value[name] for name in BUILD_IDENTITY_FIELDS}


def _validate_price_card(value: Any) -> dict[str, int]:
    if not isinstance(value, Mapping) or set(value) != set(PRICE_FIELDS):
        raise DeploymentPinRefused("a price card declares exactly " + ", ".join(PRICE_FIELDS))
    for name in PRICE_FIELDS:
        if isinstance(value[name], bool) or not isinstance(value[name], int) or value[name] < 0:
            raise DeploymentPinRefused(f"a price card's {name} must be a non-negative integer")
    return {name: value[name] for name in PRICE_FIELDS}


def _validate_document(document: Any, profile: str) -> dict[str, Any]:
    if not isinstance(document, Mapping):
        raise DeploymentPinRefused("a deployment profile is a JSON object")
    if document.get("schema") != SCHEMA:
        raise DeploymentPinRefused(f"a deployment profile's schema must be {SCHEMA}")
    if document.get("profile") != profile:
        raise DeploymentPinRefused(f"a deployment profile must name its own profile {profile!r}")
    for name in HEADER_FIELDS:
        value = document.get(name)
        if name == "max_run_seconds":
            if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
                raise DeploymentPinRefused("a deployment profile needs a positive max_run_seconds")
        elif not isinstance(value, str) or not value.strip():
            raise DeploymentPinRefused(f"a deployment profile lacks {name}")
    deployments = document.get("deployments")
    if not isinstance(deployments, Mapping) or not deployments:
        raise DeploymentPinRefused("a deployment profile lists at least one approved build")
    for key, entry in deployments.items():
        _validate_entry(key, entry)
    return dict(document)


def _validate_entry(key: Any, entry: Any) -> dict[str, Any]:
    if not isinstance(key, str) or not isinstance(entry, Mapping) or set(entry) != ENTRY_FIELDS:
        raise DeploymentPinRefused("an approved build declares exactly " + ", ".join(sorted(ENTRY_FIELDS)))
    identity = _validate_identity(entry["build_identity"])
    if identity_key(identity) != key:
        raise DeploymentPinRefused("an approved build is not filed under its own build identity")
    if not isinstance(entry["image_id"], str) or not entry["image_id"].strip():
        raise DeploymentPinRefused("an approved build needs a pinned image_id")
    for name in ("baked_manifest_sha256", "object_info_sha256"):
        if not isinstance(entry[name], str) or _SEAL.match(entry[name]) is None:
            raise DeploymentPinRefused(f"an approved build's {name} must be 'sha256:<64 hex>'")
    _validate_price_card(entry["price_card"])
    for name in ("approved_at", "source"):
        if not isinstance(entry[name], str) or not entry[name].strip():
            raise DeploymentPinRefused(f"an approved build lacks {name}")
    return dict(entry)


def _record(profile: str, document: Mapping[str, Any], entry: Mapping[str, Any]) -> dict[str, Any]:
    identity = _validate_identity(entry["build_identity"])
    price = _validate_price_card(entry["price_card"])
    record = {
        "app": document["app"], "environment": document["environment"], "function": document["function"],
        "image_id": entry["image_id"], "cache_volume": document["cache_volume"], "gpu": identity["gpu"],
        "max_run_seconds": document["max_run_seconds"],
        "baked_manifest_sha256": entry["baked_manifest_sha256"],
        "object_info_sha256": entry["object_info_sha256"],
        "build_identity": identity,
        **price,
    }
    # The record the machine and its transport consume declares exactly the pin's fields.
    assert set(record) == set(DEPLOYMENT_FIELDS), "registry record differs from DEPLOYMENT_FIELDS"
    return record


__all__ = [
    "BUILD_IDENTITY_FIELDS",
    "DeploymentPinRefused",
    "ENTRY_FIELDS",
    "HEADER_FIELDS",
    "PRICE_FIELDS",
    "PROFILE_ENV",
    "PROFILE_NAME",
    "REGISTRY_DIRNAME",
    "SCHEMA",
    "active",
    "build_identity",
    "identity_key",
    "profile_path",
    "quote_pin",
    "read_document",
    "registry_directory",
    "select",
    "unpinned",
]

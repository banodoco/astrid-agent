"""Canonical managed-asset/input manifest shared by VibeComfy boundaries.

The manifest is intentionally small.  It records the immutable archive members,
the public workflow input values that refer to those members, and optional
lineage for derived media.  Admission and worker staging must resolve inputs
through this module rather than each inventing a second binding contract.
"""

from __future__ import annotations

import hashlib
import io
import json
import re
import zipfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Iterable, Mapping

from astrid.core.path_utils import is_network_share_path


class AssetManifestError(ValueError):
    """A managed-assets archive or its resolved input bindings are invalid."""


@dataclass(frozen=True, slots=True)
class ResolvedAssetManifest:
    """Validated archive manifest plus the inputs it authorizes."""

    manifest: dict[str, Any]
    bindings: dict[str, str]
    members: dict[str, bytes]


def _safe_member(value: Any, *, field: str) -> str:
    if not isinstance(value, str) or not value:
        raise AssetManifestError(f"managed assets {field} must be a non-empty string")
    path = PurePosixPath(value)
    if path.is_absolute() or ".." in path.parts or not path.name:
        raise AssetManifestError(f"managed assets {field} must be a safe relative member")
    return value


def _validate_manifest(value: Any) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise AssetManifestError("managed assets manifest must be an object")
    kind = value.get("kind")
    version = value.get("schema_version")
    if kind != "vibecomfy_managed_assets" or version not in {1, 2}:
        raise AssetManifestError("managed assets manifest has an unsupported contract")
    records = value.get("assets")
    if not isinstance(records, list) or not records:
        raise AssetManifestError("managed assets manifest must declare at least one asset")
    normalized: dict[str, Any] = {
        "schema_version": int(version),
        "kind": kind,
        "assets": [],
    }
    bindings: set[str] = set()
    for index, record in enumerate(records):
        if not isinstance(record, Mapping):
            raise AssetManifestError(f"managed assets record {index} is not an object")
        binding = record.get("binding")
        member = _safe_member(record.get("member"), field=f"record {index}.member")
        digest = record.get("sha256")
        size = record.get("size")
        if (
            not isinstance(binding, str)
            or not binding.strip()
            or binding in bindings
            or not isinstance(digest, str)
            or len(digest) != 64
            or any(char not in "0123456789abcdef" for char in digest)
            or type(size) is not int
            or size < 0
        ):
            raise AssetManifestError(f"managed assets record {index} is invalid")
        bindings.add(binding)
        normalized_record = {
            "binding": binding,
            "member": member,
            "sha256": digest,
            "size": size,
        }
        if "binding_type" in record:
            wire = record["binding_type"]
            if not isinstance(wire, str) or not re.fullmatch(r"[A-Z][A-Z0-9_]{0,63}", wire):
                raise AssetManifestError(f"managed assets record {index} has an invalid binding type")
            if member != f"assets/{PurePosixPath(member).name}" or "\\" in member or ":" in member:
                raise AssetManifestError(f"managed assets record {index} requires a basename")
            normalized_record["binding_type"] = wire
        lineage = record.get("lineage")
        if lineage is not None:
            if not isinstance(lineage, Mapping):
                raise AssetManifestError(f"managed assets record {index}.lineage must be an object")
            normalized_record["lineage"] = dict(lineage)
        normalized["assets"].append(normalized_record)

    workflow_inputs = value.get("workflow_inputs", {})
    if not isinstance(workflow_inputs, Mapping) or any(
        not isinstance(name, str) or not name for name in workflow_inputs
    ):
        raise AssetManifestError("managed assets workflow_inputs must be an object")
    try:
        json.dumps(workflow_inputs, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise AssetManifestError("managed assets workflow_inputs must be JSON-safe") from exc
    normalized["workflow_inputs"] = dict(workflow_inputs)
    if "lineage" in value:
        if not isinstance(value["lineage"], Mapping):
            raise AssetManifestError("managed assets lineage must be an object")
        normalized["lineage"] = dict(value["lineage"])
    return normalized


def build_asset_manifest(
    bindings: Mapping[str, Path],
    *,
    workflow_inputs: Mapping[str, Any] | None = None,
    lineage: Mapping[str, Any] | None = None,
    binding_types: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Build a deterministic manifest for one set of managed assets."""

    if binding_types and binding_types.keys() - bindings.keys():
        raise AssetManifestError("managed asset type names an absent binding")
    records: list[dict[str, Any]] = []
    for binding, source in sorted(bindings.items()):
        if not isinstance(binding, str) or not binding.strip():
            raise AssetManifestError("managed asset binding names must be non-empty strings")
        if is_network_share_path(source):
            raise AssetManifestError(f"managed asset {binding!r} is not a local regular file: network share")
        path = Path(source).expanduser().resolve(strict=True)
        if path.is_symlink() or not path.is_file():
            raise AssetManifestError(f"managed asset {binding!r} is not a regular file")
        data = path.read_bytes()
        digest = hashlib.sha256(data).hexdigest()
        safe_stem = "".join(
            character if character.isalnum() or character in "._-" else "-"
            for character in path.stem
        ).strip(".-") or binding.replace("/", "-") or "asset"
        origin = (lineage or {}).get(binding)
        typed = binding in (binding_types or {}) or (isinstance(origin, Mapping) and origin.get("kind") == "typed_input")
        if typed:
            safe_stem = safe_stem.removeprefix(digest[:16] + "-")
        member = f"assets/{digest[:16]}-{safe_stem}{path.suffix.lower()}"
        record: dict[str, Any] = {
            "binding": binding,
            "member": member,
            "sha256": digest,
            "size": len(data),
        }
        if binding_types and binding in binding_types:
            record["binding_type"] = binding_types[binding]
        if isinstance(lineage, Mapping) and binding in lineage:
            if isinstance(origin, Mapping) and origin.get("kind") == "typed_input":
                if (origin.get("size") != len(data) or origin.get("sha256") != digest
                        or ("binding_type" in record and record["binding_type"] != origin.get("binding_type"))):
                    raise AssetManifestError(f"managed asset {binding!r} differs from its admitted receipt")
                record["binding_type"] = origin.get("binding_type")
            record["lineage"] = origin
        else:
            # Even an un-derived input gets a stable origin witness.  A later
            # preparation step can replace this with a derived record that
            # points back to the original digest without changing the archive
            # contract.
            record["lineage"] = {
                "kind": "source_bytes",
                "sha256": "sha256:" + digest,
                "filename": path.name,
            }
        records.append(record)
    return _validate_manifest(
        {
            "schema_version": 2,
            "kind": "vibecomfy_managed_assets",
            "assets": records,
            "workflow_inputs": dict(workflow_inputs or {}),
        }
    )


def require_asset_placement(placement: str, records: Iterable[Mapping[str, Any]]) -> None:
    """Attached Comfy servers cannot consume a worker-local library file."""
    if placement not in {"attached", "local_server"}:
        return
    from astrid.core.generation.engine_contracts import UnsupportedPlacement

    for record in records:
        wire = record.get("binding_type") if isinstance(record, Mapping) else None
        if wire is None:
            continue
        origin = record.get("lineage", record)
        if wire == "AUDIO" and isinstance(origin, Mapping) and origin.get("source_kind") == "audio":
            continue
        raise UnsupportedPlacement(
            f"local_server (attached) placement, asset kind {wire}: "
            "attached-server delivery of library assets is not supported"
        )


def execution_asset_identity(record: Mapping[str, Any]) -> dict[str, Any]:
    identity = {"sha256": record["sha256"], "size": record["size"]}
    if "binding_type" in record:
        identity["binding_type"] = record["binding_type"]
    return identity


def resolve_inputs(
    manifest: Mapping[str, Any],
    supplied: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Merge caller inputs with manifest inputs, accepting only equal duplicates."""

    normalized = _validate_manifest(manifest)
    resolved = dict(normalized.get("workflow_inputs", {}))
    for name, value in dict(supplied or {}).items():
        if name in resolved and resolved[name] != value:
            raise AssetManifestError(
                "managed assets conflict with workflow inputs: " + str(name)
            )
        resolved[name] = value
    asset_values = {
        str(record["binding"]): PurePosixPath(str(record["member"])).name
        for record in normalized["assets"]
    }
    for name, value in asset_values.items():
        if name in resolved and resolved[name] != value:
            raise AssetManifestError(
                "managed assets conflict with workflow inputs: " + str(name)
            )
        resolved[name] = value
    return resolved


def _validate_archive_members(names: list[str]) -> None:
    if len(names) > 65 or len(names) != len(set(names)) or "manifest.json" not in names:
        raise AssetManifestError("managed assets archive has an invalid member inventory")


def read_archive_bytes(data: bytes) -> ResolvedAssetManifest:
    """Validate an archive from CAS bytes, as admission does."""

    try:
        archive = zipfile.ZipFile(io.BytesIO(data), "r")
    except (OSError, zipfile.BadZipFile) as exc:
        raise AssetManifestError("managed assets archive is unreadable") from exc
    with archive:
        names = archive.namelist()
        _validate_archive_members(names)
        try:
            raw_manifest = json.loads(archive.read("manifest.json").decode("utf-8"))
        except (KeyError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise AssetManifestError("managed assets manifest is unreadable") from exc
        manifest = _validate_manifest(raw_manifest)
        expected = {"manifest.json"}
        members: dict[str, bytes] = {}
        for record in manifest["assets"]:
            member = str(record["member"])
            expected.add(member)
            try:
                info = archive.getinfo(member)
            except KeyError as exc:
                raise AssetManifestError(f"managed asset {member!r} is missing") from exc
            if info.is_dir() or (info.external_attr >> 16) & 0o170000 == 0o120000:
                raise AssetManifestError(f"managed asset {member!r} is not a regular file")
            payload = archive.read(member)
            if len(payload) != record["size"] or hashlib.sha256(payload).hexdigest() != record["sha256"]:
                raise AssetManifestError(f"managed asset {member!r} failed integrity validation")
            members[member] = payload
        if set(names) != expected:
            raise AssetManifestError("managed assets archive contains undeclared members")
    return ResolvedAssetManifest(
        manifest=manifest,
        bindings=resolve_inputs(manifest),
        members=members,
    )


def read_archive(path: str | Path) -> ResolvedAssetManifest:
    source = Path(path).expanduser().resolve(strict=True)
    if source.is_symlink() or not source.is_file():
        raise AssetManifestError(f"managed assets archive is not a regular file: {source}")
    return read_archive_bytes(source.read_bytes())


def file_map_bindings(name: str, files: Mapping[str, Any]) -> dict[str, Path]:
    """Binding names for a file-map input: ``<input>/<id>``, one managed asset per id."""

    if not isinstance(name, str) or not name or "/" in name:
        raise AssetManifestError("file map input names must be non-empty and contain no '/'")
    bindings: dict[str, Path] = {}
    for key, path in files.items():
        if not isinstance(key, str) or not key or "/" in key:
            raise AssetManifestError(f"file map {name!r} ids must be non-empty and contain no '/'")
        bindings[f"{name}/{key}"] = Path(path)
    return bindings


def file_map_members(name: str, resolved: ResolvedAssetManifest) -> dict[str, bytes]:
    """The ``{id: bytes}`` of one file-map input, read back from a validated archive by binding name."""

    prefix = f"{name}/"
    return {
        str(record["binding"])[len(prefix):]: resolved.members[str(record["member"])]
        for record in resolved.manifest["assets"]
        if str(record["binding"]).startswith(prefix)
    }


def _verified_members(manifest: Mapping[str, Any], bindings: Mapping[str, Any]) -> dict[str, Path]:
    """One regular file per archive member, verified against its record.

    Two bindings may name the same file: that is one payload with separate
    lineage, written once. A member that names two different files is a
    collision and is refused before publication.
    """
    members: dict[str, Path] = {}
    for record in manifest["assets"]:
        binding = record["binding"]
        if binding not in bindings:
            raise AssetManifestError(f"managed asset {binding!r} has no supplied file")
        path = Path(bindings[binding]).expanduser().resolve(strict=True)
        if path.is_symlink() or not path.is_file():
            raise AssetManifestError(f"managed asset {binding!r} is not a regular file")
        data = path.read_bytes()
        if len(data) != record["size"] or hashlib.sha256(data).hexdigest() != record["sha256"]:
            raise AssetManifestError(f"managed asset {binding!r} changed before publication")
        member = str(record["member"])
        previous = members.get(member)
        if previous is not None and previous != path:
            raise AssetManifestError(f"managed asset member {member!r} collides with another file")
        members[member] = path
    return members


def _write_deterministic_member(archive: zipfile.ZipFile, member: str, data: bytes) -> None:
    """One stored member with fixed metadata, so equal inputs produce equal bytes."""
    info = zipfile.ZipInfo(member, date_time=(1980, 1, 1, 0, 0, 0))
    info.compress_type = zipfile.ZIP_STORED
    info.external_attr = 0o100600 << 16
    archive.writestr(info, data)


def write_manifest_archive(manifest: Mapping[str, Any], bindings: Mapping[str, Any],
                           target: str | Path, *, deterministic: bool = False) -> dict[str, Any]:
    """Write ``manifest``'s unique members once (exclusive create) and return it.

    The one writer every VibeComfy boundary shares: identical payloads are
    stored once while their separate bindings and lineage survive, and each
    record is checked against the bytes actually published. ``deterministic``
    fixes member metadata for callers that pin the archive digest.
    """
    normalized = _validate_manifest(manifest)
    members = _verified_members(normalized, bindings)
    manifest_bytes = json.dumps(normalized, ensure_ascii=False, sort_keys=True,
                                separators=(",", ":")).encode("utf-8")
    destination = Path(target)
    destination.parent.mkdir(parents=True, exist_ok=True)
    with destination.open("xb") as stream, zipfile.ZipFile(stream, "w") as archive:
        if deterministic:
            _write_deterministic_member(archive, "manifest.json", manifest_bytes)
            for member, path in members.items():
                _write_deterministic_member(archive, member, path.read_bytes())
        else:
            archive.writestr("manifest.json", manifest_bytes)
            for member, path in members.items():
                archive.write(path, member)
    return normalized


def write_archive(bindings: Mapping[str, Path], target: str | Path, *,
                  deterministic: bool = False, **manifest_kwargs: Any) -> dict[str, Any]:
    """Write the managed-assets archive for ``bindings`` (exclusive create) and return its manifest."""

    manifest = build_asset_manifest(bindings, **manifest_kwargs)
    return write_manifest_archive(manifest, bindings, target, deterministic=deterministic)


__all__ = [
    "AssetManifestError",
    "file_map_bindings",
    "file_map_members",
    "write_archive",
    "write_manifest_archive",
    "ResolvedAssetManifest",
    "build_asset_manifest",
    "read_archive",
    "read_archive_bytes",
    "resolve_inputs",
]

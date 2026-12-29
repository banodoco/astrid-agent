"""Run an authored VibeComfy workflow and settle its artifact inventory."""


from __future__ import annotations

from astrid.pack_api import AstridValueError, checkout_root, guard_canonical_entrypoint

guard_canonical_entrypoint('vibecomfy.run')
import argparse
import hashlib
import json
import mimetypes
import os
import re  # noqa: E402 - imports follow the canonical entrypoint guard
import shutil
import subprocess
import sys
import traceback
from datetime import datetime, timezone
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any, Protocol, cast
from uuid import uuid4

from astrid.core.contracts.managed_generation_result import (  # noqa: E402
    ManagedGenerationResultError,
    read_managed_generation_result,
    redact_evidence,
    validate_evidence_reference,
)
from astrid.pack_api import (  # noqa: E402
    AstridError,
    add_choice_arg,  # noqa: E402
    build_manifest,
    render_astrid_error,
    write_manifest,
)
from astrid.packs.vibecomfy.asset_manifest import (  # noqa: E402
    AssetManifestError,
    ResolvedAssetManifest,
    read_archive,
    require_asset_placement,
    resolve_inputs,
)
from astrid.packs.vibecomfy.shared.bundle_inputs import (  # noqa: E402
    staged_workflow_path,
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run VibeComfy workflow commands.")
    add_choice_arg(parser, "command", values=("run", "validate"))
    parser.add_argument("workflow", nargs="?", default="")
    parser.add_argument("--python", default="")
    parser.add_argument("--companion", default="")
    parser.add_argument("--source", default="")
    parser.add_argument("--comfy-url", default="")
    parser.add_argument("--comfy-output-dir", default="")
    parser.add_argument(
        "--source-video",
        default="",
        help="Optional managed source video to copy into the Comfy input directory.",
    )
    parser.add_argument("--source-video-node", default="99")
    parser.add_argument("--source-video-widget", default="video")
    parser.add_argument(
        "--managed-assets",
        default="",
        help="Optional deterministic managed-assets ZIP containing manifest.json.",
    )
    parser.add_argument(
        "--workflow-inputs",
        default="{}",
        help="JSON object of scalar public workflow inputs; managed assets supply media basenames.",
    )
    parser.add_argument(
        "--after-outputs-job",
        default="{}",
        help="JSON {entry, job_dir, inputs, files}: run that entry's after_outputs hook before sealing outputs.",
    )
    parser.add_argument(
        "--out",
        type=Path,
        help="Host-assigned output spool (required for run; optional for validate).",
    )
    parser.add_argument(
        "--task-identity",
        required=False,
        help="Host-issued task identity used by the production engine adapter.",
    )
    parser.add_argument(
        "--attempt-identity",
        default="-",
        help="Host-issued attempt identity used for stale-result fencing.",
    )
    parser.add_argument(
        "--execution-identity",
        default="-",
        help="Host-issued canonical workflow execution identity.",
    )
    parser.add_argument(
        "--readiness-profile-path",
        default="-",
        help="Worker-issued readiness profile path; '-' selects embedded execution.",
    )
    parser.add_argument(
        "--readiness-profile-hash",
        default="-",
        help="SHA-256 hash paired with the Worker readiness profile.",
    )
    return parser


def _source_video_input_directory(
    readiness_profile: dict[str, Any] | None,
    output_root: Path,
) -> Path:
    """Resolve the worker-owned Comfy input directory for source media."""
    # The engine-local run stages source media in its own engine-input directory.
    input_directory = output_root.expanduser().resolve() / "engine-input"
    if not input_directory.is_absolute():
        raise AstridValueError("Comfy input_directory must be absolute")
    if input_directory.is_symlink():
        raise AstridValueError("Comfy input_directory must not be a symlink")
    input_directory.mkdir(parents=True, exist_ok=True)
    if not input_directory.is_dir():
        raise AstridValueError("Comfy input_directory is not a directory")
    return input_directory


def _stage_source_video(
    source_video: str,
    *,
    readiness_profile: dict[str, Any] | None,
    output_root: Path,
) -> str:
    """Copy one managed source video into Comfy input custody."""
    source = Path(source_video).expanduser()
    if source.is_symlink() or not source.is_file():
        raise AstridValueError(f"source video is not a regular file: {source}")
    source = source.resolve(strict=True)
    input_directory = _source_video_input_directory(readiness_profile, output_root)
    destination = input_directory / source.name
    if destination.exists() and destination.is_symlink():
        raise AstridValueError(f"source video destination is a symlink: {destination}")
    if destination.exists() and destination.read_bytes() != source.read_bytes():
        digest = hashlib.sha256(source.read_bytes()).hexdigest()[:16]
        destination = input_directory / f"{source.stem}-{digest}{source.suffix}"
    if not destination.exists():
        shutil.copy2(source, destination)
    return destination.name


def _workflow_inputs(value: str) -> dict[str, Any]:
    try:
        decoded = json.loads(value or "{}")
    except json.JSONDecodeError as exc:
        raise AstridValueError("workflow inputs must be valid JSON") from exc
    if not isinstance(decoded, dict) or any(not isinstance(name, str) or not name for name in decoded):
        raise AstridValueError("workflow inputs must be a JSON object with non-empty string keys")
    return decoded


def _stage_managed_asset_manifest(
    archive_path: str,
    *,
    readiness_profile: dict[str, Any] | None,
    output_root: Path,
    placement: str = "managed",
) -> ResolvedAssetManifest:
    """Verify and stage one canonical managed-asset/input manifest."""

    try:
        resolved = read_archive(archive_path)
    except AssetManifestError as exc:
        raise AstridValueError(str(exc)) from exc
    require_asset_placement(placement, resolved.manifest["assets"])
    input_directory = _source_video_input_directory(readiness_profile, output_root)
    for record in resolved.manifest["assets"]:
        member = str(record["member"])
        data = resolved.members[member]
        destination = input_directory / Path(member).name
        try:
            with destination.open("xb") as stream:
                stream.write(data)
        except FileExistsError:
            pass
        if destination.is_symlink() or not destination.is_file() or destination.read_bytes() != data:
            raise AstridValueError(f"managed asset destination collision: {destination.name}")
    # Local placements upload from engine-input later; record the digests
    # verified above so video/audio uploads can be checked against them.
    ledger = input_directory / ".managed-asset-digests.json"
    if ledger.is_symlink():
        raise AstridValueError("managed asset digest ledger must not be a symlink")
    try:
        digests = json.loads(ledger.read_text(encoding="utf-8")) if ledger.exists() else {}
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        digests = {}
    digests.update({
        Path(str(record["member"])).name: str(record["sha256"])
        for record in resolved.manifest["assets"]
    })
    ledger.write_text(json.dumps(digests, sort_keys=True), encoding="utf-8")
    return resolved


def _stage_managed_assets(
    archive_path: str,
    *,
    readiness_profile: dict[str, Any] | None,
    output_root: Path,
) -> dict[str, str]:
    """Compatibility wrapper returning only resolved workflow bindings."""

    resolved = _stage_managed_asset_manifest(
        archive_path,
        readiness_profile=readiness_profile,
        output_root=output_root,
    )
    # Preserve the executor's existing return contract: scalar task inputs
    # remain supplied through --workflow-inputs, while this helper returns
    # only staged media basenames.  The canonical manifest has still been
    # fully validated and resolved above.
    return {
        str(record["binding"]): Path(str(record["member"])).name
        for record in resolved.manifest["assets"]
    }


# ``local_server_bundle`` appends "_astrid_<attempt>" to each SaveVideo/
# SaveImage prefix (identities carry no "_"), and ComfyUI adds a counter.
_ASTRID_PREFIX_TOKEN = re.compile(r"_astrid_[A-Za-z0-9.:-]+")
_COMFY_COUNTER = re.compile(r"_\d{4,6}_?$")

# Astrid's artifact manifests need the same media type on every host. In
# particular, Python's platform MIME databases disagree on the Matroska
# alias, so media extensions used by Astrid are pinned here. Keep the platform
# database as a fallback for formats outside this media set.
_ASTRID_MEDIA_SUFFIX_TYPES = {
    # Images
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".bmp": "image/bmp",
    ".tiff": "image/tiff",
    ".tif": "image/tiff",
    # Video
    ".mp4": "video/mp4",
    ".webm": "video/webm",
    ".mov": "video/quicktime",
    ".avi": "video/x-msvideo",
    ".mkv": "video/x-matroska",
    # Audio
    ".mp3": "audio/mpeg",
    ".wav": "audio/wav",
    ".ogg": "audio/ogg",
    ".flac": "audio/flac",
    ".m4a": "audio/mp4",
    ".aac": "audio/aac",
}


def _output_media_type(filename: str) -> str:
    """Return a deterministic Astrid media type, then platform fallback."""
    suffix = Path(filename).suffix.lower()
    return (
        _ASTRID_MEDIA_SUFFIX_TYPES.get(suffix)
        or mimetypes.guess_type(filename)[0]
        or "application/octet-stream"
    )


def _friendly_output_name(source_name: str, fallback: str, taken: set[str]) -> str:
    """The project-facing file name for a generated output.

    The user's own SaveVideo/SaveImage prefix ("astrid/fasth3_t2v" ->
    "fasth3_t2v.mp4"), without the attempt token and ComfyUI's counter;
    a repeat within one run gets "-2", "-3".
    """
    path = Path(source_name)
    stem = _COMFY_COUNTER.sub("", _ASTRID_PREFIX_TOKEN.sub("", path.stem))
    stem = re.sub(r"[^A-Za-z0-9._-]+", "_", stem).strip("._-")[:120] or fallback
    suffix = path.suffix.lower()
    name, number = f"{stem}{suffix}", 1
    while name in taken:
        number += 1
        name = f"{stem}-{number}{suffix}"
    taken.add(name)
    return name


def _evidence_snapshot(path: Path, output_root: Path) -> dict[str, Any]:
    """Retain submitted bytes before conversion or producer execution."""
    data = path.read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    destination = output_root / "outputs" / f"source-{digest}-{path.name}"
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_bytes(data)
    return {"path": destination.relative_to(output_root).as_posix(),
            "object_id": f"sha256:{digest}", "sha256": digest,
            "bytes": len(data), "filename": path.name}


def _materialize_managed_generation_result(
    output_root: Path,
    production_result: Any,
    *,
    task_identity: str,
    attempt_identity: str | None = None,
    workflow_path: Path,
    source_snapshot: dict[str, Any] | None = None,
    producer_context: dict[str, Any] | None = None,
    after_outputs: Any = None,
) -> dict[str, Any]:
    """Rebase one producer envelope into the host-owned output spool.

    ``after_outputs`` (a vibecomfy.workflows hook, see ``_after_outputs``) sees the staged output
    files before their digests are recorded here, and may replace them (h3's composed candidate).
    """
    from contextlib import ExitStack

    output_root = output_root.expanduser().resolve()
    envelope_path = Path(production_result.managed_generation_result_path).expanduser()
    if not envelope_path.is_file():
        raise AstridValueError(f"managed-generation result is missing: {envelope_path}")
    producer_root = envelope_path.resolve().parent
    try:
        result = read_managed_generation_result(
            envelope_path,
            staging_root=producer_root,
            expected_task_id=task_identity,
            expected_attempt_id=attempt_identity,
        )
    except ManagedGenerationResultError as exc:
        raise AstridValueError(f"managed-generation result failed validation: {exc}") from exc
    execution_status = result.outcomes["execution"].status
    if execution_status == "succeeded" and any(
        result.outcomes[phase].status != expected
        for phase, expected in (
            ("execution", "succeeded"),
            ("retrieval", "succeeded"),
            ("verification", "succeeded"),
            ("publication", "not_started"),
        )
    ):
        raise AstridValueError("managed-generation result is not publishable")

    # Keep the neutral envelope in its own namespace, while placing the
    # host-owned output files under the existing one-level ``outputs``
    # namespace accepted by Runtime's upload contract.
    managed_root = output_root
    managed_storage_root = output_root / "managed-generation"
    outputs_root = output_root / "outputs"
    if outputs_root.is_symlink() or managed_storage_root.is_symlink():
        raise AstridValueError("managed output namespaces cannot be symlinks")
    outputs_root.mkdir(parents=True, exist_ok=True)
    rebased_payload = result.to_dict()
    rebased_outputs: list[dict[str, Any]] = []
    taken = {"managed-generation-result.json"}

    def check_destination(destination: Path, source: Path) -> None:
        if destination.is_symlink() or (
            destination.exists() and destination.resolve() != source.resolve()
        ):
            raise AstridValueError(f"managed output destination collides: {destination.name}")

    def reserve_destination(name: str, fallback: str, source: Path) -> Path:
        destination = outputs_root / _friendly_output_name(name, fallback, taken)
        check_destination(destination, source)
        return destination

    # Plan the entire transfer while the producer envelope is still intact.
    destinations: dict[Path, Path] = {}
    for output in result.outputs:
        declared_source = producer_root / output.path
        source = declared_source.resolve(strict=True)
        try:
            source.relative_to(producer_root)
        except ValueError as exc:
            raise AstridValueError(f"managed output escapes producer custody: {output.path}") from exc
        if not source.is_file() or declared_source.is_symlink():
            raise AstridValueError(f"managed output is not a regular file: {output.path}")
        if source in destinations:
            raise AstridValueError(f"managed output source is repeated: {output.path}")
        destination = reserve_destination(source.name, output.output_port, source)
        destinations[source] = destination
        rebased = output.to_dict()
        rebased["path"] = destination.relative_to(managed_root).as_posix()
        rebased["output_port"] = "vibecomfy_run"
        rebased_outputs.append(rebased)

    # Move the verified files without copying bytes. Undo completed moves in
    # reverse order if any later transfer fails, before hooks see the outputs.
    with ExitStack() as rollback:
        for source, destination in destinations.items():
            # A prior move can expose a name alias on case-insensitive spools.
            check_destination(destination, source)
            if destination.resolve() != source:
                source.replace(destination)
                rollback.callback(destination.replace, source)
        rollback.pop_all()

    output_commitments = {}
    workflow_hook_evidence = None
    evidence_contract = getattr(after_outputs, "producer_evidence", None) if after_outputs is not None else None
    if evidence_contract is not None:
        rebased_payload["evidence"]["producer"]["workflow_hook_evidence_required"] = dict(evidence_contract)
    if after_outputs is not None and rebased_outputs:
        from astrid.core.generation.workflows import settle_hook_result
        try:
            hook_result = settle_hook_result(after_outputs([managed_root / row["path"] for row in rebased_outputs]))
        except ValueError as exc:
            raise AstridValueError(str(exc)) from exc
        workflow_hook_evidence = hook_result.evidence
        if evidence_contract is None and workflow_hook_evidence is not None:
            raise AstridValueError("workflow hook returned producer evidence without an entry opt-in")
        if evidence_contract is not None and workflow_hook_evidence is None:
            raise AstridValueError("workflow hook omitted producer evidence required by its entry opt-in")
        if len(hook_result.outputs) != len(rebased_outputs):
            raise AstridValueError("after_outputs must return one file per output")
        commitments = hook_result.build_commitments
        if commitments is not None:
            from astrid.core.execution.build_commitment import bind_output_commitments
            from astrid.core.execution.host_errors import HostError
            try:
                output_commitments = bind_output_commitments(
                    commitments, rebased_outputs, task_id=task_identity, attempt_id=attempt_identity)
            except HostError as exc:
                raise AstridValueError(str(exc)) from exc
        produced = [Path(item) for item in hook_result.outputs]
        for row, replacement in zip(rebased_outputs, produced):
            target = managed_root / row["path"]
            if target.suffix != replacement.suffix:
                target = reserve_destination(target.with_suffix(replacement.suffix).name, row["output_port"], replacement)
                row["path"] = target.relative_to(managed_root).as_posix()
                row["media_type"] = _output_media_type(target.name)
            if replacement.resolve() != target.resolve():
                shutil.copyfile(replacement, target)
            data = target.read_bytes()
            row.update(sha256=hashlib.sha256(data).hexdigest(), bytes=len(data))
            row.pop("hash_check", None)  # compared the producer's bytes, not the hook's
    rebased_payload["outputs"] = rebased_outputs
    if workflow_hook_evidence is not None:
        from astrid.core.generation.workflows import seal_hook_evidence
        authority = {
            "task_id": result.task_id,
            "attempt_id": result.attempt_id,
            "primary_output_sha256": next((row["sha256"] for row in rebased_outputs
                                            if row.get("ordinal") == 0), None),
        }
        if not authority["primary_output_sha256"]:
            raise AstridValueError("workflow producer evidence has no settled primary output authority")
        try:
            # The digest binds both the hook value and its host-established output authority.
            sealed = seal_hook_evidence(workflow_hook_evidence, capability=evidence_contract["capability"],
                                        max_bytes=evidence_contract["max_bytes"], authority=authority)
        except (TypeError, ValueError) as exc:
            raise AstridValueError(f"workflow producer evidence is invalid: {exc}") from exc
        workflow_hook_evidence = sealed
    if source_snapshot is None and "source" not in result.inputs and workflow_path.is_file():
        original = workflow_path.with_name("source.json") if workflow_path.suffix == ".py" else workflow_path
        if original.is_file():
            source_snapshot = _evidence_snapshot(original, output_root)
    # The snapshot has been taken before conversion/execution. A producer may
    # also supply project CAS refs, or declared local evidence with exact bytes.
    evidence_outputs: list[dict[str, Any]] = []
    staged_digests = {output.sha256 for output in result.outputs}
    for key in ("source", "effective_settings"):
        if key == "source" and source_snapshot and key in result.inputs:
            declared = result.inputs[key]
            if (declared["sha256"], declared["bytes"]) != (source_snapshot["sha256"], source_snapshot["bytes"]):
                raise AstridValueError("producer source identity differs from submitted bytes")
        reference = result.inputs.get(key)
        if key == "source" and reference is None:
            reference = source_snapshot
        if reference is None:
            rebased_payload["warnings"].append(f"{key} bytes were not reported by the producer")
            continue
        from_snapshot = reference is source_snapshot
        reference = validate_evidence_reference(
            reference, field=f"inputs.{key}",
            staging_root=output_root if from_snapshot else producer_root,
        )
        local_path = reference.pop("path", None)
        if local_path is not None:
            source_root = output_root if from_snapshot else producer_root
            source = source_root / local_path
            destination = outputs_root / _friendly_output_name(
                f"evidence-{key}-{reference['filename']}", key, taken,
            )
            shutil.copyfile(source, destination)
            validate_evidence_reference(
                {**reference, "path": destination.relative_to(output_root).as_posix()},
                field=f"inputs.{key}", staging_root=output_root,
            )
            if reference["sha256"] not in staged_digests:
                evidence_outputs.append({
                    "path": destination.relative_to(output_root).as_posix(),
                    "name": "vibecomfy_run", "output_port": "vibecomfy_run",
                    "role": "auxiliary", "is_primary": False,
                    "media_type": mimetypes.guess_type(reference["filename"])[0] or "application/octet-stream",
                    "content_hash": f"sha256:{reference['sha256']}", "bytes": reference["bytes"],
                })
                staged_digests.add(reference["sha256"])
        reference["object_id"] = f"sha256:{reference['sha256']}"
        rebased_payload["inputs"][key] = reference
    context = producer_context or {}
    rebased_payload["inputs"].setdefault("values", {
        **context.get("values", {}),
        **{key: value for key, value in result.inputs.items()
           if key not in {"source", "effective_settings", "values"}},
    })
    producer = rebased_payload["evidence"]["producer"]
    provenance = context.get("comfy_provenance")
    if provenance is not None:
        captured = provenance.evidence()
        def evidence_mapping(parent, key):
            # Native producer evidence permits explicit unknown (null) maps.
            # Fill those with A04 observations just as for an absent map.
            if parent.get(key) is None:
                parent[key] = {}
            return parent[key]

        # Preserve every native producer field. A04's observations fill the
        # existing evidence profile; source/settings refs are untouched.
        versions = evidence_mapping(producer, "versions")
        for side, values in captured["versions"].items():
            existing = evidence_mapping(versions, side)
            for key, value in values.items():
                if isinstance(value, dict) and isinstance(existing.get(key, {}), dict):
                    nested = existing.setdefault(key, {})
                    for name, version in value.items():
                        if version is not None:
                            nested[name] = version
                        else:
                            nested.setdefault(name, None)
                elif value is not None:
                    existing[key] = value
                else:
                    existing.setdefault(key, None)
        build = evidence_mapping(producer, "build")
        for key, value in captured["build"].items():
            if value is not None:
                build[key] = value
            else:
                build.setdefault(key, None)
        native_models = producer.setdefault("models", [])
        for model in captured["models"]:
            if not any(row.get("name") == model["name"] and row.get("subdir", "") == model["subdir"]
                       for row in native_models if isinstance(row, dict)):
                native_models.append(model)
        producer["comfy_provenance"] = captured["comfy_provenance"]
        for issue in captured["comfy_provenance"]["readiness"]["issues"]:
            if issue["message"] not in rebased_payload["warnings"]:
                rebased_payload["warnings"].append(issue["message"])
    producer.setdefault("engine", {"id": "comfyui"})
    producer.setdefault("entry", {"id": None, "mode": None, "source": rebased_payload["inputs"].get("source")})
    if isinstance(producer["entry"], dict) and context.get("requirements") is not None:
        producer["entry"]["requirements"] = context["requirements"]
    producer.setdefault("models", [])
    producer.setdefault("versions", {
        "recorded": {"engine": None, "pack": None, "runtime": None},
        "observed": {"engine": None, "pack": None, "runtime": None},
    })
    producer.setdefault("provider", None)
    build = producer.setdefault("build", {"manifest": None, "sha256": None, "engine": None,
                                          "recipe": None, "source": None})
    if isinstance(build, dict):
        for key in ("manifest", "sha256", "engine", "recipe", "source"):
            build.setdefault(key, None)
    for model in producer["models"]:
        if not isinstance(model, dict):
            raise AstridValueError("producer models must contain identity objects")
        for key in ("name", "source", "recorded_sha256", "observed_sha256"):
            model.setdefault(key, None)
        recorded, observed = model["recorded_sha256"], model["observed_sha256"]
        if any(value is not None and (not isinstance(value, str) or re.fullmatch(r"[0-9a-f]{64}", value) is None)
               for value in (recorded, observed)):
            raise AstridValueError("model identity hashes must be lowercase sha256")
        model["identity_status"] = ("verified" if recorded and recorded == observed
                                    else "observed" if observed else "unknown")
        if recorded and observed and recorded != observed:
            rebased_payload["warnings"].append(f"model identity differs from recorded hash: {model['name']}")
    transport = rebased_payload["evidence"]["transport"]
    transport.setdefault("target", context.get("target"))
    transport.setdefault("execution_binding", context.get("execution_binding"))
    transport.setdefault("failure", None)
    transport.setdefault("cancel", None)
    if execution_status in {"failed", "interrupted"} and transport["failure"] is None:
        transport["failure"] = {"code": result.outcomes["execution"].code,
                                "message": result.outcomes["execution"].message, "native": None}
    if execution_status == "cancelled" and transport["cancel"] is None:
        transport["cancel"] = {"requested": None, "stop_observed": None, "native": None}
    transport.setdefault("target_observed_at", datetime.now(timezone.utc).isoformat())
    transport["output_ports"] = [
        {"producer_output_id": output.producer_output_id, "producer_port": output.output_port,
         "published_port": "vibecomfy_run"} for output in result.outputs
    ]
    # Exact source/settings bytes are opaque artifacts; only observations are
    # redacted. Do not rewrite source bytes to hide facts or claim a new hash.
    redacted_evidence = redact_evidence(rebased_payload["evidence"])
    if workflow_hook_evidence is not None:
        producer_evidence = redacted_evidence.setdefault("producer", {})
        if not isinstance(producer_evidence, dict):
            raise AstridValueError("redacted producer evidence is malformed")
        producer_evidence["workflow_hook_evidence"] = workflow_hook_evidence
    rebased_payload["evidence"] = redacted_evidence
    staged_envelope = managed_storage_root / "managed-generation-result.json"
    staged_envelope.parent.mkdir(parents=True, exist_ok=True)
    staged_envelope.write_text(
        json.dumps(rebased_payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
        encoding="utf-8",
    )
    try:
        staged = read_managed_generation_result(
            staged_envelope,
            staging_root=managed_root,
            expected_task_id=task_identity,
            expected_attempt_id=(attempt_identity or result.attempt_id),
        )
    except ManagedGenerationResultError as exc:
        raise AstridValueError(f"rebased managed-generation result failed validation: {exc}") from exc

    envelope_ref = staged_envelope.relative_to(output_root).as_posix()
    durable_envelope = outputs_root / "managed-generation-result.json"
    shutil.copy2(staged_envelope, durable_envelope)
    outputs = []
    for output in staged.outputs:
        outputs.append(
            {
                # The host capability has one declared result port. The
                # original producer port is retained in transport.output_ports
                # and the per-output producer metadata.
                "path": (managed_root / output.path).relative_to(output_root).as_posix(),
                "name": "vibecomfy_run",
                "output_port": "vibecomfy_run",
                "ordinal": output.ordinal,
                "role": "result",
                "is_primary": execution_status == "succeeded" and output.ordinal == 0,
                "content_hash": f"sha256:{output.sha256}",
                "bytes": output.bytes,
                "media_type": output.media_type,
                "producer": {
                    "output_port": next(original.output_port for original in result.outputs
                                        if original.producer_output_id == output.producer_output_id),
                    "producer_output_id": output.producer_output_id,
                    "media_type": output.media_type,
                    "producer_run_id": staged.producer_run_id,
                },
                "provenance": {
                    "managed_generation_result": envelope_ref,
                    "evidence_namespaces": ["producer", "transport"],
                    **({"build_commitment": output_commitments[f"vibecomfy_run:{output.ordinal}"]}
                       if output_commitments else {}),
                },
            }
        )
    envelope_digest = hashlib.sha256(durable_envelope.read_bytes()).hexdigest()
    envelope_ordinal = max((output.ordinal for output in staged.outputs), default=-1) + 1
    for index, evidence_output in enumerate(evidence_outputs, start=envelope_ordinal + 1):
        evidence_output["ordinal"] = index
    outputs.extend(evidence_outputs)
    outputs.append(
        {
            "path": durable_envelope.relative_to(output_root).as_posix(),
            "name": "result_manifest",
            "output_port": "result_manifest",
            "ordinal": envelope_ordinal,
            "role": "manifest",
            "is_primary": False,
            "media_type": "application/json",
            "content_hash": f"sha256:{envelope_digest}",
            "bytes": durable_envelope.stat().st_size,
            "provenance": {
                "managed_generation_result": envelope_ref,
                "evidence_namespaces": ["producer", "transport"],
            },
        }
    )
    return write_manifest(
        output_root / "manifest.json",
        build_manifest(
            kind="vibecomfy.run.managed",
            inputs={"workflow": str(workflow_path), **dict(staged.inputs)},
            outputs=outputs,
            created=staged.created,
            schema_version=2,
            warnings=list(staged.warnings),
            managed_generation_result=rebased_payload,
            managed_generation_result_path=envelope_ref,
            **({"producer_hook_evidence_required": dict(evidence_contract)}
               if evidence_contract is not None else {}),
        ),
    )


def _t9_child_dispatch(
    readiness_profile: dict[str, Any] | None,
    *,
    profile_path: str,
    profile_hash: str,
    task_identity: str,
    attempt_identity: str,
    execution_identity: str,
    entry: str | None = None,
):
    """Select the pinned, explicit synthetic fixture in this action child only.

    The fixture's checks run on the admitted generator's own modules, found
    through the entry this child executes.
    """
    selected = os.environ.get("ASTRID_H3_T9_MODEL_SUBSTITUTE_PROFILE")
    if selected is None:
        return None
    path = Path(selected)
    if (not selected or not path.is_absolute() or path.is_symlink() or not path.is_file()
            or profile_path == "-" or not Path(profile_path).is_absolute()
            or Path(profile_path).is_symlink() or path.resolve() != Path(profile_path).resolve()
            or not isinstance(readiness_profile, dict)):
        raise AstridValueError("T9 child requires its exact paired Worker readiness profile")
    if any(not isinstance(value, str) or not value.strip() or value == "-"
           for value in (task_identity, attempt_identity, execution_identity)):
        raise AstridValueError("T9 child requires task, attempt and execution identities")
    profile_bytes = path.read_bytes()
    if (profile_hash != "sha256:" + hashlib.sha256(profile_bytes).hexdigest()
            or json.loads(profile_bytes) != readiness_profile):
        raise AstridValueError("T9 child readiness profile differs from the paired Worker bytes")
    from astrid.core.generation import entries
    from astrid.core.generation.engine_facts import comfyui_facts
    from astrid.packs.vibecomfy.local_job import JobInputError, pack_module

    described = entries.find_entry(entry) if entry else None
    if not described or not described.get("pack_root"):
        raise AstridValueError("T9 child requires the admitted generator entry")
    try:
        engine_facts = pack_module(Path(described["pack_root"]), "h3.engine_facts")
        generation = pack_module(Path(described["pack_root"]), "h3.generation")
    except (ImportError, JobInputError) as exc:
        raise AstridValueError(f"T9 child cannot load the admitted generator: {exc}") from exc
    # The generator imports nothing from Astrid; this child is its host, so it installs the engine facts.
    engine_facts.install(comfyui_facts())

    # Reuse the strict synthetic model/candidate/fixture inventory checks;
    # merely having a profile or an ambient Python module is not activation.
    generation.character_swap_asset_sha256()
    root = checkout_root()
    if checkout_root() != root:
        raise AstridValueError("T9 child generation source belongs to another closure")
    candidate_path = Path(os.environ["ASTRID_H3_CANDIDATE_MANIFEST"])
    candidate_bytes = candidate_path.read_bytes()
    candidate = json.loads(candidate_bytes)
    source_files = candidate["source_files"]
    for relative in ("astrid/packs/vibecomfy/actions/run/run.py",
                     "astrid/packs/vibecomfy/pack.yaml"):
        source = root / relative
        if (source.is_symlink() or not source.is_file()
                or source_files.get(relative) != hashlib.sha256(source.read_bytes()).hexdigest()):
            raise AstridValueError("T9 child executor source differs from its candidate pin")
    boundary = readiness_profile["t9_model_substitute"]
    fixture_path = generation._validated_synthetic_fixture_path(boundary, source_files)
    fixture_bytes = fixture_path.read_bytes()
    fixture_hash = "sha256:" + hashlib.sha256(fixture_bytes).hexdigest()
    if (boundary["source_path"] != str(fixture_path.resolve())
            or boundary["source_sha256"] != fixture_hash
            or boundary["candidate_manifest_sha256"] != hashlib.sha256(candidate_bytes).hexdigest()):
        raise AstridValueError("T9 child fixture/candidate changed after validation")
    bases = [Path(str(boundary.get(key, "")))
             for key in ("activation_marker_path", "calls_path", "evidence_path")]
    if any(not value.is_absolute() or value.is_symlink()
           or not value.parent.is_dir() or value.parent.resolve() != value.parent
           or (value.exists() and not value.is_file()) for value in bases):
        raise AstridValueError("T9 child evidence paths must be canonical case-owned files")
    marker_base, calls_path, evidence_base = bases
    if len(set(bases)) != 3 or len({value.parent for value in bases}) != 1:
        raise AstridValueError("T9 child evidence paths must be distinct siblings")
    token = hashlib.sha256(json.dumps(
        [task_identity, attempt_identity, execution_identity, os.getpid()],
        separators=(",", ":"),
    ).encode()).hexdigest()[:20]
    marker_path = marker_base.with_name(marker_base.stem + "-" + token + marker_base.suffix)
    evidence_path = evidence_base.with_name(evidence_base.stem + "-" + token + evidence_base.suffix)
    if marker_path.exists() or marker_path.is_symlink() or evidence_path.exists() or evidence_path.is_symlink():
        raise AstridValueError("T9 child activation/evidence already exists")
    from astrid.packs.vibecomfy import production_engine

    original = production_engine.run_workflow_result_path
    module = ModuleType("_astrid_h3_pinned_t9_cpu_boundary")
    module.__file__ = str(fixture_path)
    try:
        exec(compile(fixture_bytes, str(fixture_path), "exec"), module.__dict__)
        if production_engine.run_workflow_result_path is not original:
            raise AstridValueError("T9 fixture must export a local callable, not replace production dispatch")
    finally:
        production_engine.run_workflow_result_path = original
    run = getattr(module, "_stub_run", None)
    if (not callable(run) or getattr(module, "BOUNDARY_MODE", None) != boundary["mode"]
            or getattr(module, "BOUNDARY_PURPOSE", None) != boundary["purpose"]):
        raise AstridValueError("T9 fixture exported an invalid boundary")
    if path.read_bytes() != profile_bytes:
        raise AstridValueError("T9 child paired profile changed during fixture validation")
    marker = {
        "schema_version": "h3-t9-child-activation.v1", "child_pid": os.getpid(),
        "task_id": task_identity, "attempt_id": attempt_identity, "execution_id": execution_identity,
        "profile_id": "t9_cpu_stub", "profile_path": str(path.resolve()), "profile_sha256": profile_hash,
        "candidate_manifest_path": str(candidate_path.resolve()),
        "candidate_manifest_sha256": "sha256:" + hashlib.sha256(candidate_bytes).hexdigest(),
        "fixture_path": str(fixture_path.resolve()), "fixture_sha256": fixture_hash,
        "activation_marker_base_path": str(marker_base), "activation_marker_path": str(marker_path),
        "calls_path": str(calls_path), "evidence_base_path": str(evidence_base), "evidence_path": str(evidence_path),
        "synthetic_inference": True, "queued_to_comfy": False, "production_model_bytes_observed": False,
    }
    with marker_path.open("x", encoding="utf-8") as handle:
        json.dump(marker, handle, sort_keys=True)
    return run, marker


def _engine_for(manifest: dict[str, Any]) -> Any:
    """The generation.engine named by manifest["engine"] (default comfyui), from entries.engine_table()."""
    from astrid.core.generation import entries

    name = manifest.get("engine") or "comfyui"
    engine = entries.engine_table().get(name)
    if engine is None:
        raise AstridValueError(f"no generation.engine contribution for {name!r}")
    return engine


def _refuse_unsealed_hook(spec: Any) -> None:
    """An after_outputs hook runs only where outputs are sealed from a managed result; never skip it silently."""
    if _after_outputs(spec) is not None:
        raise AstridValueError("after_outputs requires a managed generation result")


class _AfterOutputsCallback(Protocol):
    producer_evidence: dict[str, Any] | None

    def __call__(self, outputs: Any) -> Any: ...


def _after_outputs(spec: Any) -> Any:
    """The after_outputs callable for ``--after-outputs-job``, or None.

    The entry's hook runs through the engine's ``finish``, on this machine, with the job
    directory build already wrote into.
    """
    job = json.loads(spec) if isinstance(spec, str) else dict(spec or {})
    if not job or not job.get("entry"):
        return None
    from astrid.core.generation import entries

    row = next((r for r in entries.user_entries() if r["id"] == job["entry"] and r.get("hooks_declared")), None)
    hooks = entries.entry_hooks(row) if row else {}
    if "after_outputs" not in hooks:
        raise AstridValueError(f"entry {job['entry']!r} declares no after_outputs hook")
    engine = _engine_for({"engine": "comfyui"})
    run_job = {"hooks": hooks, "inputs": job.get("inputs", {}), "files": job.get("files", {}),
               "job_dir": job.get("job_dir")}
    if job.get("execution_context") is not None:
        run_job["execution_context"] = job["execution_context"]
    callback = cast(_AfterOutputsCallback, lambda outputs: engine.finish(run_job, outputs))
    callback.producer_evidence = row.get("producer_evidence") if row else None
    return callback


class _AttachedServer:
    """The ``local`` for a prepared or attached run; lifecycle stays with its owner."""

    def __init__(self, adapter: Any, output_root: Path, production_kwargs: dict[str, Any]) -> None:
        self._adapter, self._output_root, self._kwargs = adapter, output_root, production_kwargs
        self.result: Any = None

    def submit(self, url: str, workflow: Any) -> Any:
        self.result = self._adapter.workflow(Path(workflow), self._output_root, **self._kwargs)
        return self.result


def _entry_manifest(entry: str | None, inputs: dict[str, Any], *, workflow_path: Path | None = None) -> dict[str, Any] | None:
    """The entry's requirements manifest (what align() judges), or None for an unnamed workflow."""
    if not entry or entry == "workflow":
        return None
    from astrid.core.generation import entries

    described = entries.find_entry(entry)
    if workflow_path is not None:
        # The facade already chose the mode and ran any build hook. Read exactly its
        # emitted graph, without carried static requirements or a second hook invocation.
        return entries.requirements({"engine": (described or {}).get("engine") or "comfyui",
                                     "bundle": str(workflow_path)}, inputs)
    if described is None:
        raise ValueError(f"entry {entry!r} needs its resolved workflow path to determine requirements")
    return entries.requirements(described, inputs)


def _settle_failed_attempt(output_root: Path, workflow_path: Path, source_snapshot: Any,
                           task_identity: str, attempt_identity: str, producer_run_id: str,
                           workflow_input_bindings: dict[str, Any], producer_context: dict[str, Any],
                           error: BaseException) -> None:
    """Write and materialize one failure receipt while retaining the cause."""
    try:
        from astrid.core.generation.progress import write_progress
        write_progress("finalize")
        envelope = getattr(error, "managed_generation_result_path", None)
        envelope = Path(envelope) if envelope else output_root / "managed-generation-result.json"
        if not envelope.exists():
            cancelled = (isinstance(error, KeyboardInterrupt)
                         or isinstance(error, SystemExit) and error.code in (130, 143)
                         or type(error).__name__ == "HostCancelled")
            status = "cancelled" if cancelled else "failed"
            receipt = {
                "schema_version": 1, "kind": "managed-generation-result.v1",
                "task_id": task_identity, "attempt_id": attempt_identity,
                "producer_run_id": producer_run_id, "created": datetime.now(timezone.utc).isoformat(),
                "inputs": {"values": workflow_input_bindings}, "outputs": [], "warnings": [],
                "outcomes": {"execution": {"status": status, "code": type(error).__name__},
                             **{phase: {"status": "not_started"} for phase in ("retrieval", "verification", "publication")}},
                "evidence": {"producer": {}, "transport": {
                    "failure": None if cancelled else {"code": type(error).__name__, "native": None},
                    "cancel": {"requested": True, "stop_observed": None, "native": None} if cancelled else None,
                }},
            }
            envelope.write_text(json.dumps(receipt), encoding="utf-8")
        _materialize_managed_generation_result(
            output_root, SimpleNamespace(managed_generation_result_path=envelope),
            task_identity=task_identity, attempt_identity=attempt_identity,
            workflow_path=workflow_path, source_snapshot=source_snapshot,
            producer_context=producer_context,
        )
    except BaseException as evidence_error:
        error.add_note(f"producer evidence could not be materialized: {type(evidence_error).__name__}")


class _SettlementFailure(Protocol):
    """Settlement marker carried by the original producer exception."""

    _astrid_settlement_done: bool


def _run_and_settle(
    workflow_path: Path,
    output_root: Path,
    *,
    task_identity: str | None,
    execution_identity: str = "-",
    attempt_identity: str = "-",
    readiness_profile_path: str = "-",
    readiness_profile_hash: str = "-",
    source_video: str = "",
    source_video_node: str = "99",
    source_video_widget: str = "video",
    managed_assets: str = "",
    workflow_inputs: str = "{}",
    comfy_url: str = "",
    comfy_output_dir: str = "",
    execution_request: Any = None,
    align: str | None = None,
    manifest: dict[str, Any] | None = None,
    entry: str | None = None,
    after_outputs_job: Any = "{}",
) -> dict[str, Any]:
    """Run *workflow_path*, copy every engine result, and write its receipt.

    ``align`` (align | check | trust) and ``manifest`` (the entry's requirements) reach
    the engine's ``align``; the default is the old empty-manifest ``check``.
    """
    if not isinstance(task_identity, str) or not task_identity.strip():
        raise AstridValueError("host-issued task identity is required")
    output_root = output_root.expanduser().resolve()
    output_root.mkdir(parents=True, exist_ok=True)
    # Canonical sibling source.json is the submitted source, not a re-emitted
    # UI graph. Save it before the backend can convert or delete its scratch.
    source_path = workflow_path.with_name("source.json") if workflow_path.suffix == ".py" else workflow_path
    source_snapshot = _evidence_snapshot(source_path, output_root) if source_path.is_file() else None
    from astrid.packs.vibecomfy.workflow_route import WorkflowRunner

    adapter = WorkflowRunner()

    if comfy_url:
        from astrid.core.generation.backends.vibecomfy_local_server import (
            validate_comfy_url,
            validate_output_directory,
        )

        comfy_url = validate_comfy_url(comfy_url)
        comfy_output_dir = validate_output_directory(comfy_output_dir, output_root.resolve().parent)
        if readiness_profile_path != "-" or readiness_profile_hash != "-" or source_video:
            raise AstridValueError("local_server cannot use a readiness profile or source_video")
    elif comfy_output_dir:
        raise AstridValueError("comfy_output_dir requires comfy_url")
    readiness_profile = None
    if (readiness_profile_path == "-") != (readiness_profile_hash == "-"):
        raise AstridValueError("readiness profile path and hash must be supplied together")
    if readiness_profile_path != "-":
        from astrid.core.generation.engine_contracts import EngineError
        from astrid.core.generation.engine_endpoint import read_readiness_profile
        try:
            readiness_profile = read_readiness_profile(readiness_profile_path, readiness_profile_hash)
        except (EngineError, OSError):
            raise AstridValueError("Worker readiness profile could not be read or its hash does not match") from None
    synthetic = _t9_child_dispatch(
        readiness_profile, profile_path=readiness_profile_path, profile_hash=readiness_profile_hash,
        task_identity=task_identity, attempt_identity=attempt_identity, execution_identity=execution_identity,
        entry=entry,
    )

    from astrid.core.generation.managed_preparation import read_preparation
    from astrid.packs.vibecomfy.production_engine import workflow_members
    prepared = read_preparation(task=task_identity, attempt=attempt_identity, endpoint=comfy_url,
                                execution_identity=execution_identity,
                                inputs={name: path for name, (path, _required)
                                        in workflow_members(workflow_path).items()})
    engine_local_run = not comfy_url
    # The requirements this run resolved for its entry, recorded in the attempt's producer evidence on every
    # route (align still judges the manifest above, on the local route only).
    admitted_requirements = None
    if entry:
        admitted_requirements = manifest if manifest is not None else _entry_manifest(entry, _workflow_inputs(workflow_inputs), workflow_path=workflow_path)
    if manifest is None and engine_local_run:
        manifest = admitted_requirements
    if manifest is not None and engine_local_run and not manifest.get("models_root"):
        # The models directory the installed engine itself uses, so align judges and fetches
        # only the rows this job lacks there.
        from astrid.core.generation.managed_preparation import configured_models_root
        manifest = {**manifest, "models_root": configured_models_root()}
    profile_id = "local_server"
    workflow_input_bindings: dict[str, Any] = _workflow_inputs(workflow_inputs)
    if managed_assets:
        resolved_assets = _stage_managed_asset_manifest(
            managed_assets,
            readiness_profile=readiness_profile,
            output_root=output_root,
            placement="local_server" if comfy_url and prepared is None else "managed",
        )
        try:
            workflow_input_bindings = resolve_inputs(
                resolved_assets.manifest,
                workflow_input_bindings,
            )
        except AssetManifestError as exc:
            raise AstridValueError(str(exc)) from exc
    if source_video:
        source_video_name = _stage_source_video(
            source_video,
            readiness_profile=readiness_profile,
            output_root=output_root,
        )
        # Bind through the workflow's declared public input contract.  The
        # node/field is owned by the workflow; repeating it in the executor
        # arguments caused the old path to mutate a sealed bundle after its
        # revision had been established.
        if "source_video" in workflow_input_bindings:
            raise AstridValueError("source_video was supplied by more than one input path")
        workflow_input_bindings["source_video"] = source_video_name
    if "source_video" in workflow_input_bindings:
        # Under local_server this is a managed asset (``--source-video`` itself
        # is still rejected above); it is uploaded after the same preflight.
        from astrid.packs.vibecomfy.invocation_preflight import preflight_invocation

        staged_input = _source_video_input_directory(
            readiness_profile,
            output_root,
        ) / str(workflow_input_bindings["source_video"])
        # This is intentionally before model/session setup.  The SDK performs
        # the same CPU-only check before admission; repeating it against the
        # actual staged basename catches collisions, renames, and target-side
        # byte changes before H3 warms the GPU or Comfy receives a prompt.
        preflight_invocation(
            workflow_path,
            run_inputs=workflow_input_bindings,
            comfy_url=comfy_url,
            source_video_path=staged_input,
            expected_source_node=source_video_node,
            expected_source_field=source_video_widget,
            phase="worker-staged",
        )
    from astrid.core.generation.engine_readiness import ComfyProvenance

    provenance = ComfyProvenance()
    provenance.source(workflow_path)
    producer_run_id = f"astrid-{uuid4().hex}"
    producer_context = {
        "comfy_provenance": provenance,
        "values": dict(workflow_input_bindings),
        "target": (execution_request.get("target") if isinstance(execution_request, dict) else None)
                  or {"kind": "managed" if prepared else "local_server" if comfy_url else "default", "endpoint": comfy_url or None},
        "execution_binding": execution_request.get("execution_binding") if isinstance(execution_request, dict) else None,
        "requirements": admitted_requirements,
    }
    settlement_attempt = attempt_identity

    production_kwargs: dict[str, Any] = {
        "task_identity": task_identity,
        "expected_execution_identity": (
            None if execution_identity == "-" else execution_identity
        ),
        "profile_id": profile_id,
        "hc03_profile": readiness_profile,
    }
    if workflow_input_bindings:
        production_kwargs["workflow_input_bindings"] = workflow_input_bindings
    if comfy_url:
        production_kwargs["comfy_url"] = comfy_url
    if comfy_output_dir:
        production_kwargs["comfy_output_dir"] = comfy_output_dir
    if attempt_identity != "-":
        production_kwargs["attempt_identity"] = attempt_identity
    try:
        if synthetic is None and engine_local_run:
            # Keep preparation and endpoint-bound execution under the same
            # failure boundary so setup failures retain their attempt receipt.
            from astrid.packs.vibecomfy.local_job import run_owned_action

            settlement_attempt = uuid4().hex if attempt_identity == "-" else attempt_identity
            return run_owned_action(
                workflow_path,
                output_root,
                task_identity=task_identity,
                attempt_identity=settlement_attempt,
                expected_execution_identity=None if execution_identity == "-" else execution_identity,
                align=align or "check",
                workflow_inputs=json.dumps(workflow_input_bindings, sort_keys=True),
                execution_request=execution_request,
                manifest=manifest,
                entry=entry,
                after_outputs_job=after_outputs_job,
            )
        with provenance.capture():
            if synthetic is None and prepared is not None:
                # Trusted host already aligned this exact attempt and verified
                # the owned HTTP listener. The worker has no lifecycle authority.
                local = _AttachedServer(adapter, output_root, production_kwargs)
                local.submit(comfy_url, workflow_path)
                production_result = local.result
            elif synthetic is None:
                # Attached: the engine probes the caller's endpoint, then trusts it. It never aligns by default.
                manifest = {"engine": "comfyui", "models": [], "extra": {"nodes": []}}
                local = _AttachedServer(adapter, output_root, production_kwargs)
                _engine_for(manifest).run(
                    # An explicit --align (ASTRID_ALIGN) reaches the engine; the attached default stays trust.
                    {"workflow": workflow_path, "out": output_root, "manifest": manifest, "mode": align or "trust",
                     "endpoint": comfy_url}, local)
                production_result = local.result
            else:
                run, marker = synthetic
                production_kwargs["profile_id"] = "t9_cpu_stub"
                keys = ("ASTRID_T9_MODEL_SUBSTITUTE_MARKER", "ASTRID_T9_MODEL_SUBSTITUTE_CALLS")
                previous = {key: os.environ.get(key) for key in keys}
                try:
                    os.environ[keys[0]] = marker["activation_marker_path"]
                    os.environ[keys[1]] = marker["calls_path"]
                    production_result = run(workflow_path, output_root, **production_kwargs)
                finally:
                    for key, value in previous.items():
                        if value is None:
                            os.environ.pop(key, None)
                        else:
                            os.environ[key] = value
    except BaseException as error:
        from astrid.core.generation.job_evidence import mark_job_collect
        mark_job_collect()
        if settlement_attempt != "-" and not getattr(error, "_astrid_settlement_done", False):
            cast(_SettlementFailure, error)._astrid_settlement_done = True
            _settle_failed_attempt(output_root, workflow_path, source_snapshot,
                                   task_identity, settlement_attempt, producer_run_id,
                                   workflow_input_bindings, producer_context, error)
        raise

    from astrid.core.generation.job_evidence import mark_job_collect
    mark_job_collect()
    if production_result.managed_generation_result_path is not None:
        from astrid.core.generation.progress import write_progress
        write_progress("finalize")
        manifest = _materialize_managed_generation_result(
            output_root,
            production_result,
            task_identity=task_identity,
            attempt_identity=(None if attempt_identity == "-" else attempt_identity),
            workflow_path=workflow_path,
            source_snapshot=source_snapshot,
            producer_context=producer_context,
            after_outputs=_after_outputs(after_outputs_job),
        )
        execution = manifest["managed_generation_result"]["outcomes"]["execution"]
        if execution["status"] != "succeeded":
            error = AstridError(
                execution.get("message") or f"producer execution {execution['status']}",
                code=execution.get("code") or f"producer_{execution['status']}",
            )
            cast(_SettlementFailure, error)._astrid_settlement_done = True
            raise error
        return manifest

    _refuse_unsealed_hook(after_outputs_job)
    inventory = production_result.outputs
    if comfy_url:
        raise AstridValueError("local_server requires VibeComfy managed_generation_result_path")

    sources: list[Path] = []
    output_root = output_root.expanduser().resolve()
    for ordinal, raw_path in enumerate(inventory):
        if not isinstance(raw_path, (str, Path)) or not str(raw_path):
            raise AstridValueError(
                f"VibeComfy artifact inventory entry {ordinal} is not a path"
            )
        raw_source = Path(raw_path).expanduser()
        if raw_source.is_symlink():
            raise AstridValueError(
                f"VibeComfy artifact inventory entry {ordinal} is a symlink"
            )
        source = raw_source.resolve()
        if not source.is_file() or not source.is_relative_to(output_root):
            raise FileNotFoundError(
                f"VibeComfy artifact inventory entry {ordinal} escaped output custody: {source}"
            )
        if source.stat().st_nlink != 1:
            raise AstridValueError(
                f"VibeComfy artifact inventory entry {ordinal} is not privately owned"
            )
        sources.append(source)

    if not sources:
        raise AstridValueError("VibeComfy workflow completed with an empty artifact inventory")

    artifacts_root = output_root / "artifacts"
    artifacts_root.mkdir(parents=True, exist_ok=True)
    outputs: list[dict[str, Any]] = []
    taken: set[str] = set()
    for ordinal, source in enumerate(sources):
        destination = artifacts_root / _friendly_output_name(source.name, "output", taken)
        if source != destination.resolve():
            shutil.copy2(source, destination)
        outputs.append(
            {
                "path": destination.relative_to(output_root).as_posix(),
                "name": "vibecomfy_run",
                "ordinal": ordinal,
                "role": "result",
                "is_primary": ordinal == 0,
                "media_type": mimetypes.guess_type(source.name)[0]
                or "application/octet-stream",
            }
        )

    if attempt_identity != "-":
        # Older producers may expose only a verified inventory. Keep it in
        # the same run-result profile and state unavailable facts explicitly.
        payload = {
            "schema_version": 1, "kind": "managed-generation-result.v1",
            "task_id": task_identity, "attempt_id": attempt_identity,
            "producer_run_id": producer_run_id, "created": datetime.now(timezone.utc).isoformat(),
            "inputs": {"values": workflow_input_bindings}, "warnings": [],
            "outputs": [{
                "producer_output_id": f"{producer_run_id}:{row['ordinal']}",
                "output_port": row["name"], "ordinal": row["ordinal"], "path": row["path"],
                "media_type": row["media_type"], "bytes": (output_root / row["path"]).stat().st_size,
                "sha256": hashlib.sha256((output_root / row["path"]).read_bytes()).hexdigest(),
            } for row in outputs],
            "outcomes": {phase: {"status": "not_started" if phase == "publication" else "succeeded"}
                         for phase in ("execution", "retrieval", "verification", "publication")},
            "evidence": {"producer": {}, "transport": {}},
        }
        envelope = output_root / "managed-generation-result.json"
        envelope.write_text(json.dumps(payload), encoding="utf-8")
        return _materialize_managed_generation_result(
            output_root, SimpleNamespace(managed_generation_result_path=envelope),
            task_identity=task_identity, attempt_identity=attempt_identity,
            workflow_path=workflow_path, source_snapshot=source_snapshot, producer_context=producer_context,
        )

    manifest = build_manifest(
        kind="vibecomfy.run",
        inputs={
            "workflow": str(workflow_path),
            **({"source_video": str(Path(source_video).expanduser().resolve())} if source_video else {}),
            **({"managed_assets": str(Path(managed_assets).expanduser().resolve())} if managed_assets else {}),
            **({"workflow_input_bindings": workflow_input_bindings} if workflow_input_bindings else {}),
        },
        outputs=outputs,
        created=datetime.now(timezone.utc).isoformat(),
        schema_version=2,
        warnings=[],
        engine_run_id=None,
        engine_prompt_id=None,
    )
    return write_manifest(output_root / "manifest.json", manifest)


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        scratch = (
            args.out.expanduser().resolve().parent
            if args.out is not None
            else Path.cwd()
        )
        with staged_workflow_path(
            workflow=args.workflow,
            python=args.python,
            companion=args.companion,
            source=args.source,
            scratch=scratch,
        ) as (workflow_path, _authority):
            if args.command == "validate":
                return subprocess.run(
                    [
                        sys.executable,
                        "-X",
                        "utf8",
                        "-m",
                        "vibecomfy.cli",
                        "validate",
                        str(workflow_path),
                    ]
                ).returncode
            if args.out is None:
                return render_astrid_error(
                    AstridError(
                        "vibecomfy.run: --out is required for run",
                        recovery_command="python3 -m astrid executors run vibecomfy.run --help",
                    )
                )
            _run_and_settle(
                workflow_path,
                args.out,
                task_identity=args.task_identity,
                execution_identity=args.execution_identity,
                readiness_profile_path=args.readiness_profile_path,
                readiness_profile_hash=args.readiness_profile_hash,
                attempt_identity=args.attempt_identity,
                source_video=args.source_video,
                source_video_node=args.source_video_node,
                source_video_widget=args.source_video_widget,
                managed_assets=args.managed_assets,
                workflow_inputs=args.workflow_inputs,
                after_outputs_job=args.after_outputs_job,
                comfy_url=args.comfy_url,
                comfy_output_dir=args.comfy_output_dir,
                align=os.environ.get("ASTRID_ALIGN") if os.environ.get("ASTRID_ALIGN") in ("align", "check", "trust") else None,
                entry=os.environ.get("ASTRID_GENERATION_ENTRY") or None,
            )
    except Exception as exc:
        sys.stderr.write("".join(traceback.format_exception(type(exc), exc, exc.__traceback__)))
        error = exc if isinstance(exc, AstridError) else AstridError(
            f"vibecomfy.run: {exc}",
            recovery_command=(
                "astrid generate scan" if args.comfy_url
                else "python3 -m astrid executors run vibecomfy.run --help"
            ),
        )
        render_astrid_error(error)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

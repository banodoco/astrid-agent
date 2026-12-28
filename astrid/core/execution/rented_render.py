"""Plan 25 RT2. Run one approved managed render on one isolated rented worker and publish locally.

``rendering.render`` stays the sole task authority: it is admitted, leased, settled
and published exactly as a local render is. Only the step that turns frames into
bytes moves. The host (the parent) materializes the approved objects (the timeline
reference, the frozen config, the registry and the closed asset list) in the
worker's attempt-local ``managed-objects``, launches the existing bounded
``render_export`` child there, and owns everything around it: the claim, the
bounded wait, the termination, the final inventory and the release.

Nothing the worker returns is trusted until it is verified here: the worker's
identity (task, attempt, timeline version, plan), the output's path, digest and
byte count, and a playable file on this machine. Verified bytes then enter the
ordinary harvest, so a rented render settles through the same lease, fence and
publication path as a local one. A stale or cancelled attempt publishes nothing,
and a settled attempt is never rented or published a second time.
"""

from __future__ import annotations

import hashlib
import json
import shlex
import shutil
import sys
import tempfile
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Mapping

from astrid.core._shared.result_manifest import ResultManifestError, validate_result_manifest
from astrid.core.contracts.errors import AstridError

from .host_errors import HostError

WORKER_STAGING = "rented-render"
RECEIPT = "receipt.json"
WORKER_CHILD = "astrid.packs.rendering.actions.render.task_adapter"
# Inputs the bounded render_export child does not carry. A rented render refuses
# them before any transfer or spend rather than silently rendering something else.
UNSUPPORTED_INPUTS = ("render_window", "profile", "delivery_audio", "review", "backend_config", "media_dependency")
_MAX_WORKER_SECONDS = 60 * 60


def is_rented(inputs: Mapping[str, Any]) -> bool:
    """True when admission captured a rented destination for this render."""
    plan = inputs.get("render_destination")
    return isinstance(plan, Mapping) and plan.get("destination") == "rented"


def snapshot_verified_render_outputs(output_root: Path, attempt_output_root: Path) -> Path:
    """Copy a validated render receipt and its exact bytes before cleanup.

    Descendant custody may remain uncertain after the original command exits.
    Its mutable output paths cannot then supply the successful publication.
    """
    manifest_path = output_root / "manifest.json"
    if manifest_path.is_symlink() or not manifest_path.is_file():
        raise HostError("render result manifest receipt is unavailable")
    try:
        encoded = manifest_path.read_bytes()
        manifest = json.loads(encoded)
        if not isinstance(manifest, dict):
            raise HostError("render result manifest must be an object")
        validated = validate_result_manifest(manifest, staging_root=output_root)
        snapshot = Path(tempfile.mkdtemp(prefix=".verified-render-", dir=attempt_output_root))
        for output in validated.outputs:
            destination = snapshot / output.path
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(output_root / output.path, destination)
        (snapshot / "manifest.json").write_bytes(encoded)
        # Catch a writer changing any source between validation and copy.
        validate_result_manifest(manifest, staging_root=snapshot)
    except (OSError, ValueError, AstridError) as exc:
        raise HostError(f"render output verification failed: {exc}") from exc
    return snapshot


def _file_digest(path: Path) -> tuple[str, int]:
    digest, size = hashlib.sha256(), 0
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            digest.update(chunk)
            size += len(chunk)
    return digest.hexdigest(), size


def _write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, sort_keys=True, separators=(",", ":")) + "\n", encoding="utf-8")


def _json_file(value: Any, label: str, attempt: Path) -> Any:
    """Read one host-written JSON document that must live inside this attempt."""
    path = Path(str(value))
    try:
        if path.is_symlink() or not path.resolve(strict=True).is_relative_to(attempt.resolve()):
            raise ValueError("outside the attempt")
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise HostError(f"rented render {label} is not an attempt-local JSON document: {exc}") from exc


def _admitted_plan(inputs: Mapping[str, Any]) -> Any:
    """The approved plan RT1 captured, re-bound to the frozen authority it was admitted with."""
    from astrid.packs.rendering.actions.render.remote_render import (
        APPROVED_RENTED_RENDER_IMAGE,
        RemoteRenderPlan,
        RenderDestinationRefused,
        verify_remote_render_pins,
    )

    envelope = inputs["render_destination"]
    try:
        plan = RemoteRenderPlan(
            destination=envelope["destination"],
            renderer=envelope.get("renderer"),
            image=envelope["image"],
            features=tuple(envelope["features"]),
            assets=tuple(dict(row) for row in envelope["assets"]),
            pins=dict(envelope["pins"]),
            plan_digest=envelope["plan_digest"],
        )
    except (KeyError, TypeError) as exc:
        raise HostError(f"rented render plan is incomplete: {exc!r}") from exc
    if plan.image != APPROVED_RENTED_RENDER_IMAGE:
        raise HostError("rented render plan names a worker image that is not approved")
    authority = inputs.get("timeline_authority")
    if isinstance(authority, str):
        authority = json.loads(authority)
    if not isinstance(authority, Mapping):
        raise HostError("rented render requires the frozen timeline authority")
    try:
        verify_remote_render_pins(plan, SimpleNamespace(authority=lambda: authority))
    except RenderDestinationRefused as exc:
        raise HostError(str(exc)) from exc
    return plan, dict(authority)


def _refuse_unsupported(inputs: Mapping[str, Any]) -> None:
    named = [name for name in UNSUPPORTED_INPUTS if inputs.get(name) not in (None, False, "", {}, [])]
    review = inputs.get("review_context")
    if isinstance(review, Mapping) and review.get("element_resources"):
        named.append("element_resources")
    if named:
        raise HostError(
            "a rented render cannot carry " + ", ".join(sorted(named))
            + "; render locally or remove them"
        )
    name = inputs.get("output_name")
    if not isinstance(name, str) or Path(name).name != name or not name.endswith(".mp4"):
        raise HostError("a rented render publishes a plain .mp4 output_name")
    if not isinstance(inputs.get("timeline_ref"), str) or not inputs["timeline_ref"].strip():
        raise HostError("a rented render requires canonical timeline_ref mode")


def _approved_objects(plan: Any, inputs: Mapping[str, Any]) -> tuple[dict[str, Path], dict[str, str]]:
    """The closed set of media the worker may receive: ``{staged name: host file}`` and its lookup keys."""
    materialized = inputs.get("materialized_objects")
    root = inputs.get("materialized_root")
    if not isinstance(materialized, Mapping) or not root:
        raise HostError("rented render has no host materialization to ship")
    root = Path(str(root)).resolve()
    files: dict[str, Path] = {}
    keys: dict[str, str] = {}

    def source(value: Any, label: str) -> Path:
        path = Path(str(value))
        if path.is_symlink() or not path.is_file() or not path.resolve().is_relative_to(root):
            raise HostError(f"rented render object {label!r} is not a materialized regular file")
        return path

    for row in plan.assets:
        digest = str(row["content_sha256"]).removeprefix("sha256:")
        found = next((materialized[key] for key in (row["media_id"], digest) if key in materialized), None)
        if found is None:
            raise HostError(f"rented render object {row['media_id']!r} has no host materialization")
        path = source(found, row["media_id"])
        if _file_digest(path)[0] != digest:
            raise HostError(f"rented render object {row['media_id']!r} differs from its approved digest")
        name = f"{digest}.media"
        files[name] = path
        keys[row["media_id"]] = keys[digest] = name
    if "theme" in materialized:
        files["theme.json"] = source(materialized["theme"], "theme")
        keys["theme"] = "theme.json"
    return files, keys


def _frozen_documents(plan: Any, inputs: Mapping[str, Any], attempt: Path) -> tuple[Any, Any]:
    """The frozen config and registry, proven to be the admitted snapshot and the approved asset list."""
    source = getattr(inputs, "timeline_source", None)
    if source is not None:
        try:
            source.validate(inputs["timeline"], inputs["assets_registry"])
        except ValueError as exc:
            raise HostError(f"rented render snapshot differs from its admitted source: {exc}") from exc
    config = _json_file(inputs.get("timeline"), "timeline", attempt)
    derived = _json_file(inputs.get("assets_registry"), "assets_registry", attempt)
    assets = derived.get("assets") if isinstance(derived, Mapping) else None
    if not isinstance(assets, Mapping):
        raise HostError("rented render registry is invalid")
    approved = {row["key"]: row for row in plan.assets}
    if set(assets) != set(approved):
        raise HostError("rented render registry differs from the approved asset list")
    registry = {**derived, "assets": {}}
    for key, entry in assets.items():
        identity = entry.get("object_id") or entry.get("media_id") if isinstance(entry, Mapping) else None
        digest = str(entry.get("content_sha256", "")).removeprefix("sha256:") if isinstance(entry, Mapping) else ""
        if identity != approved[key]["media_id"] or digest != str(approved[key]["content_sha256"]).removeprefix("sha256:"):
            raise HostError(f"rented render asset {key!r} differs from the approved asset list")
        registry["assets"][key] = {name: value for name, value in entry.items() if name != "file"}
    return config, registry


def _stage_worker_tree(host_root: Path, plan: Any, inputs: Mapping[str, Any], attempt: Path,
                       identity: Mapping[str, Any]) -> Path:
    """Write the exact tree the worker receives; nothing outside it can leave this machine."""
    config, registry = _frozen_documents(plan, inputs, attempt)
    files, keys = _approved_objects(plan, inputs)
    tree = host_root / "ship"
    shutil.rmtree(tree, ignore_errors=True)
    objects_dir = tree / "attempt" / "managed-objects"
    objects_dir.mkdir(parents=True)
    for name, source in files.items():
        shutil.copyfile(source, objects_dir / name)
    _write_json(objects_dir / "frozen-config.json", config)
    _write_json(objects_dir / "registry.json", registry)
    version = plan.pins["config_version"]
    rows = {}
    for path in sorted(objects_dir.iterdir()):
        digest, size = _file_digest(path)
        rows[path.name] = {"sha256": digest, "bytes": size}
    _write_json(objects_dir / "timeline-reference.json", {
        "timeline_ref": inputs["timeline_ref"],
        "expected_version": version,
        "plan_digest": plan.plan_digest,
        "pins": dict(plan.pins),
        "objects": rows,
    })
    params: dict[str, Any] = {
        "timeline_ref": inputs["timeline_ref"],
        "expected_version": version,
        "output_filename": inputs["output_name"],
        "materialized_objects": keys,
    }
    if plan.renderer:
        params["selector"] = plan.renderer
    if inputs.get("editor_pack_revisions"):
        params["editor_pack_revisions"] = dict(inputs["editor_pack_revisions"])
    _write_json(tree / "task.json", {
        "id": identity["task_id"],
        "attempt_id": identity["attempt_id"],
        "created_at": "",
        "spec": {
            "family": "render_export",
            "project_slug": "rented-render",
            "params": params,
            "managed_snapshot": {
                "reference": "timeline-reference.json",
                "config": "frozen-config.json",
                "registry": "registry.json",
            },
        },
    })
    return tree


class _Rental:
    """One claimed worker, released at most once however cleanup and cancellation interleave."""

    def __init__(self, provider: Any, claim: Any) -> None:
        self.provider, self.claim = provider, claim
        self._lock = threading.Lock()
        self._released = False

    def release(self) -> None:
        with self._lock:
            if self._released:
                return
            self._released = True
            self.provider.release(self.claim)


def _reusable_result(attempt: Path, identity: Mapping[str, Any], plan: Any, name: str) -> tuple[Path, dict[str, Any]] | None:
    """A verified result already staged for this exact task, attempt and plan; None when there is none.

    A fresh host that reruns an attempt gets a sibling spool and leaves the original in place, so
    the original (or this) spool may hold a result a crash kept from being published. It is reused
    only when its bytes still verify; anything else is not a result and a new worker is rented.
    """
    for spool in (attempt, *sorted(attempt.parent.glob(f"{identity['task_id']}-{identity['attempt_id']}*"))):
        staged = spool / WORKER_STAGING
        try:
            saved = json.loads((staged / RECEIPT).read_text(encoding="utf-8"))
            fetched = staged / "fetched"
            validate_result_manifest(json.loads((fetched / "manifest.json").read_text(encoding="utf-8")),
                                     staging_root=fetched)
            digest = "sha256:" + _file_digest(fetched / name)[0]
        except (OSError, ValueError, AstridError):
            continue
        if ((saved.get("task_id"), saved.get("attempt_id"), saved.get("plan_digest"), saved.get("output_name"))
                == (identity["task_id"], identity["attempt_id"], plan.plan_digest, name)
                and saved.get("verified", {}).get("digest") == digest):
            return staged, saved
    return None


def _verify_worker_result(fetched: Path, identity: Mapping[str, Any], plan: Any,
                          inputs: Mapping[str, Any]) -> dict[str, Any]:
    """Prove version, task, attempt, path, digest, byte count and a playable file, locally."""
    name = inputs["output_name"]
    try:
        manifest = json.loads((fetched / "manifest.json").read_text(encoding="utf-8"))
        validated = validate_result_manifest(manifest, staging_root=fetched)
    except (OSError, ValueError, ResultManifestError) as exc:
        raise HostError(f"rented render result failed verification: {exc}") from exc
    worker = manifest.get("worker")
    expected = {
        "task_id": identity["task_id"], "attempt_id": identity["attempt_id"],
        "timeline_ref": inputs["timeline_ref"], "expected_version": plan.pins["config_version"],
        "plan_digest": plan.plan_digest,
    }
    if not isinstance(worker, Mapping) or any(worker.get(key) != value for key, value in expected.items()):
        raise HostError("rented render result belongs to another task, attempt, version or plan")
    pid = worker.get("process_id")
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        raise HostError("rented render result carries no worker process evidence")
    if len(validated.outputs) != 1 or validated.outputs[0].path != name or not validated.outputs[0].is_primary:
        raise HostError("rented render result must be exactly the one declared video")
    video = fetched / name
    digest, size = _file_digest(video)
    if validated.outputs[0].content_hash != f"sha256:{digest}" or validated.outputs[0].bytes != size:
        raise HostError("rented render video differs from its declared digest or byte count")
    from astrid.sdk.project_render import playable_video_problem

    problem = playable_video_problem(video)
    if problem is not None:
        raise HostError(f"rented render video is not playable: {problem}")
    if not (fetched / f"{name}.provenance.json").is_file():
        raise HostError("rented render produced no provenance sidecar to stamp the pinned timeline authority")
    return {"process_id": pid, "digest": f"sha256:{digest}", "bytes": size, "worker": dict(worker)}


def _stamp_and_publish(fetched: Path, output_root: Path, inputs: Mapping[str, Any], authority: Mapping[str, Any]) -> None:
    """Place the verified bytes in the output root with the same receipt a local render writes."""
    from astrid.core._shared.result_manifest import build_manifest, write_manifest

    name = inputs["output_name"]
    sidecar = fetched / f"{name}.provenance.json"
    try:
        payload = json.loads(sidecar.read_text(encoding="utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("render provenance must be a JSON object")
        payload["canonical_timeline"] = dict(authority)
        sidecar.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    except (OSError, ValueError) as exc:
        raise HostError(f"rented render provenance could not be stamped: {exc}") from exc
    output_root.mkdir(parents=True, exist_ok=True)
    for member in (name, sidecar.name):
        shutil.copyfile(fetched / member, output_root / member)
    write_manifest(output_root / "manifest.json", build_manifest(
        kind="rendering.render",
        inputs={"timeline": str(inputs.get("timeline")), "selector": inputs.get("selector"), "output_name": name},
        outputs=[
            {"name": "video", "path": name, "type": "file", "artifact_type": "clip/visual",
             "role": "result", "is_primary": True},
            {"name": "provenance", "path": sidecar.name, "type": "file",
             "artifact_type": "metadata/provenance", "role": "auxiliary", "is_primary": False},
        ],
        created=json.loads((fetched / "manifest.json").read_text(encoding="utf-8")).get("created") or "rented",
    ))


def _rent_and_render(host: Any, plan: Any, inputs: Mapping[str, Any], attempt: Path, host_root: Path,
                     identity: Mapping[str, Any], cancelled: Callable[[], bool]) -> tuple[Any, dict[str, Any]]:
    """Claim one worker, run the child on it, fetch its inventory, release it.

    Returns ``(cleanup_error, facts)``. A release that cannot be proven never turns a
    verified render into a failure; it is latched and returned for the host's retained
    attempt. A failure during the run keeps its own exception, and the release still runs.
    """
    from astrid.packs.runpod import remote_placement as rp

    from .generic_host import CommandCleanupUnresolved, HostCancelled

    provider = getattr(host, "render_rental", None)
    if provider is None:
        raise HostError("this host has no render rental configured; render locally or configure a rental")
    limits = rp.Limits.from_env()
    bound = float(min(limits.deadline_seconds, _MAX_WORKER_SECONDS))
    tree = _stage_worker_tree(host_root, plan, inputs, attempt, identity)
    if cancelled():
        raise HostCancelled("rented render cancelled before a worker was claimed")
    claim = provider.claim(rp.ClaimSpec(
        deadline_seconds=int(bound), max_spend_eur=limits.max_spend_eur, image=plan.image))
    rental = _Rental(provider, claim)
    facts: dict[str, Any] = {"pod_id": claim.pod_id, "image": plan.image}
    try:
        if claim.identity.get("image") != plan.image:
            raise HostError("the rented worker is not the approved image")
        ops = claim.ops
        python = str(claim.identity.get("python") or f"{rp.POD_VENV}/bin/python")
        run_root = f"{claim.identity.get('runs_root') or rp.RUNS_ROOT}/" + hashlib.sha256(
            f"{identity['task_id']}:{identity['attempt_id']}:{identity['fence']}".encode()).hexdigest()[:24]
        code, out, err = ops.exec(
            f"command -v ffmpeg >/dev/null && {shlex.quote(python)} -c 'import {WORKER_CHILD}'", 120)
        if code != 0:
            raise HostError(f"the rented worker cannot run the render_export child: {(err or out)[-300:]}")
        rp.ship_directory(ops, tree, run_root, scratch=host_root / "transfer")
        if cancelled():
            raise HostCancelled("rented render cancelled before launch")
        command = (
            f"cd {shlex.quote(run_root)} && exec {shlex.quote(python)} -X utf8 -m {WORKER_CHILD} "
            f"--task-json {shlex.quote(run_root + '/task.json')} "
            f"--staging-dir {shlex.quote(run_root + '/attempt')} --deadline-seconds {int(bound)}"
        )
        try:
            _started, record = rp.run_detached_job(
                ops, command, deadline_seconds=bound, cancelled=cancelled,
                poll_seconds=min(1.0, limits.poll_seconds))
        except rp.JobCancelled as exc:
            raise HostCancelled(str(exc)) from exc
        if record.get("exit_code") != 0:
            raise HostError(f"the rented render exited {record.get('exit_code')}")
        fetched = host_root / "fetched"
        shutil.rmtree(fetched, ignore_errors=True)
        remote = f"{run_root}/attempt"
        name = inputs["output_name"]
        for member in ("manifest.json", name, f"{name}.provenance.json"):
            rp.fetch_file(ops, f"{remote}/{member}", fetched / member)
    except BaseException:
        try:
            rental.release()
        except BaseException as release_error:  # noqa: BLE001 - never mask the run's own failure
            host._latch_cleanup_uncertainty(
                f"rented render worker release unresolved: {type(release_error).__name__}")
        raise
    try:
        rental.release()
    except BaseException as release_error:  # noqa: BLE001 - an unproven release is billing custody
        host._latch_cleanup_uncertainty(
            f"rented render worker release unresolved: {type(release_error).__name__}")
        # The verified render stands; the retained attempt is the recovery evidence.
        return CommandCleanupUnresolved(
            f"rented render worker release unresolved: {type(release_error).__name__}"), facts
    return None, facts


def run_rented_render(host: Any, record: Any, inputs: Mapping[str, Any], output_root: Path, attempt: Path,
                      cancelled: Callable[[], bool] | None, import_binding: Mapping[str, Any] | None) -> Any:
    """Render ``rendering.render`` on one rented worker; the result matches a local command's.

    Raises ``HostCancelled`` for a cancelled or stale attempt before anything is published.
    """
    from astrid.core._shared.result_manifest import HarvestError, harvest_staged_outputs

    from .generic_host import HostCancelled, _bind_host_owned_command_outputs

    cancelled = cancelled or (lambda: False)
    binding = import_binding or {}
    identity = {key: binding.get(key) for key in ("task_id", "attempt_id", "fence")}
    if not all(identity[key] not in (None, "") for key in ("task_id", "attempt_id", "fence")):
        raise HostError("a rented render requires its admitted task, attempt and fence")
    attempt = Path(attempt).resolve()
    plan, authority = _admitted_plan(inputs)
    _refuse_unsupported(inputs)
    host_root = attempt / WORKER_STAGING
    name = inputs["output_name"]
    reusable = _reusable_result(attempt, identity, plan, name)
    cleanup_error = None
    if reusable is None:
        shutil.rmtree(host_root, ignore_errors=True)
        host_root.mkdir(parents=True)
        cleanup_error, facts = _rent_and_render(host, plan, inputs, attempt, host_root, identity, cancelled)
        verified = _verify_worker_result(host_root / "fetched", identity, plan, inputs)
        # Written before anything is published: a retried attempt reuses these verified
        # bytes and never rents, or publishes, a second render.
        _write_json(host_root / RECEIPT, {
            "task_id": identity["task_id"], "attempt_id": identity["attempt_id"], "fence": identity["fence"],
            "plan_digest": plan.plan_digest, "output_name": name, "verified": verified, "facts": facts,
        })
    else:
        staged, saved = reusable
        verified, facts = saved["verified"], saved["facts"]
        if staged != host_root:
            shutil.copytree(staged / "fetched", host_root / "fetched")
    if cancelled():
        # A cancelled or superseded attempt must publish nothing.
        raise HostCancelled("rented render attempt ended before its verified result was published")
    _stamp_and_publish(host_root / "fetched", output_root, inputs, authority)
    attempt_output_root = (attempt / "outputs").resolve()
    values = {**inputs, "out": str(output_root), "run_root": str(attempt), "python_exec": sys.executable}
    for port in record.definition.inputs:
        if port.name not in values and port.default is not None:
            values[port.name] = port.default
    values, _ = _bind_host_owned_command_outputs(record, values, output_root=output_root)
    snapshot = snapshot_verified_render_outputs(output_root, attempt_output_root)
    try:
        outputs = harvest_staged_outputs(
            snapshot, definition=record.definition, declared_outputs=record.definition.outputs,
            values={**values, "out": str(snapshot)}, require=False)
    except HarvestError as exc:
        raise HostError(f"capability {record.id!r}: {exc}") from exc
    return SimpleNamespace(
        outputs=outputs, output_root=snapshot, producer_output_root=output_root, cleanup_error=cleanup_error,
        payload={
            "returncode": 0, "capability_digest": record.capability_digest, "process_id": verified["process_id"],
            "rented_render": {**facts, "plan_digest": plan.plan_digest, "digest": verified["digest"],
                              "bytes": verified["bytes"], "worker": verified["worker"]},
            **({"cleanup_uncertain": True, "cleanup_error": str(cleanup_error),
                "warnings": ["Render outputs verified; worker release remains unresolved."]}
               if cleanup_error is not None else {}),
        },
        returncode=0, process_id=verified["process_id"],
    )

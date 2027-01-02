"""Pinned-interpreter bridge from typed Astrid workflows to VibeComfy."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_PROFILE_CONFIGS = {
    "local_server": {
        "name": "local_server",
        "session_kind": "external_server",
        "warm_policy": "never",
        "cancellation": "delete-owned-prompt-and-interrupt-if-running",
    },
}

class ProductionEngineError(RuntimeError):
    """The pinned VibeComfy engine rejected or failed a typed workflow."""


@dataclass(frozen=True, slots=True)
class LoadedWorkflow:
    """Canonical loader result shared by host preflight and child execution."""

    resolved: Any
    model_id: str
    template_id: str
    workflow_identity: str
    workflow_revision: str
    workflow_content_digest: str
    workflow_conversion_object_info_sha256: str | None = None
    # A saved UI workflow's seed widgets read against the server schema it was converted with:
    # {node id: {"field", "value", "control"}}. None unless that conversion ran.
    saved_seed_controls: Mapping[str, Mapping[str, Any]] | None = None


@dataclass(frozen=True, slots=True)
class ProductionRunResult:
    """Structured producer completion retained across the engine boundary."""

    outputs: tuple[Path, ...]
    managed_generation_result_path: Path | None = None
    managed_generation_result: dict[str, Any] | None = None
    producer_run_id: str | None = None
    attempt_id: str | None = None
    readiness: dict[str, Any] | None = None


_LAST_PRODUCTION_RESULT: ProductionRunResult | None = None


#: SP-25 — one execution path. The local host (the App and the agent, reached
#: through ``astrid.packs.vibecomfy.local_job``) and the rented machine's
#: resident executor (which runs the pack action's declared command entrypoint,
#: ``astrid.packs.vibecomfy.actions.run.run.main``) both execute a dispatched
#: job through :func:`run_dispatched_execution`; only the transport that reaches
#: it differs. Each function of the path records itself in order, so a test can
#: assert that both transports execute the same functions after dispatch.
#:
#: Recording is off unless ``ASTRID_EXECUTION_TRACE`` names a file, so a
#: production job pays nothing for it.
EXECUTION_TRACE_ENV = "ASTRID_EXECUTION_TRACE"


def record_execution_step(step: str) -> None:
    """Append one function of the one execution path to the shared trace."""
    path = os.environ.get(EXECUTION_TRACE_ENV)
    if not path:
        return
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(step + "\n")


def run_dispatched_execution(
    workflow_path: str | Path,
    destination: str | Path,
    *,
    task_identity: str | None,
    attempt_identity: str | None = None,
    execution_identity: str = "-",
    align: str | None = None,
    comfy_url: str = "",
    comfy_output_dir: str = "",
    readiness_profile_path: str = "-",
    readiness_profile_hash: str = "-",
    source_video: str = "",
    source_video_node: str = "99",
    source_video_widget: str = "video",
    managed_assets: str = "",
    workflow_inputs: str = "{}",
    execution_request: Any = None,
    manifest: Mapping[str, Any] | None = None,
    entry: str | None = None,
    after_outputs_job: Any = "{}",
) -> dict[str, Any]:
    """The one execution path: run one already-dispatched job.

    ``local_job`` (the App's and the agent's local host) calls this, and so does
    the pack action's declared entrypoint that the resident executor runs for a
    rented job. The arguments are the job's own; the transport — an in-process
    call or the executor's worker frame — is the only difference.
    """
    record_execution_step("run_dispatched_execution")
    from astrid.packs.vibecomfy.actions.run import run as run_action

    record_execution_step("_run_and_settle")
    return run_action._run_and_settle(
        Path(workflow_path),
        Path(destination),
        task_identity=task_identity,
        execution_identity=execution_identity,
        attempt_identity=attempt_identity or "-",
        readiness_profile_path=readiness_profile_path,
        readiness_profile_hash=readiness_profile_hash,
        source_video=source_video,
        source_video_node=source_video_node,
        source_video_widget=source_video_widget,
        managed_assets=managed_assets,
        workflow_inputs=workflow_inputs,
        comfy_url=comfy_url,
        comfy_output_dir=comfy_output_dir,
        execution_request=execution_request,
        align=align,
        manifest=manifest,
        entry=entry,
        after_outputs_job=after_outputs_job,
    )


def _workflow_comfyui_version_requirement(resolved: Any) -> str | None:
    """Read the canonical workflow's typed ComfyUI version declaration."""
    bundle = _canonical_bundle_value(resolved)
    workflow = getattr(bundle, "workflow", None)
    requirements = getattr(workflow, "requirements", None)
    runtime = getattr(requirements, "runtime", None)
    declared = getattr(runtime, "comfy_version", None)
    if declared is None and isinstance(getattr(workflow, "metadata", None), Mapping):
        raw = workflow.metadata.get("requirements")
        if isinstance(raw, Mapping) and isinstance(raw.get("runtime"), Mapping):
            declared = raw["runtime"].get("comfy_version")
    if declared is None:
        return None
    if not isinstance(declared, str) or not declared.strip():
        raise ProductionEngineError(
            "workflow requirements.runtime.comfy_version must be a non-empty string"
        )
    return declared.strip()


def _profile_comfyui_version_requirement(hc03_profile: Any) -> str | None:
    """Read the release-bound ComfyUI contract from a worker profile."""
    if not isinstance(hc03_profile, Mapping):
        return None
    runtime = hc03_profile.get("runtime")
    if not isinstance(runtime, Mapping):
        return None
    declared = runtime.get("comfyui_version")
    if declared is None:
        return None
    if not isinstance(declared, str) or not declared.strip():
        raise ProductionEngineError(
            "worker readiness runtime.comfyui_version must be a non-empty string"
        )
    return declared.strip()


def _replace_references(value: Any, references: Mapping[str, str]) -> Any:
    if isinstance(value, str):
        return references.get(value, value)
    if isinstance(value, list):
        return [_replace_references(item, references) for item in value]
    if isinstance(value, dict):
        object_id = value.get("object_id")
        if (
            isinstance(object_id, str)
            and object_id in references
            and set(value).issubset({"kind", "object_id"})
        ):
            return references[object_id]
        return {
            key: _replace_references(item, references)
            for key, item in value.items()
        }
    return value


def _load_workflow(workflow: Mapping[str, Any], references: Mapping[str, str], scratch: Path):
    template_id = workflow.get("template_id")
    bindings = workflow.get("bindings")
    if isinstance(template_id, str) and isinstance(bindings, Mapping):
        from vibecomfy.registry.ready import repo_ready_template_discovery, workflow_from_ready
        from vibecomfy.resources import ready_templates_root

        discovery = repo_ready_template_discovery(root=ready_templates_root())
        resolved = workflow_from_ready(template_id, _discovery=discovery)
        for name, value in bindings.items():
            try:
                resolved.set_input(name, _replace_references(value, references))
            except ValueError as exc:
                # A typed producer must not silently lose a control or source
                # binding merely because the selected ready template does not
                # expose it.  Ignoring that case can run a template against a
                # default local file, violating CAS custody and UI semantics.
                raise ProductionEngineError(
                    f"ready template {template_id!r} does not expose typed input {name!r}"
                ) from exc
        return resolved

    raise ProductionEngineError(
        "production engine accepts only canonical ready-template workflows"
    )


def _canonical_bundle_value(resolved: Any) -> Any:
    """Bind a loader result to VibeComfy's canonical bundle authority."""
    try:
        from vibecomfy.workflow import VibeWorkflow
        from vibecomfy.workflow_bundle import WorkflowBundle, load_bundle
    except ImportError as exc:  # pragma: no cover - dependency boundary
        raise ProductionEngineError(
            "VibeComfy canonical workflow bundle support is unavailable"
        ) from exc
    if isinstance(resolved, WorkflowBundle):
        bundle = resolved
    elif isinstance(resolved, VibeWorkflow):
        bundle = load_bundle(resolved)
    else:
        raise ProductionEngineError(
            "production engine requires a canonical VibeComfy loader result"
        )
    bundle.require_canonical_authority("production engine execution")
    return bundle


def _bundle_declares_companion(source: Path) -> bool:
    """Whether the admitted bundle at ``source`` declares a ``.vibe.json`` companion.

    This is the signal ``_atomic_publish_pair`` publishes by: a companion is written only
    when ``bundle.ui_sidecar`` is set. A workflow that cannot be admitted cannot show its
    companion is legitimately absent, so it is treated as declaring one.
    """
    try:
        from vibecomfy.security.provenance import Provenance
        from vibecomfy.workflow_bundle import load_bundle

        return load_bundle(source, trust=Provenance.USER_CONFIRMED).ui_sidecar is not None
    except Exception:
        return True


def workflow_members(source: Path, *, companion_required: bool | None = None) -> dict[str, tuple[Path, bool]]:
    """Name each file of an admitted workflow and whether it is required.

    Declared once: staging and execution identity both read this. A Python
    workflow is its module and, when its bundle declares one, its companion;
    its source evidence is optional. ``companion_required`` is the bundle's own
    declaration when the caller already holds the admitted bundle; otherwise it
    is read from the bundle, and only when the companion is absent.
    """
    if source.suffix.lower() != ".py":
        return {"workflow": (source, True)}
    companion = source.with_suffix(".vibe.json")
    if companion_required is None:
        companion_required = companion.exists() or _bundle_declares_companion(source)
    return {
        "python": (source, True),
        "companion": (companion, companion_required),
        "source": (source.with_name("source.json"), False),
    }


def _workflow_content_digest(source: Path, *, companion_required: bool | None = None) -> str:
    """Bind execution identity to the exact admitted input member bytes."""
    digest = hashlib.sha256()
    absent: list[str] = []
    for name, (member, required) in workflow_members(source, companion_required=companion_required).items():
        if not required and not member.exists():
            absent.append(name)
            continue
        try:
            payload = member.read_bytes()
        except OSError as exc:
            raise ProductionEngineError(
                f"canonical workflow member could not be read: {member}"
            ) from exc
        digest.update(len(payload).to_bytes(8, "big"))
        digest.update(payload)
    # An absent member is bound by name, so a missing companion and a missing source never collide.
    if "source" in absent:
        digest.update(b"\0source.json:absent\0")
    if "companion" in absent:
        digest.update(b"\0companion.vibe.json:absent\0")
    return "sha256:" + digest.hexdigest()


def _ui_workflow_identity(workflow: Mapping[str, Any], source_bytes: bytes) -> str:
    """Use declared UI identity when present, otherwise its exact content hash."""
    candidates = [
        workflow.get("workflow_identity"),
        workflow.get("workflow_id"),
        workflow.get("id"),
    ]
    nested_source = workflow.get("source")
    if isinstance(nested_source, Mapping):
        candidates.extend(
            (
                nested_source.get("id"),
                nested_source.get("workflow_identity"),
                nested_source.get("workflow_id"),
            )
        )
    for candidate in candidates:
        if isinstance(candidate, str) and candidate.strip():
            return candidate.strip()
    return hashlib.sha256(source_bytes).hexdigest()


def _is_saved_ui_workflow(workflow_path: str | Path) -> bool:
    """A person's own saved ComfyUI UI JSON (not a canonical bundle, template or .py workflow)."""
    source = Path(workflow_path).expanduser()
    if source.suffix.lower() == ".py":
        return False
    try:
        raw = json.loads(source.read_bytes().decode("utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return False
    canonical = isinstance(raw, Mapping) and isinstance(raw.get("template_id"), str) and isinstance(
        raw.get("bindings"), Mapping)
    return isinstance(raw, Mapping) and not canonical


_SEED_CONTROLS = frozenset({"fixed", "randomize", "increment", "decrement"})
_NON_WIDGET_KEYS = frozenset({"forceInput", "rawLink", "socketless"})


def saved_ui_seed_controls(raw_workflow: Mapping[str, Any], object_info: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    """Read each node's seed and its control from a saved UI workflow, as ComfyUI's frontend wrote them.

    The server declares the control as an option on the seed input
    (``["INT", {"control_after_generate": true}]``), and the frontend saves its value as the
    ``widgets_values`` entry right after the seed. Widgets are counted in the server's input
    order, so the seed is found by position, never by name.
    """
    found: dict[str, dict[str, Any]] = {}
    nodes = raw_workflow.get("nodes")
    for node in nodes if isinstance(nodes, list) else ():
        if not isinstance(node, Mapping) or not isinstance(node.get("widgets_values"), list):
            continue
        info = object_info.get(node.get("type"))
        groups = info.get("input") if isinstance(info, Mapping) else None
        if not isinstance(groups, Mapping):
            continue
        values, position = node["widgets_values"], 0
        for group in ("required", "optional"):
            for field, spec in (groups.get(group) or {}).items():
                kind = spec[0] if isinstance(spec, list) and spec else None
                options = spec[1] if isinstance(spec, list) and len(spec) > 1 and isinstance(spec[1], Mapping) else {}
                if not (isinstance(kind, list) or kind in {"INT", "FLOAT", "STRING", "BOOLEAN", "COMBO"}):
                    continue
                if _NON_WIDGET_KEYS & options.keys():
                    continue
                controlled = options.get("control_after_generate") is True
                if controlled and kind == "INT" and position + 1 < len(values):
                    value, control = values[position], values[position + 1]
                    if type(value) is int and control in _SEED_CONTROLS:
                        found[str(node.get("id"))] = {"field": field, "value": value, "control": control}
                position += 1 + bool(controlled) + bool(options.get("image_upload"))
    return found


# The canonical conversion of one admitted UI workflow. VibeComfy's import is
# deterministic for one (workflow bytes, target schema) pair, and this is the
# stage that compiles a job's graph five times before approval. Keyed on that
# exact identity, a second job on the same workflow reuses the conversion
# instead of converting and compiling the same graph again; changed workflow
# bytes or a changed schema is a different identity, so an earlier job's
# projection is never served. Process-resident and bounded, newest first.
_CONVERTED_UI_LIMIT = 4
_converted_ui_workflows: dict[str, tuple[bytes, bytes, Mapping[str, Any]]] = {}


def _ui_conversion_identity(source_bytes: bytes, schema_digest: str | None, schema_url: str) -> str:
    """Name the exact (workflow, schema) pair one canonical UI conversion answers."""
    from astrid.core.foundation.hash import canonical_json_digest

    return canonical_json_digest({
        "schema": "astrid.vibecomfy.ui-conversion.v1",
        "workflow_source": "sha256:" + hashlib.sha256(source_bytes).hexdigest(),
        "object_info": schema_digest,
        "schema_url": schema_url,
    })


def _remember_ui_conversion(identity: str, members: tuple[bytes, bytes, Mapping[str, Any]]) -> None:
    """Keep one converted projection for this process, newest first, bounded."""
    _converted_ui_workflows.pop(identity, None)
    _converted_ui_workflows[identity] = members
    while len(_converted_ui_workflows) > _CONVERTED_UI_LIMIT:
        _converted_ui_workflows.pop(next(iter(_converted_ui_workflows)))


def _canonicalize_ui_workflow(
    source: Path,
    raw_workflow: Mapping[str, Any],
    scratch: Path,
    *,
    schema_url: str = "",
) -> tuple[Any, str | None, dict[str, dict[str, Any]]]:
    """Convert UI JSON through VibeComfy's canonical import service, reusing one conversion.

    With ``schema_url`` (the run's own ComfyUI), widget values map to input names
    from that server's live node schema. The newer ComfyUI frontend no longer
    lists every widget as a node input, so without it they stay widget_N. The
    schema is read for every job, because it is what names the identity a
    conversion is reused under.
    """
    artifacts = None
    try:
        source_bytes = source.read_bytes()

        schema_provider = None
        schema_digest = None
        seed_controls: dict[str, dict[str, Any]] = {}
        if schema_url:
            from vibecomfy.schema.provider import get_target_schema_provider

            schema_provider = get_target_schema_provider(schema_url, cache_dir=scratch / ".vibecomfy-schema")
            object_info = schema_provider.object_info()
            canonical_object_info = json.dumps(
                object_info, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
            ).encode("utf-8")
            schema_digest = "sha256:" + hashlib.sha256(canonical_object_info).hexdigest()
            # Read from the one schema fetch and returned with this workflow only.
            seed_controls = saved_ui_seed_controls(raw_workflow, object_info)
        identity = _ui_conversion_identity(source_bytes, schema_digest, schema_url)
        converted = _converted_ui_workflows.get(identity)
        if converted is None:
            from vibecomfy.porting.import_service import import_workflow_bytes

            artifacts = import_workflow_bytes(
                source_bytes,
                workflow_id=_ui_workflow_identity(raw_workflow, source_bytes),
                schema_provider=schema_provider,
                infer_inputs=True,
            )
    except ImportError as exc:
        raise ProductionEngineError(
            "VibeComfy canonical UI workflow conversion is unavailable"
        ) from exc
    except OSError as exc:
        raise ProductionEngineError(f"workflow could not be read: {source}") from exc
    except Exception as exc:
        raise ProductionEngineError(
            f"VibeComfy canonical UI workflow conversion failed: {exc}"
        ) from exc

    if converted is None:
        python_bytes = getattr(artifacts, "python_bytes", None)
        companion_bytes = getattr(artifacts, "companion_bytes", None)
        returned_source = getattr(artifacts, "source_bytes", None)
        if (
            not isinstance(python_bytes, bytes)
            or not python_bytes
            or not isinstance(companion_bytes, bytes)
            or not companion_bytes
            or returned_source != source_bytes
        ):
            raise ProductionEngineError(
                "VibeComfy canonical UI workflow conversion returned invalid members"
            )
        # The report is observation, not a second graph authority. Retain it on
        # the run's in-memory workflow for controller readiness and later
        # lookup; do not change the sealed bundle's metadata, provenance or
        # revision.
        report = artifacts.report
        if not isinstance(report, Mapping) or not isinstance(report.get("diagnostics"), list):
            raise ProductionEngineError("VibeComfy import did not report diagnostics")
        converted = (python_bytes, companion_bytes, report)
        _remember_ui_conversion(identity, converted)
    python_bytes, companion_bytes, report = converted
    staging = Path(tempfile.mkdtemp(prefix="canonical-ui-", dir=scratch))
    python_path = staging / "workflow.py"
    python_path.write_bytes(python_bytes)
    python_path.with_suffix(".vibe.json").write_bytes(companion_bytes)
    python_path.with_name("source.json").write_bytes(source_bytes)
    try:
        from vibecomfy.security.provenance import Provenance
        from vibecomfy.workflow_bundle import load_bundle

        bundle = load_bundle(python_path, trust=Provenance.USER_CONFIRMED)
    except Exception as exc:
        raise ProductionEngineError(
            f"VibeComfy canonical UI workflow bundle could not be loaded: {exc}"
        ) from exc
    bundle.workflow._astrid_import_report = report
    return bundle, schema_digest, seed_controls


def load_workflow_path(
    workflow_path: str | Path,
    scratch: str | Path,
    *,
    model_id: str = "vibecomfy",
    template_id: str = "vibecomfy.run",
    comfy_url: str = "",
) -> LoadedWorkflow:
    """Load one canonical workflow and return its effective execution profile.

    ``comfy_url`` (a validated loopback ComfyUI) converts UI JSON against that
    server's live schema; callers that compare execution identities pass the same.
    """
    source = Path(workflow_path).expanduser().resolve(strict=True)
    scratch_path = Path(scratch).expanduser().resolve()
    scratch_path.mkdir(parents=True, exist_ok=True)
    saved_seed_controls = None
    try:
        source_bytes = source.read_bytes()
        raw_workflow = None if source.suffix.lower() == ".py" else json.loads(
            source_bytes.decode("utf-8")
        )
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ProductionEngineError(f"workflow could not be read: {source}") from exc
    if source.suffix.lower() == ".py":
        try:
            from vibecomfy.security.provenance import Provenance
            from vibecomfy.workflow_bundle import load_bundle

            resolved = load_bundle(source, trust=Provenance.USER_CONFIRMED)
        except Exception as exc:
            raise ProductionEngineError(
                f"canonical workflow bundle could not be loaded: {exc}"
            ) from exc
        workflow_conversion_object_info_sha256 = None
    else:
        if not isinstance(raw_workflow, Mapping):
            raise ProductionEngineError("workflow must be a JSON object")
        if isinstance(raw_workflow.get("template_id"), str) and isinstance(
            raw_workflow.get("bindings"), Mapping
        ):
            resolved = _load_workflow(raw_workflow, {}, scratch_path)
            workflow_conversion_object_info_sha256 = None
        else:
            resolved, workflow_conversion_object_info_sha256, saved_seed_controls = _canonicalize_ui_workflow(
                source,
                raw_workflow,
                scratch_path,
                schema_url=comfy_url,
            )
    bundle = _canonical_bundle_value(resolved)
    metadata = getattr(bundle.workflow, "metadata", {})
    if not isinstance(metadata, Mapping):
        metadata = {}
    effective_template_id = str(
        metadata.get("ready_template") or bundle.workflow_identity or template_id
    )
    effective_model_id = str(metadata.get("model_id") or model_id)
    if not effective_template_id.strip():
        raise ProductionEngineError("canonical workflow has no execution identity")
    workflow_identity = str(bundle.workflow_identity)
    workflow_revision = str(bundle.revision_id)
    if not workflow_identity.strip() or not workflow_revision.strip():
        raise ProductionEngineError("canonical workflow bundle identity is incomplete")
    return LoadedWorkflow(
        resolved=bundle,
        model_id=effective_model_id,
        template_id=effective_template_id,
        workflow_identity=workflow_identity,
        workflow_revision=workflow_revision,
        workflow_content_digest=_workflow_content_digest(
            source,
            companion_required=(bundle.ui_sidecar is not None) if source.suffix.lower() == ".py" else None,
        ),
        workflow_conversion_object_info_sha256=workflow_conversion_object_info_sha256,
        saved_seed_controls=saved_seed_controls,
    )


def execution_identity_digest(
    model_id: str,
    template_id: str,
    *,
    model_digest: str | None = None,
    workflow_identity: str | None = None,
    workflow_revision: str | None = None,
    workflow_content_digest: str | None = None,
) -> str:
    """Return the shared host/child identity for one canonical execution."""
    return hashlib.sha256(
        json.dumps(
            {
                "model_id": model_id,
                "template_id": template_id,
                "model_digest": model_digest,
                "workflow_identity": workflow_identity,
                "workflow_revision": workflow_revision,
                "workflow_content_digest": workflow_content_digest,
            },
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode()
    ).hexdigest()


def loaded_workflow_execution_identity(
    loaded: LoadedWorkflow,
    hc03_profile: Any = None,
) -> str:
    """Derive the exact host/child identity from one canonical loader result."""
    model_digest = None
    if isinstance(hc03_profile, Mapping):
        facts = hc03_profile.get("verified_facts")
        exact = facts.get("exact") if isinstance(facts, Mapping) else None
        model_digest = exact.get("model_digest") if isinstance(exact, Mapping) else None
    return execution_identity_digest(
        loaded.model_id,
        loaded.template_id,
        model_digest=model_digest,
        workflow_identity=loaded.workflow_identity,
        workflow_revision=loaded.workflow_revision,
        workflow_content_digest=loaded.workflow_content_digest,
    )


def loaded_workflow_session_requirements(loaded: LoadedWorkflow) -> dict[str, Any]:
    """Extract resident-engine requirements from the admitted canonical bundle.

    This deliberately excludes prompts, seeds, and workflow graph identity.
    It includes model/auxiliary asset declarations and loader/runtime settings
    that can change what remains resident in the engine.
    """
    workflow = getattr(loaded.resolved, "workflow", None)
    metadata = getattr(workflow, "metadata", {})
    if not isinstance(metadata, Mapping):
        metadata = {}
    requirements = getattr(workflow, "requirements", None)
    if requirements is not None:
        to_dict = getattr(requirements, "to_dict", None)
        if callable(to_dict):
            requirements = to_dict()
        elif isinstance(requirements, Mapping):
            requirements = dict(requirements)
        else:
            requirements = repr(requirements)
    else:
        requirements = metadata.get("requirements", {})
    resident_keys = (
        "model_assets",
        "comfy_configuration",
        "loader",
        "loader_settings",
        "model_set",
        "auxiliary_models",
    )
    resident_metadata = {
        key: metadata[key]
        for key in resident_keys
        if key in metadata
    }
    return {
        "model_id": loaded.model_id,
        "requirements": requirements,
        "resident_metadata": resident_metadata,
    }


def session_identity_digest(
    model_id: str,
    *,
    model_digest: str | None = None,
    required_identity: Mapping[str, object] | None = None,
) -> str:
    """Return the stable engine/session identity for resident model state.

    Workflow/template and invocation fields intentionally do not participate
    here.  They remain part of ``loaded_workflow_execution_identity`` so the
    child still verifies the exact invocation, while the host can retain one
    compatible VibeComfy session across workflow changes.
    """
    if not isinstance(model_id, str) or not model_id.strip():
        raise ProductionEngineError("session model_id must be a non-empty string")
    if model_digest is not None and (
        not isinstance(model_digest, str) or not model_digest.strip()
    ):
        raise ProductionEngineError("session model_digest must be a non-empty string")
    identity = None
    if required_identity is not None:
        if not isinstance(required_identity, Mapping):
            raise ProductionEngineError("session required_identity must be an object")
        identity = {}
        for key, value in required_identity.items():
            if not isinstance(key, str) or not key.strip():
                raise ProductionEngineError("session required_identity has an invalid key")
            if value == "":
                raise ProductionEngineError(
                    f"session required_identity field {key!r} is incomplete"
                )
            try:
                json.dumps(value, sort_keys=True, separators=(",", ":"))
            except (TypeError, ValueError) as exc:
                raise ProductionEngineError(
                    f"session required_identity field {key!r} is not canonical JSON"
                ) from exc
            identity[key] = value
    return hashlib.sha256(
        json.dumps(
            {
                "schema": "astrid.vibecomfy.session-identity.v1",
                "model_id": model_id.strip(),
                "model_digest": model_digest,
                "required_identity": identity,
            },
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode()
    ).hexdigest()


def _profile_id(value: Any) -> str:
    if not isinstance(value, Mapping):
        raise ProductionEngineError("production engine request lacks an execution profile")
    profile_id = value.get("name")
    if not isinstance(profile_id, str) or profile_id not in _PROFILE_CONFIGS:
        raise ProductionEngineError("production engine request has an unsupported execution profile")
    if dict(value) != _PROFILE_CONFIGS[profile_id]:
        raise ProductionEngineError("production engine profile identity does not match local semantics")
    return profile_id


def _canonical_bundle(
    resolved: Any,
    *,
    run_inputs: Mapping[str, Any] | None = None,
) -> tuple[Any, Any]:
    """Return the approved projection and canonical bundle for one run.

    Runtime inputs belong in the detached approval record.  They must never be
    written into ``bundle.workflow`` after the bundle revision has been
    established: doing so makes the revision fence reject an otherwise valid
    invocation.
    """
    bundle = _canonical_bundle_value(resolved)
    if run_inputs is None:
        return bundle.compile(), bundle
    if not isinstance(run_inputs, Mapping):
        raise ProductionEngineError("workflow run inputs must be an object")
    return bundle.compile(run_inputs=dict(run_inputs)), bundle


def _validate_workflow_input_bindings(
    resolved: Any,
    bindings: Mapping[str, Any] | None,
) -> dict[str, Any] | None:
    """Validate task-owned public inputs without changing the sealed bundle."""
    if bindings is None:
        return None
    if not isinstance(bindings, Mapping):
        raise ProductionEngineError("workflow input bindings must be an object")
    bundle = _canonical_bundle_value(resolved)
    workflow = getattr(bundle, "workflow", None)
    public_inputs = getattr(workflow, "inputs", None)
    if not isinstance(public_inputs, Mapping):
        raise ProductionEngineError("canonical workflow has no public input map")
    validated: dict[str, Any] = {}
    for name, value in bindings.items():
        if not isinstance(name, str) or not name.strip():
            raise ProductionEngineError("workflow run input names must be non-empty strings")
        if name not in public_inputs:
            raise ProductionEngineError(
                f"workflow run input {name!r} is not a declared public input; "
                f"valid inputs: {', '.join(sorted(public_inputs)) or '(none)'}"
            )
        input_type = str(getattr(public_inputs[name], "type", "") or "").upper()
        media = str(getattr(public_inputs[name], "media_semantics", "") or "").lower()
        if media in {"image", "video", "audio", "mask"}:
            if not isinstance(value, str) or not value.strip() or Path(value).name != value:
                raise ProductionEngineError(
                    f"workflow media input {name!r} must be a non-empty basename"
                )
        elif input_type in {"INT", "INTEGER"}:
            if type(value) is not int:
                raise ProductionEngineError(f"workflow input {name!r} must be an integer")
        elif input_type in {"FLOAT", "NUMBER"}:
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ProductionEngineError(f"workflow input {name!r} must be numeric")
        elif input_type in {"BOOLEAN", "BOOL"}:
            if type(value) is not bool:
                raise ProductionEngineError(f"workflow input {name!r} must be a boolean")
        elif not isinstance(value, (str, int, float, bool)) or isinstance(value, bool) and input_type not in {"BOOLEAN", "BOOL"}:
            raise ProductionEngineError(
                f"workflow input {name!r} must be a JSON scalar"
            )
        validated[name] = value
    return validated


def _workflow_comfy_configuration(bundle: Any) -> dict[str, Any]:
    metadata = getattr(bundle.workflow, "metadata", {})
    configured = metadata.get("comfy_configuration", {})
    if not isinstance(configured, Mapping):
        raise ProductionEngineError("workflow comfy_configuration must be an object")
    host_owned_keys = {
        "base_directory",
        "extra_model_paths_config",
        "runtime_root",
        "cwd",
        "port",
        "server_url",
        "endpoint",
        "output_directory",
        "input_directory",
        "temp_directory",
        "server_log_path",
        "models_root",
        "model_root",
        "warm_policy",
        "download",
        "download_models",
        "ensure_models",
        "install_nodes",
        "custom_nodes",
        "custom_nodes_path",
        "quiet_schema_degradation",
        "schema_warn_only",
    }
    overridden = sorted(set(configured).intersection(host_owned_keys))
    if overridden:
        raise ProductionEngineError(
            "workflow comfy_configuration attempts to override host-owned keys: "
            + ", ".join(overridden)
        )
    return dict(configured)


def _result_from_runtime_result(
    result: Any,
    outputs: tuple[Path, ...],
) -> ProductionRunResult:
    raw_path = getattr(result, "managed_generation_result_path", None)
    result_path = Path(raw_path).expanduser().resolve() if raw_path else None
    payload: dict[str, Any] | None = None
    if result_path is not None:
        if not result_path.is_file():
            raise ProductionEngineError(
                f"VibeComfy declared a managed-generation result that is missing: {result_path}"
            )
        try:
            decoded = json.loads(result_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ProductionEngineError(
                f"VibeComfy managed-generation result is unreadable: {result_path}"
            ) from exc
        if not isinstance(decoded, dict):
            raise ProductionEngineError("VibeComfy managed-generation result must be an object")
        payload = decoded
    return ProductionRunResult(
        outputs=outputs,
        managed_generation_result_path=result_path,
        managed_generation_result=payload,
        producer_run_id=(str(payload["producer_run_id"]) if payload and payload.get("producer_run_id") else None),
        attempt_id=(str(payload["attempt_id"]) if payload and payload.get("attempt_id") else None),
    )


def _run_profile_result(
    resolved: Any,
    profile_id: str,
    hc03_profile: Any,
    *,
    model_id: str,
    template_id: str,
    task_identity: str,
    destination: Path,
    attempt_identity: str | None = None,
    run_inputs: Mapping[str, Any] | None = None,
    comfy_url: str = "",
    comfy_output_dir: str = "",
    workflow_conversion_object_info_sha256: str | None = None,
    endpoint_transport: Any = None,
) -> ProductionRunResult:
    if endpoint_transport is not None:
        raise ProductionEngineError("endpoint_transport was removed with the checkout route")
    if comfy_url and profile_id != "local_server":
        raise ProductionEngineError("comfy_url requires the local_server profile")
    from astrid.core.generation.engine_readiness import current_comfy_provenance

    record_execution_step("_run_profile_result")
    provenance = current_comfy_provenance()
    if provenance is not None:
        provenance.workflow(resolved)
    if profile_id == "local_server":
        if hc03_profile is not None:
            raise ProductionEngineError("local_server cannot use a readiness profile")
        from astrid.packs.vibecomfy.local_server_engine import run_local_server

        record_execution_step("run_local_server")
        return run_local_server(
            resolved, destination, comfy_url=comfy_url, comfy_output_dir=comfy_output_dir,
            task_identity=task_identity, attempt_identity=attempt_identity, run_inputs=run_inputs,
            workflow_conversion_object_info_sha256=workflow_conversion_object_info_sha256,
        )
    raise ProductionEngineError(f"unsupported production profile {profile_id!r}; only local_server runs")


def _run_profile(
    resolved: Any,
    profile_id: str,
    hc03_profile: Any,
    *,
    model_id: str,
    template_id: str,
    task_identity: str,
    destination: Path,
    attempt_identity: str | None = None,
    run_inputs: Mapping[str, Any] | None = None,
    comfy_url: str = "",
    comfy_output_dir: str = "",
    workflow_conversion_object_info_sha256: str | None = None,
    endpoint_transport: Any = None,
) -> tuple[Path, ...]:
    """Compatibility projection for callers that only need output paths."""
    global _LAST_PRODUCTION_RESULT
    from astrid.core.generation.availability import require_bundled_execution_available
    require_bundled_execution_available(resolved)
    local_kwargs: dict[str, Any] = {}
    if endpoint_transport is not None:
        local_kwargs["endpoint_transport"] = endpoint_transport
    if comfy_url:
        local_kwargs["comfy_url"] = comfy_url
    if comfy_output_dir:
        local_kwargs["comfy_output_dir"] = comfy_output_dir
    if workflow_conversion_object_info_sha256 is not None:
        local_kwargs["workflow_conversion_object_info_sha256"] = (
            workflow_conversion_object_info_sha256
        )
    _LAST_PRODUCTION_RESULT = _run_profile_result(
        resolved,
        profile_id,
        hc03_profile,
        model_id=model_id,
        template_id=template_id,
        task_identity=task_identity,
        destination=destination,
        attempt_identity=attempt_identity,
        run_inputs=run_inputs,
        **local_kwargs,
    )
    return _LAST_PRODUCTION_RESULT.outputs


def run_workflow_path(
    workflow_path: str | Path,
    destination: str | Path,
    *,
    task_identity: str,
    profile_id: str = "local_server",
    model_id: str = "vibecomfy",
    template_id: str = "vibecomfy.run",
    hc03_profile: Any = None,
    expected_execution_identity: str | None = None,
    attempt_identity: str | None = None,
    workflow_input_bindings: Mapping[str, Any] | None = None,
    comfy_url: str = "",
    comfy_output_dir: str = "",
    endpoint_transport: Any = None,
) -> tuple[Path, ...]:
    """Run a file workflow through the reviewed production-engine path.

    The registered ``vibecomfy.run`` executor uses this adapter instead of
    importing VibeComfy's low-level runner directly.  Checkout-server callers
    must supply the host-issued VibeComfy readiness profile; the implicit profile is local_server,
    which needs a comfy_url.
    """
    if not isinstance(task_identity, str) or not task_identity.strip():
        raise ProductionEngineError("production engine task_identity is required")
    record_execution_step("run_workflow_result_path")
    if endpoint_transport is not None:
        raise ProductionEngineError("endpoint_transport was removed with the checkout route")
    destination_path = Path(destination).expanduser().resolve()
    destination_path.mkdir(parents=True, exist_ok=True)
    loaded = load_workflow_path(
        workflow_path,
        destination_path,
        model_id=model_id,
        template_id=template_id,
        comfy_url=comfy_url,
    )
    if expected_execution_identity is not None:
        actual_identity = loaded_workflow_execution_identity(loaded, hc03_profile)
        if actual_identity != expected_execution_identity:
            raise ProductionEngineError("workflow execution identity changed before launch")
    resolved = loaded.resolved
    if profile_id == "local_server":
        from astrid.packs.vibecomfy.local_server_engine import local_server_bundle

        resolved = local_server_bundle(resolved, destination_path,
                                       allow_empty_image="image" in (workflow_input_bindings or {}))
    run_inputs = _validate_workflow_input_bindings(resolved, workflow_input_bindings)
    if profile_id == "local_server":
        bundle = _canonical_bundle_value(resolved)
        from astrid.core.generation.entries import prepare_execution_bindings
        run_inputs = prepare_execution_bindings(
            bundle.workflow, run_inputs,
            saved_seed_controls=loaded.saved_seed_controls if _is_saved_ui_workflow(workflow_path) else None)
    global _LAST_PRODUCTION_RESULT
    _LAST_PRODUCTION_RESULT = None
    profile_kwargs: dict[str, Any] = {}
    if endpoint_transport is not None:
        profile_kwargs["endpoint_transport"] = endpoint_transport
    if attempt_identity is not None:
        profile_kwargs["attempt_identity"] = attempt_identity
    if comfy_url:
        profile_kwargs["comfy_url"] = comfy_url
    if comfy_output_dir:
        profile_kwargs["comfy_output_dir"] = comfy_output_dir
    if loaded.workflow_conversion_object_info_sha256 is not None:
        profile_kwargs["workflow_conversion_object_info_sha256"] = (
            loaded.workflow_conversion_object_info_sha256
        )
    outputs = _run_profile(
        resolved,
        profile_id,
        hc03_profile,
        model_id=loaded.model_id,
        template_id=loaded.template_id,
        task_identity=task_identity,
        destination=destination_path,
        **profile_kwargs,
        run_inputs=run_inputs,
    )
    return outputs


def run_workflow_result_path(
    workflow_path: str | Path,
    destination: str | Path,
    *,
    task_identity: str,
    profile_id: str = "local_server",
    model_id: str = "vibecomfy",
    template_id: str = "vibecomfy.run",
    hc03_profile: Any = None,
    expected_execution_identity: str | None = None,
    attempt_identity: str | None = None,
    workflow_input_bindings: Mapping[str, Any] | None = None,
    comfy_url: str = "",
    comfy_output_dir: str = "",
    endpoint_transport: Any = None,
) -> ProductionRunResult:
    """Run a workflow while retaining the producer result envelope.

    This projects the existing path API so callers and test doubles that still
    replace ``run_workflow_path`` continue to work.
    """
    global _LAST_PRODUCTION_RESULT
    _LAST_PRODUCTION_RESULT = None
    kwargs: dict[str, Any] = {
        "task_identity": task_identity,
        "profile_id": profile_id,
        "hc03_profile": hc03_profile,
        "expected_execution_identity": expected_execution_identity,
    }
    if endpoint_transport is not None:
        kwargs["endpoint_transport"] = endpoint_transport
    if model_id != "vibecomfy":
        kwargs["model_id"] = model_id
    if template_id != "vibecomfy.run":
        kwargs["template_id"] = template_id
    if attempt_identity is not None:
        kwargs["attempt_identity"] = attempt_identity
    if workflow_input_bindings is not None:
        kwargs["workflow_input_bindings"] = workflow_input_bindings
    if comfy_url:
        kwargs["comfy_url"] = comfy_url
    if comfy_output_dir:
        kwargs["comfy_output_dir"] = comfy_output_dir
    outputs = run_workflow_path(
        workflow_path,
        destination,
        **kwargs,
    )
    if _LAST_PRODUCTION_RESULT is not None:
        return _LAST_PRODUCTION_RESULT
    return ProductionRunResult(outputs=tuple(Path(path) for path in outputs))


def execute(request_path: str | Path, out: str | Path, result_path: str | Path) -> None:
    request = json.loads(Path(request_path).read_text(encoding="utf-8"))
    if request.get("schema_version") != "astrid.vibecomfy.production-engine.v3":
        raise ProductionEngineError("unknown production engine request schema")
    workflow = request.get("workflow")
    references = request.get("references")
    profile_id = _profile_id(request.get("profile"))
    capability_id = request.get("capability_id")
    model_id = request.get("model_id")
    template_id = request.get("template_id")
    task_identity = request.get("task_identity")
    if not isinstance(workflow, Mapping) or not isinstance(references, Mapping):
        raise ProductionEngineError("production engine request lacks workflow/references")
    if any(
        not isinstance(value, str) or not value.strip()
        for value in (capability_id, model_id, template_id, task_identity)
    ):
        raise ProductionEngineError("production engine request lacks typed execution identity")
    destination = Path(out).resolve()
    destination.mkdir(parents=True, exist_ok=True)
    resolved = _load_workflow(workflow, references, destination)

    raw_outputs = _run_profile(
        resolved,
        profile_id,
        request.get("hc03_profile"),
        model_id=model_id,
        template_id=template_id,
        task_identity=task_identity,
        destination=destination,
        run_inputs=request.get("run_inputs"),
    )
    outputs: list[str] = []
    for index, raw in enumerate(raw_outputs):
        candidate = Path(raw)
        source = candidate.resolve(strict=True)
        suffix = source.suffix or ".bin"
        target = destination / f"engine-output-{index:04d}{suffix}"
        if source != target:
            shutil.copyfile(source, target)
        outputs.append(str(target))
    Path(result_path).write_text(
        json.dumps({"outputs": outputs}, sort_keys=True, separators=(",", ":")),
        encoding="utf-8",
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--request", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--result", required=True)
    args = parser.parse_args(argv)
    execute(args.request, args.out, args.result)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

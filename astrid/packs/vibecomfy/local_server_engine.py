"""`local_server` profile: run a workflow on the user's already-running ComfyUI.

Split from production_engine so the attach-only path (live preflight, private
save prefixes, image upload, owned-prompt cleanup) reads as one unit.
"""

from __future__ import annotations

import dataclasses
import json
import logging
import os
import stat
import sys
import uuid
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from astrid.core.generation.producer_result import public_alignment_evidence
from astrid.core.generation.vibecomfy_runtime_root import vibecomfy_runtime_root
from astrid.packs.vibecomfy.job_state import install_stop_handlers, pin_environment
from astrid.packs.vibecomfy.production_engine import (
    ProductionEngineError,
    ProductionRunResult,
    _canonical_bundle_value,
    _result_from_runtime_result,
    _workflow_comfy_configuration,
)

_LOCAL_PROMPT_TIMEOUT_SEC = 3300  # leave containment time below the host's 3600s deadline


class _UploadedMediaSchema:
    """Live schema view whose managed media file pickers accept uploaded names.

    A managed image, mask, video or audio value is a staged basename, then an uploaded
    ``astrid/<task>/<name>`` reference; neither can appear in the picker's
    choices read before the upload. Everything else is delegated unchanged, and only
    the classes and fields that managed media public inputs name are exempt.
    """

    def __init__(self, provider: Any, targets: set[tuple[str, str]]) -> None:
        self._provider = provider
        self._targets = targets

    def __getattr__(self, name: str) -> Any:
        return getattr(self._provider, name)

    def get_schema(self, class_type: str) -> Any:
        schema = self._provider.get_schema(class_type)
        fields = {field for kind, field in self._targets if kind == class_type}
        if schema is None or not fields.intersection(schema.inputs):
            return schema
        inputs = dict(schema.inputs)
        for field in fields.intersection(inputs):
            inputs[field] = dataclasses.replace(inputs[field], choices=None, unresolved_choices=True)
        return dataclasses.replace(schema, inputs=inputs)


def _uploaded_media_targets(bundle: Any, run_inputs: Mapping[str, Any] | None) -> set[tuple[str, str]]:
    targets: set[tuple[str, str]] = set()
    for name in run_inputs or {}:
        spec = bundle.workflow.inputs.get(name)
        media = str(getattr(spec, "media_semantics", "") or "").lower()
        node = bundle.workflow.nodes.get(str(getattr(spec, "node_id", ""))) if spec is not None else None
        if media in {"image", "mask", "video", "audio"} and node is not None:
            targets.add((node.class_type, str(spec.field)))
    return targets


def _live_preflight(bundle: Any, run_inputs: Mapping[str, Any] | None, url: str, destination: Path, *,
                    client: Any = None, target_custody: Any = None, prepared_models: Any = None,
                    submit_first: bool = False, lane: Any = None, key: Any = None) -> Any:
    """Read the live schema for this workflow, without preparing or installing dependencies.

    This is the workflow-scoped check: the server is asked only for this
    workflow's node classes, whose picker choices ComfyUI regenerates from the
    folders they load, so an added or removed model is seen without listing the
    installation. The answer is reused for the job's own reconciliation; a first
    job, a job after Astrid installed or downloaded, and any later job ask the
    engine again. Dry run, readiness, listings and download planning keep the
    full `/object_info` check.

    ``submit_first`` is the attested-engine lane (D9): the read still happens,
    because the prompt is compiled against it, but a picker choice or an input
    shape it disagrees with is not a refusal — ComfyUI's own validation is the
    authority on what this graph needs, and the refusal comes back through its
    answer in exactly these words (see ``_submit_refusal``). A node class the
    engine does not have still refuses here: without that class's schema the
    prompt cannot be expressed at all, and ComfyUI never runs a class it lacks.
    """
    from vibecomfy.schema.validate import (
        _choice_scope,
        validate_api_against_schema,
        validate_api_link_shapes,
    )

    from astrid.core.generation.backends.comfy_schema import TargetSchemaProvider, WorkflowSchemaCapture
    from astrid.core.generation.backends.comfy_target import ComfyTarget, ComfyTargetClient

    client = client if client is not None else ComfyTargetClient(ComfyTarget(url, "attached"))
    targets = _uploaded_media_targets(bundle, run_inputs)

    class UploadedTargetSchema(TargetSchemaProvider):
        def get_schema(self, class_type: str) -> Any:
            schema = super().get_schema(class_type)
            fields = {field for kind, field in targets if kind == class_type}
            if schema is None or not fields.intersection(schema.inputs):
                return schema
            inputs = dict(schema.inputs)
            for field in fields.intersection(inputs):
                inputs[field] = dataclasses.replace(inputs[field], choices=None, unresolved_choices=True)
            return dataclasses.replace(schema, inputs=inputs)

    scoped_read = WorkflowSchemaCapture(client, bundle.workflow)

    def read_scoped_object_info():
        observed = scoped_read()
        if not isinstance(observed, Mapping):
            raise ProductionEngineError('ComfyUI object_info is not an object')
        for node in bundle.workflow.runtime_nodes().values():
            if node.class_type not in observed:
                continue  # The missing-node report below owns this case.
            row = observed[node.class_type]
            inputs = row.get('input', row.get('inputs')) if isinstance(row, Mapping) else None
            outputs = row.get('output', row.get('outputs')) if isinstance(row, Mapping) else None
            if (not isinstance(inputs, Mapping) or not isinstance(outputs, list)
                    or any(group in inputs and not isinstance(inputs[group], Mapping)
                           for group in ('required', 'optional'))):
                raise ProductionEngineError(f'invalid live schema for {node.class_type}')
        if target_custody is not None:
            from astrid.core.generation.target_inventory import trust_declared_loader_choices
            return trust_declared_loader_choices(observed, bundle.workflow)
        return observed

    def read_object_info():
        # Plan 55 LS-15: a warm job on a key the retained session already holds
        # reuses the node list the first job read; a per-job process has no lane
        # and reads the schema afresh.
        if lane is not None and key is not None:
            return lane.surface_for(key, read_scoped_object_info)
        return read_scoped_object_info()

    custody = {}
    if prepared_models is not None:
        custody = {"auxiliary_model_custody": "target", "target_model_assets": list(prepared_models)}
    if target_custody is not None:
        # Explicitly trusted declarations; approval skips local byte checks, without asserting verification.
        custody = {"auxiliary_model_custody": "target", "target_model_assets": list(target_custody)}
    provider = UploadedTargetSchema.from_object_info(
        read_object_info(), server_url=url, model_availability="target",
        refresh_object_info=read_object_info, **custody,
    )
    if target_custody is not None:
        provider.trust_model_assets(target_custody)
    # Force a fresh read, including an empty registry (which VibeComfy's
    # general validator treats as an unavailable, skippable schema).
    provider.object_info()
    missing_nodes = sorted({
        node.class_type for node in bundle.workflow.runtime_nodes().values()
        if provider.get_schema(node.class_type) is None
    })
    # The pinned projection compiler consults per-node socket schemas even
    # when bundle approval receives an explicit provider. Capture the selected
    # target's schemas as transient metadata; graph values/revision stay sealed.
    # Missing classes must fail here, before ambient/on-demand authoring lookup.
    _capture_live_schemas(bundle, provider)
    api = {} if missing_nodes else bundle.workflow.compile("api", run_inputs=dict(run_inputs or {}))
    # A blank LoadImage may be an unused workflow placeholder. Refuse it when
    # it actually feeds an output, before sending the prompt to ComfyUI.
    observed = provider.object_info()
    pending = {str(output.node_id) for output in bundle.workflow.outputs}
    pending.update(node_id for node_id, node in api.items()
                   if observed.get(node.get("class_type"), {}).get("output_node"))
    if api and (not pending or any(node_id not in api for node_id in pending)):
        raise ProductionEngineError("ComfyUI workflow output roots could not be established")
    reached = set()
    while pending:
        node_id = pending.pop()
        if node_id in reached or node_id not in api:
            continue
        reached.add(node_id)
        node = api[node_id]
        if node.get("class_type") == "LoadImage" and not str(node.get("inputs", {}).get("image") or "").strip():
            raise ProductionEngineError("ComfyUI workflow has a connected LoadImage without an image binding")
        for value in node.get("inputs", {}).values():
            if (isinstance(value, list) and len(value) == 2 and isinstance(value[0], str)
                    and isinstance(value[1], int)):
                pending.add(value[0])
    issues = [*validate_api_against_schema(api, provider), *validate_api_link_shapes(api, provider)] if api else []
    missing_models: list[str] = []
    for node_id, node in api.items():
        schema = provider.get_schema(node["class_type"])
        if schema is None:
            continue
        for name, value in node.get("inputs", {}).items():
            spec = schema.inputs.get(name)
            if (spec is not None and spec.choices is not None
                    and isinstance(value, str) and value not in spec.choices
                    and _choice_scope(node["class_type"], name, value) == "environment_asset"):
                missing_models.append(f"{value} ({node['class_type']}.{name}, node {node_id})")
    if missing_nodes or (missing_models and not submit_first):
        # A class the engine does not have still refuses here, on either lane:
        # without its schema the prompt cannot be expressed, and ComfyUI never
        # runs a class it lacks, so this reads in the preflight's own words.
        raise _gap_refusal(bundle.workflow, url, destination,
                           nodes=missing_nodes, models=missing_models)
    if submit_first:
        return provider
    errors = [issue.message for issue in issues if issue.severity == "error"]
    if errors:
        raise ProductionEngineError("ComfyUI workflow preflight failed: " + "; ".join(errors))
    return provider


def _approve_live(bundle: Any, bindings: dict[str, Any], provider: Any) -> Any:
    """Approve canonically against the selected target's exact model choices."""
    bundle.require_canonical_authority("attached target execution")
    _capture_live_schemas(bundle, provider)
    try:
        return bundle.compile(run_inputs=bindings, schema_provider=provider)
    except Exception as exc:
        if (getattr(provider, "auxiliary_model_custody", "local") == "target"
                and "target" in str(exc) and "auxiliary model" in str(exc)):
            raise ProductionEngineError(f"ComfyUI at {provider.server_url}: {exc}") from exc
        raise


def _capture_live_schemas(bundle: Any, provider: Any) -> None:
    for node in bundle.workflow.nodes.values():
        schema = provider.get_schema(node.class_type)
        if schema is not None:
            node.metadata['schema'] = schema


def run_scoped_overrides(workflow: Any, attempt_id: str, *, empty_prefix_nodes: frozenset[str] = frozenset()) -> Any:
    """Clone the built graph and namespace only its declared output prefixes for this attempt.

    This is the sole run-scoped graph transform shared by every local-server placement.
    Its attempt identity is assigned by the host, never generated during submission.
    """
    from astrid.core.generation.backends.vibecomfy_local_server import validate_identity

    validate_identity(attempt_id)
    workflow = workflow.clone()
    for output in workflow.outputs:
        node = workflow.nodes[output.node_id]
        prefix = node.inputs.get("filename_prefix", node.widgets.get("filename_prefix"))
        if isinstance(prefix, str) and (prefix or str(output.node_id) in empty_prefix_nodes):
            fields = node.inputs if "filename_prefix" in node.inputs else node.widgets
            scoped_prefix = f"{prefix}_astrid_{attempt_id}"
            fields["filename_prefix"] = scoped_prefix
            # Compilation reapplies public input values to the execution graph.
            for name, spec in getattr(workflow, "inputs", {}).items():
                if str(spec.node_id) == str(output.node_id) and spec.field == "filename_prefix":
                    workflow.set_input(name, scoped_prefix)
    return workflow


def local_server_bundle(resolved: Any, destination: Path, *, output_identity: str | None = None,
                        allow_empty_image: bool = False, run_inputs: Mapping[str, Any] | None = None) -> Any:
    """Derive attempt-owned image bindings and fresh output filenames.

    A seedless graph can otherwise reuse SaveImage's cached result from an
    earlier task. Keep the user's prefix, adding an attempt namespace in a
    private canonical revision; the saved workflow remains unchanged.
    Without an output identity, prepare only image bindings before preflight.
    """
    from vibecomfy.security.provenance import Provenance
    from vibecomfy.workflow_bundle import emit_bundle_with_candidate, load_bundle

    from astrid.core.generation.backends.vibecomfy_local_server import validate_identity

    if output_identity is not None:
        validate_identity(output_identity)
    bundle = _canonical_bundle_value(resolved)
    workflow = bundle.workflow.clone()
    changed = False
    if "image" not in workflow.inputs:
        nodes = [node for node in workflow.nodes.values() if node.class_type == "LoadImage"]
        if nodes:
            node = nodes[0]
            value = node.inputs.get("image", node.widgets.get("image"))
            if (isinstance(value, str) and (value.strip() or allow_empty_image) and not any(
                    spec.node_id == node.id and spec.field == "image"
                    for spec in workflow.inputs.values())):
                input_types = dict(zip(node.native_input_names or (), node.native_input_types or ()))
                workflow.register_input(
                    "image", node.id, "image", value,
                    type=input_types.get("image", "STRING"), media_semantics="image",
                )
                changed = True
    if output_identity is not None:
        output_ids = {str(output.node_id) for output in workflow.outputs}
        empty_prefix_nodes = set()
        for name, value in (run_inputs or {}).items():
            spec = workflow.inputs.get(name)
            if spec is not None and str(spec.node_id) in output_ids and spec.field == "filename_prefix":
                node = workflow.nodes[str(spec.node_id)]
                fields = node.inputs if "filename_prefix" in node.inputs else node.widgets
                fields["filename_prefix"] = value
                workflow.set_input(name, value)
                changed = True
                if value == "":
                    empty_prefix_nodes.add(str(spec.node_id))
        changed = changed or any(isinstance(workflow.nodes[output.node_id].inputs.get(
            "filename_prefix", workflow.nodes[output.node_id].widgets.get("filename_prefix")), str)
            and workflow.nodes[output.node_id].inputs.get(
                "filename_prefix", workflow.nodes[output.node_id].widgets.get("filename_prefix"))
            for output in workflow.outputs)
        workflow = run_scoped_overrides(workflow, output_identity, empty_prefix_nodes=frozenset(empty_prefix_nodes))
    if not changed:
        return bundle
    root = destination / "local-server-workflow"
    root.mkdir(parents=True, exist_ok=True)
    source = bundle.python_path.with_name("source.json") if bundle.python_path else None
    from vibecomfy.workflow_bundle import WorkflowBundleError

    # A full path: a bare name is published relative to the process cwd.
    extra_members = {root / "source.json": source.read_bytes()} if source and source.is_file() else None
    derived = None
    # The ready-template renderer rebuilds ``requirements`` from the workflow and drops the pinned
    # ``runtime`` block of a materialized template (the H3 graph carries one), so the publish check
    # refuses the pair; the scratchpad renderer keeps it.  Publication verifies the semantic digest
    # either way, so whichever renderer round-trips the graph exactly is the one that is used.
    for source_format in ("ready_template", "scratchpad"):
        try:
            derived = emit_bundle_with_candidate(
                workflow, root / "workflow.py", Provenance.USER_CONFIRMED, bundle.ui_sidecar,
                parent_revision=bundle.revision_id, operation="authored",
                parent_evidence={"revision_id": bundle.revision_id, "workflow_identity": bundle.workflow_identity},
                source_format=source_format, extra_members=extra_members,
            )
            break
        except WorkflowBundleError:
            if source_format == "scratchpad":
                raise
    assert derived is not None  # the scratchpad branch raises if no candidate was emitted
    return load_bundle(derived.python_path, trust=Provenance.USER_CONFIRMED)


def _staged_digest(destination: Path, name: str) -> str | None:
    """Digest recorded by managed-asset staging for one engine-input file."""
    path = destination / "engine-input" / ".managed-asset-digests.json"
    if path.is_symlink() or not path.is_file():
        return None
    try:
        digests = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    value = digests.get(name) if isinstance(digests, dict) else None
    return value if isinstance(value, str) else None


def _trust_from_environment(bundle: Any) -> tuple[dict[str, Any], ...] | None:
    """``--align trust`` on an attached ComfyUI: the workflow's declared rows; otherwise none."""
    from astrid.core.generation import target_inventory

    child_trust = os.environ.pop(target_inventory.TRUST_ENV, None) == "trust"
    pod_align = target_inventory.POD_ALIGN.get()
    if not (child_trust if pod_align is None else pod_align == "trust"):
        return None
    return target_inventory.declared_rows(bundle.workflow)


def _inside_custody(resolved: Path, destination: Path) -> bool:
    # The runtime folder is inside destination, except on Windows where it is short and beside it.
    return (resolved.is_relative_to(destination.resolve(strict=True))
            or resolved.is_relative_to(Path(vibecomfy_runtime_root(destination)).resolve()))


def _custody_file(path: Path, destination: Path, label: str) -> Path:
    """Check the native file and all ancestors before reading or replacing it."""
    if (path.is_symlink() or not path.is_file()
            or not _inside_custody(path.resolve(strict=True), destination)
            or any(part.is_symlink() for part in path.parents)
            or not stat.S_ISREG(path.lstat().st_mode)):
        raise ProductionEngineError(f"local_server {label} escaped attempt custody")
    return path


def _project_native_attempt(path: Path, destination: Path, *, alignment: Any, prepared: Any = None) -> None:
    from astrid.core.foundation.atomic_io import write_json_atomic

    _custody_file(path, destination, "native attempt")
    attempt = json.loads(path.read_text(encoding="utf-8"))
    alignment = public_alignment_evidence(alignment)
    attempt["alignment"] = alignment
    if prepared is not None:
        # Placement and preparation belong to Astrid. Native target/adapter
        # remain the external HTTP transport that actually executed this run.
        attempt["placement"] = "managed"
        attempt["managed_engine_preparation"] = prepared
        embedded = attempt.get("managed_generation_result", {}).get("evidence", {}).get("producer", {}).get("attempt", {}).get("record")
        if isinstance(embedded, dict):
            embedded.update(placement="managed", alignment=alignment, managed_engine_preparation=prepared)
    _custody_file(path, destination, "native attempt")
    write_json_atomic(path, attempt)


def _managed_result_reason(result: Any) -> str | None:
    """The reason a run gives for carrying no managed result file, if it gives one."""
    managed = getattr(result, "managed_generation_result", None)
    if managed is None:
        return None
    reason = managed.get("reason") if isinstance(managed, Mapping) else getattr(managed, "reason", None)
    return reason.strip() if isinstance(reason, str) and reason.strip() else None


def _managed_result_artifacts(result: Any) -> tuple[str, ...]:
    """The artifacts a refused run reports, named the way the producer named them."""
    managed = getattr(result, "managed_generation_result", None)
    artifacts = managed.get("artifacts") if isinstance(managed, Mapping) else getattr(managed, "artifacts", None)
    if not isinstance(artifacts, (list, tuple)):
        return ()
    named = []
    for item in artifacts:
        name = item.get("reported_path") if isinstance(item, Mapping) else item
        if isinstance(name, str) and name:
            named.append(name)
    return tuple(named)


def _managed_result_error(result: Any) -> ProductionEngineError:
    """Why this run carries no managed result: the producer's own reason, else the ``/view`` hint.

    A refused VibeComfy run reports its outcome in place of a result file, and that outcome's
    ``reason`` is the exact, actionable answer, so it is what a person must read. The generic
    hint is only for a run that names no reason at all; any artifacts the producer reported are
    kept beside the reason as a note.
    """
    reason = _managed_result_reason(result)
    if reason is None:
        return ProductionEngineError(
            "local_server requires VibeComfy managed_generation_result_path; "
            "check that the selected target exposes /view and declares its final output nodes"
        )
    error = ProductionEngineError(reason)
    artifacts = _managed_result_artifacts(result)
    if artifacts:
        error.add_note("producer artifacts: " + ", ".join(artifacts))
    return error


def _gap_refusal(workflow: Any, url: str, destination: Path, *, nodes, models) -> ProductionEngineError:
    """The typed refusal for the node classes and model files a workflow needs.

    One home for the message: the live preflight raises it before queueing, and a
    prompt ComfyUI refuses is translated into the same classes and files (see
    ``_submit_refusal``), so neither path can drift from the other.
    """
    from astrid.core.generation.asset_gaps import attached_gap_refusal

    refusal = attached_gap_refusal(url=url, workflow=workflow, nodes=nodes, models=models,
                                   lockfile_path=destination / "custom_nodes.lock")
    error = ProductionEngineError(refusal['message'])
    error.readiness = refusal['readiness']
    error.code = refusal['code']
    return error


def _submit_refusal(runtime_client: Any, workflow: Any, url: str,
                    destination: Path) -> ProductionEngineError | None:
    """ComfyUI refused this attempt's prompt: raise the refusal a preflight would have raised.

    The engine keeps the structured refusal its ``/prompt`` call received, so a
    missing node class or model file that ComfyUI reports is refused in exactly
    the words the live preflight uses. Any other refusal, or none, reads as None
    and the caller keeps ComfyUI's own report.
    """
    from astrid.core.generation.asset_gaps import comfy_validation_gaps

    nodes, models = comfy_validation_gaps(getattr(runtime_client, 'rejection', None))
    if not nodes and not models:
        return None
    return _gap_refusal(workflow, url, destination, nodes=nodes, models=models)


def _attested_engine(prepared: Any) -> bool:
    """Whether Astrid's own record attests this engine for the task's requirements (D2/D9).

    ``read_preparation`` writes a record only after the host prepared this engine
    for this exact task, attempt and endpoint and health-checked it, so the
    record is Astrid's attestation that the engine carries this workflow's
    requirements. Its ``trust`` mode declares its rows unverified instead, which
    is not an attestation; without a record today's check stands.
    """
    return isinstance(prepared, Mapping) and prepared.get("mode") != "trust"


def _accepted_prompt_id(runtime_client: Any) -> str | None:
    """The prompt ComfyUI accepted while its validation rejected part of the graph.

    ComfyUI queues the valid branches of a graph it also refuses and answers with
    a ``prompt_id`` beside ``node_errors``; an outright refusal (status 400 and
    its siblings) carries neither. The engine keeps whichever answer it received,
    so this reads the witnessed acceptance and never guesses.
    """
    rejection = getattr(runtime_client, "rejection", None)
    prompt_id = rejection.get("prompt_id") if isinstance(rejection, Mapping) else None
    return prompt_id if isinstance(prompt_id, str) and prompt_id else None


def _stop_accepted_prompt(runtime_client: Any) -> None:
    """Stop the branches ComfyUI queued for a graph it also refused (SP-42).

    Nothing of a refused attempt may keep running, and a partly valid graph is
    never resubmitted, so the caller stops this exact witnessed prompt.
    """
    prompt_id = _accepted_prompt_id(runtime_client)
    if prompt_id is not None:
        runtime_client.client.cancel_prompt(prompt_id)


def _refused_before_queueing(runtime_client: Any) -> bool:
    """Positive evidence that nothing was queued: ComfyUI refused the prompt outright.

    A refusal carries no ``prompt_id``, so no branch of this graph is running and
    one resubmit is safe (SP-42); a partly valid graph carries one, and a lost or
    ambiguous acceptance carries no answer at all.
    """
    rejection = getattr(runtime_client, "rejection", None)
    return isinstance(rejection, Mapping) and _accepted_prompt_id(runtime_client) is None


@contextmanager
def _held_target_session(lane: Any, comfy_url: str) -> Iterator[Any]:
    """The held Comfy transport pair one job runs through, per target inside the resident session.

    A per-job process holds its pair for that job alone, exactly as today. In the
    retained generation session the pair belongs to the *target* (Plan 55
    LS-15.1, from the LS-5 review): the first job on this target opens it and
    every later job — including two jobs running beside each other — is given the
    same one, so the connection stays warm across jobs and no job opens a pair of
    its own.
    """
    from astrid.core.generation.backends.comfy_held import ComfyTargetSession
    from astrid.core.generation.backends.comfy_target import ComfyTarget

    if lane is None:
        with ComfyTargetSession(ComfyTarget(comfy_url, "attached")) as session:
            yield session
        return
    yield lane.held_transport(lambda: ComfyTargetSession(ComfyTarget(comfy_url, "attached")))


def run_local_server(
    resolved: Any, destination: Path, *, comfy_url: str, comfy_output_dir: str,
    task_identity: str, attempt_identity: str | None, run_inputs: Mapping[str, Any] | None,
    workflow_conversion_object_info_sha256: str | None = None,
) -> ProductionRunResult:
    """Run one attached job through one held, guarded Comfy transport pair.

    The session owns the pair for the whole job; every attempt takes exactly one
    client from it. A refusal that provably wrote no prompt may prepare once
    more, with fresh target facts, and never revives a retired generation.
    """
    from astrid.core.generation.backends.comfy_target import ComfyRequestNotStarted
    from astrid.packs.vibecomfy.fast_lane import resident_session

    # Plan 55 LS-15: inside the retained generation session this target's facts
    # outlive one job; a per-job process gets None and keeps today's full path.
    lane = resident_session(comfy_url)
    with _held_target_session(lane, comfy_url) as session:
        for preparation in range(2):
            try:
                return _run_local_server(
                    resolved, destination, comfy_url=comfy_url, comfy_output_dir=comfy_output_dir,
                    task_identity=task_identity, attempt_identity=attempt_identity, run_inputs=run_inputs,
                    workflow_conversion_object_info_sha256=workflow_conversion_object_info_sha256,
                    session=session, lane=lane,
                )
            except Exception as exc:
                # Vibe preserves the typed transport result in its exception
                # chain. Only an unsent prompt permits one full re-preparation:
                # new client, schema, media checks and approval. A failed read
                # after acceptance or a lost POST acknowledgement cannot retry.
                cause, seen = exc, set()
                while cause is not None and id(cause) not in seen:
                    seen.add(id(cause))
                    if isinstance(cause, ComfyRequestNotStarted) and cause.prompt_not_started:
                        break
                    cause = cause.__cause__ or cause.__context__
                else:
                    raise
                if preparation:
                    raise


def _run_local_server(
    resolved: Any, destination: Path, *, comfy_url: str, comfy_output_dir: str,
    task_identity: str, attempt_identity: str | None, run_inputs: Mapping[str, Any] | None,
    workflow_conversion_object_info_sha256: str | None = None, session, lane: Any = None,
) -> ProductionRunResult:
    from vibecomfy.runtime.run import run_sync
    from vibecomfy.runtime.session import SessionConfig

    from astrid.core.generation.backends.vibecomfy_local_server import (
        AttachedArtifacts,
        TargetRuntimeClient,
        cleanup_prompts,
        upload_image,
        upload_media,
        validate_comfy_url,
        validate_identity,
        validate_output_directory,
    )

    url = validate_comfy_url(comfy_url)
    output_directory = validate_output_directory(comfy_output_dir, destination.parent)
    validate_identity(task_identity)
    if attempt_identity is not None:
        validate_identity(attempt_identity)
    bundle = _canonical_bundle_value(resolved)
    # Plan 55 LS-15: the job's key names everything that can force a
    # recomputation; the session holds the facts the first job with it verified.
    key = lane.key(workflow=bundle.workflow_identity, inputs=run_inputs) if lane is not None else None
    held_before = lane.lookup(key) if key is not None else None
    # The admitted workflow names every gap, whether the live preflight found it
    # or ComfyUI itself refused this attempt's derived prompt.
    admitted_workflow = bundle.workflow
    values = _workflow_comfy_configuration(bundle)
    values.update({
        "runtime_root": str(vibecomfy_runtime_root(destination)),
        "cwd": str(destination), "warm_policy": "never",
        "disable_known_models": True, "quiet_schema_degradation": False,
        "schema_warn_only": False, "prompt_timeout_sec": _LOCAL_PROMPT_TIMEOUT_SEC,
        "task_id": task_identity,
    })
    # An attached server owns its filesystem. Even the legacy optional output
    # directory cannot grant local-folder access; artifacts arrive over /view.
    values.pop("output_directory", None)
    if attempt_identity is not None:
        values["attempt_id"] = attempt_identity
    config = SessionConfig.from_dict(values)
    from astrid.core.generation.managed_preparation import read_preparation
    prepared = read_preparation(task=task_identity, attempt=attempt_identity, endpoint=url)
    # An attested engine (the host prepared and health-checked it for this exact
    # task) submits first: the job carries the prompt to ComfyUI and lets its
    # validation decide, instead of refusing what ComfyUI would run (D9). Without
    # that record the job keeps the workflow-scoped check it has today.
    attested = _attested_engine(prepared)
    custody = _trust_from_environment(bundle)
    from astrid.core.generation.target_inventory import declared_rows
    prepared_models = declared_rows(bundle.workflow) if prepared is not None else None

    from astrid.core.generation.target_inventory import POD_STOP
    pod_stop = POD_STOP.get()

    def stop(signum: int, _frame: Any) -> None:
        if pod_stop is not None:
            pod_stop(signum, _frame)
            return
        raise SystemExit(128 + signum)

    pins = {"VIBECOMFY_COMFY_CONFIGURATION": "{}", "VIBECOMFY_WARM": "never",
            "VIBECOMFY_SCHEMA_WARN_ONLY": "0"}
    job_environment = pin_environment(pins)
    stop_handlers = install_stop_handlers(stop)
    # D9: an attested engine submits first and, when ComfyUI refuses the prompt
    # outright, re-asks the engine and submits exactly once more — a refusal is
    # positive evidence that nothing was queued (SP-42). Every other outcome is
    # final, and a partly valid graph is stopped rather than resubmitted.
    retries_left = 1 if attested else 0
    try:
        job_environment.apply()
        stop_handlers.install()
        from astrid.core.generation.progress import write_event
        while True:
            client = session.client()
            # ComfyUI's own progress and preview events reach the caller through
            # this attempt's subscription: each step lands in the progress file
            # the host forwards, so the command line, the SDK and the App follow
            # the job instead of only learning that it ended.
            runtime_client = TargetRuntimeClient(client, on_event=write_event)
            provider = _live_preflight(bundle, run_inputs, url, destination, client=client,
                                       target_custody=custody, prepared_models=prepared_models,
                                       submit_first=attested, lane=lane, key=key)
            # Unknown connected classes may not survive a canonical rewrite. Report
            # live dependency gaps before deriving the attempt's private save prefixes.
            attempt_bundle = local_server_bundle(
                bundle, destination, output_identity=attempt_identity or task_identity, run_inputs=run_inputs,
            )
            bindings = dict(run_inputs or {})
            output_ids = {str(output.node_id) for output in attempt_bundle.workflow.outputs}
            original_prefixes = {}
            for name, value in list(bindings.items()):
                spec = attempt_bundle.workflow.inputs[name]
                if str(spec.node_id) in output_ids and spec.field == "filename_prefix":
                    original_prefixes[name] = value
                    bindings[name] = spec.value
            for name, value in bindings.items():
                spec = attempt_bundle.workflow.inputs[name]
                media = str(getattr(spec, "media_semantics", "") or "").lower()
                if media in {"image", "mask", "video", "audio"}:
                    source = destination / "engine-input" / str(value)
                    if media in {"image", "mask"}:
                        bindings[name] = upload_image(url, source, task_id=task_identity)
                    else:
                        # Same custody as images, plus the digest the managed-assets
                        # archive was verified against when it was staged.
                        bindings[name] = upload_media(
                            url, source, task_id=task_identity, kind=media,
                            expected_sha256=_staged_digest(destination, str(value)),
                        )
            record = _approve_live(attempt_bundle, bindings, provider)
            try:
                context = None
                if prepared is not None:
                    from vibecomfy.runtime.run_context import RunContext
                    run_id = "run-" + uuid.uuid4().hex
                    run_dir = vibecomfy_runtime_root(destination) / "out" / "runs" / run_id
                    if any(part.is_symlink() for part in (run_dir, *run_dir.parents)):
                        raise ProductionEngineError("local_server native attempt escaped attempt custody")
                    run_dir.mkdir(parents=True, exist_ok=False)
                    if not _inside_custody(run_dir.resolve(), destination):
                        raise ProductionEngineError("local_server native attempt escaped attempt custody")
                    context = RunContext(run_id, run_dir, task_id=task_identity,
                                         attempt_id=attempt_identity, execution_id=prepared.get("execution_identity"))
                    context.begin(str(attempt_bundle.python_path))
                    try:
                        from astrid.core._shared import run_logs
                        run_logs.declare_child(destination, run_dir / "logs.json")
                    except Exception:  # noqa: BLE001 -- log declaration must not affect the job.
                        pass
                    _custody_file(context.receipt_path, destination, "native attempt")
                try:
                    result = run_sync(
                        record, attempt_bundle, server_url=url, config=config, schema_provider=provider,
                        server_client=runtime_client,
                        artifact_client=AttachedArtifacts(client, legacy_output_directory=output_directory,
                                                          runtime_client=runtime_client),
                        **({"run_context": context} if context is not None else {}),
                    )
                except Exception as exc:
                    # Engine boundary: expose the engine's sanitised diagnostic under the
                    # engine-neutral name the shared generation core reads.
                    _expose_engine_diagnostic(exc)
                    raise
                finally:
                    if context is not None and prepared is not None:
                        original_error = sys.exc_info()[1]
                        try:
                            _project_native_attempt(context.receipt_path, destination,
                                                    alignment=prepared["alignment"], prepared=prepared)
                        except Exception as projection_error:
                            if original_error is None:
                                raise
                            original_error.add_note(f"native attempt projection failed: {projection_error}")
                if not getattr(result, "managed_generation_result_path", None):
                    raise _managed_result_error(result)
                result_path = Path(result.managed_generation_result_path)
                _custody_file(result_path, destination, "managed result")
                # The pinned producer reports public-input defaults in metadata.
                # Preserve its evidence, but report the detached invocation values
                # (including the chosen seed) that actually reached /prompt.
                payload = json.loads(result_path.read_text(encoding="utf-8"))
                payload["inputs"].update({**bindings, **original_prefixes})
                if custody is not None:
                    alignment = {"mode": "trust", "status": "unverified", "verified": False}
                    payload["evidence"]["producer"]["alignment"] = alignment
                    _project_native_attempt(result_path.with_name("attempt.json"), destination, alignment=alignment)
                if prepared is not None:
                    alignment = public_alignment_evidence(prepared["alignment"])
                    payload["evidence"]["producer"]["alignment"] = alignment
                    payload["evidence"]["transport"]["placement"] = "managed"
                    payload["evidence"]["producer"]["attempt"]["record"].update(
                        placement="managed", alignment=alignment, managed_engine_preparation=prepared)
                if workflow_conversion_object_info_sha256 is not None:
                    schema_provenance = payload["evidence"]["producer"]["runtime"]["schema_provenance"]
                    schema_provenance["workflow_conversion_object_info_sha256"] = (
                        workflow_conversion_object_info_sha256
                    )
                from astrid.core.foundation.atomic_io import write_json_atomic
                _custody_file(result_path, destination, "managed result")
                write_json_atomic(result_path, payload)
                outputs = tuple(Path(path) for path in result.outputs)
                if lane is not None and key is not None:
                    from astrid.packs.vibecomfy.fast_lane import FAST_LANE, FULL_PATH, JobRecord
                    # The fast lane is exactly "the session already held this
                    # key's node list when the job started".
                    reused = held_before is not None and held_before.object_info is not None
                    lane.record_job(JobRecord(
                        key=key, lane=FAST_LANE if reused else FULL_PATH,
                        prepared_identity=bundle.workflow_identity, outputs=tuple(str(path) for path in outputs),
                        reused=reused,
                    ))
                return _result_from_runtime_result(result, outputs)
            except BaseException as exc:
                try:
                    cleanup_prompts(url, destination)
                except Exception as cleanup_error:  # noqa: BLE001 - reported through the raised error or fallback; diagnostic at debug, never a user-facing traceback
                    # Preserve the failure that triggered cleanup (especially a
                    # custody refusal) while retaining the cleanup failure as
                    # diagnostic context. cleanup_prompts validates journals
                    # before trusting their prompt IDs, so an unsafe journal must
                    # never replace the original attempt error.
                    logging.getLogger(__name__).debug(
                        'local_server prompt cleanup failed after attempt error at %s', destination, exc_info=True,
                    )
                    exc.add_note(f"local_server prompt cleanup failed: {cleanup_error}")
                try:
                    # A partly valid graph: ComfyUI queued its valid branches beside
                    # the refusal. Nothing of this attempt may keep running, and it
                    # is never resubmitted (SP-42).
                    _stop_accepted_prompt(runtime_client)
                except Exception as stop_error:  # noqa: BLE001 - reported through the attempt error
                    exc.add_note(f"local_server partial prompt cancellation failed: {stop_error}")
                refusal = _submit_refusal(runtime_client, admitted_workflow, url, destination)
                if refusal is not None:
                    if retries_left and _refused_before_queueing(runtime_client):
                        # The resolver has run; the engine refused this prompt and
                        # queued nothing, so one more submission is safe.
                        retries_left -= 1
                        continue
                    raise refusal from exc
                if "vibecomfy schema refresh" in str(exc) or getattr(exc, "next_action", None) == "vibecomfy schema refresh":
                    # local_server is always the person's own ComfyUI: never point at align, which writes to the managed engine.
                    fix = ("update ComfyUI if the node is part of ComfyUI, or install its custom node pack in your "
                           "ComfyUI's custom_nodes and restart ComfyUI yourself; then retry")
                    raise ProductionEngineError(str(exc).replace("vibecomfy schema refresh", fix)) from exc
                raise
    finally:
        stop_handlers.restore()
        job_environment.restore()


def _expose_engine_diagnostic(exc: BaseException) -> None:
    diagnostic = getattr(exc, "comfy_diagnostic", None)
    if isinstance(diagnostic, dict) and getattr(exc, "engine_diagnostic", None) is None:
        try:
            setattr(exc, "engine_diagnostic", diagnostic)
        except AttributeError:
            pass

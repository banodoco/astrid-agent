"""VibeComfy-owned preparation and hook routing for machine jobs."""
from __future__ import annotations

import json
import os
from pathlib import Path
from types import FrameType
from typing import Any, Mapping, NotRequired, TypedDict

from astrid.core.generation.local_job import JobFileError, JobInputError
from astrid.sdk.execution_receipt import SETTLED


class _RunState(TypedDict):
    phase: str
    signum: int | None
    failure: NotRequired[BaseException]


def execution_receipt(result: Mapping[str, Any] | None, *, request: Any = None,
                      task_identity: str, attempt_identity: str | None = None,
                      outcome: str = SETTLED) -> dict[str, Any]:
    """Compose and validate the shared execution receipt for one local run.

    The local transport keeps its own preparation, execution and custody
    implementation; this is only its adapter onto the one contract in
    :mod:`astrid.sdk.execution_receipt`. ``result`` is the run's returned
    envelope, whose universal result manifest declares each published output
    and its ``content_hash``. The run verified those declarations against the
    published bytes once at its store boundary
    (:func:`astrid.core._shared.result_manifest.validate_result_manifest`) and
    moved those bytes into the output root, so the receipt records them without
    reading an output again: a warm job hashes each output exactly once.

    ``result=None`` is the run that published no result manifest. It is
    constructible only with a non-publishing ``outcome`` (``released``,
    ``reset_failed`` or ``not_fetched``); with the default ``settled`` outcome
    the shared contract refuses a receipt that carries no verified output.
    """
    from astrid.sdk.execution_receipt import (
        LOCAL_TRANSPORT,
        build_execution_receipt,
        output_digests_from_manifest,
    )

    return build_execution_receipt(
        request,
        transport=LOCAL_TRANSPORT,
        outcome=outcome,
        outputs=() if result is None else output_digests_from_manifest(result),
        task_id=task_identity,
        attempt_id=None if attempt_identity in (None, "", "-") else attempt_identity,
    )


def run_owned_action(workflow: Path, out: Path, *, task_identity: str, attempt_identity: str,
                     align: str, expected_execution_identity: str | None = None,
                     execution_request: Any = None, **kwargs: Any) -> dict[str, Any]:
    """Run a direct local managed job under this action's owned preparation custody.

    The returned envelope adds the one shared ``execution_receipt`` contract.
    """
    from astrid.core.generation.target_inventory import POD_ALIGN
    from astrid.pack_api import canonical_runtime_entrypoint

    align_token = POD_ALIGN.set(align)
    try:
        with canonical_runtime_entrypoint("vibecomfy.run"):
            result = _run_owned_action(workflow, out, task_identity=task_identity,
                                       attempt_identity=attempt_identity, align=align,
                                       expected_execution_identity=expected_execution_identity,
                                       execution_request=execution_request, **kwargs)
    finally:
        POD_ALIGN.reset(align_token)
    return {
        **result,
        "execution_receipt": execution_receipt(
            result, request=execution_request, task_identity=task_identity,
            attempt_identity=attempt_identity,
        ),
    }


def _run_owned_action(workflow: Path, out: Path, *, task_identity: str, attempt_identity: str,
                      align: str, expected_execution_identity: str | None = None,
                      expected_execution_inputs: str | None = None,
                      code_approvals=(), placement_class="local",
                      **kwargs: Any) -> dict[str, Any]:
    """Prepare under owned custody, then execute once against its HTTP endpoint."""
    import hashlib
    import shutil
    import signal
    import tempfile
    import threading
    import time
    from dataclasses import replace

    from astrid.core.generation.engine_contracts import DeadlineExceeded
    from astrid.core.generation.engine_preparation import (
        BAKED_MANIFEST_ENV,
        PREPARATION_ENV,
        engine_preparation_for,
    )
    from astrid.core.generation.managed_preparation import preparation_scope
    from astrid.core.generation.target_inventory import POD_STOP
    from astrid.packs.vibecomfy.production_engine import (
        _canonical_bundle_value,
        _workflow_content_digest,
        load_workflow_path,
        loaded_workflow_execution_identity,
        run_dispatched_execution,
        workflow_members,
    )

    if threading.current_thread() is not threading.main_thread():
        raise JobFileError("pod generation requires the main thread for cancellation custody")
    out.parent.mkdir(parents=True, exist_ok=True)
    scratch = Path(tempfile.mkdtemp(prefix="astrid-pod-preparation-", dir=out.parent))
    cancelled = threading.Event()
    state: _RunState = {"phase": "prepare", "signum": None}

    from astrid.core.generation.progress import write_progress

    def on_phase(phase: str) -> None:
        write_progress(phase)

    def stop(signum: int, _frame: FrameType | None) -> None:
        if state["signum"] is not None:
            return
        # Latch before Event.set and before raising: repeated signals must not
        # re-enter Event's lock or interrupt the subsequent drainage.
        state["signum"] = signum
        cancelled.set()
        if state["phase"] == "execute":
            state["phase"] = "drain"
            raise SystemExit(128 + signum)

    previous = {sig: signal.signal(sig, stop) for sig in (signal.SIGTERM, signal.SIGINT)}
    stop_token = POD_STOP.set(stop)
    preparation = None
    evidence = None
    closed = False
    try:
        selected = scratch / "selected"
        selected.mkdir()
        names = {"python": "workflow.py", "companion": "workflow.vibe.json", "source": "source.json",
                 "workflow": "workflow.json"}
        members = {}
        digests = {}
        for name, (path, required) in workflow_members(workflow).items():
            # Stage exactly the members execution identity binds; an optional one that
            # exists must still be a regular file.
            if not required and not os.path.lexists(path):
                continue
            if path.is_symlink() or not path.is_file():
                raise JobFileError("pod workflow member is not a regular file")
            # One read and one hash per admitted member: staging writes exactly the
            # bytes it hashed, and that digest is the admitted identity the rest of
            # the job reads. A member that changed since admission is refused by the
            # identity comparison below, so no later stage re-reads or re-hashes it.
            data = path.read_bytes()
            digests[name] = hashlib.sha256(data).hexdigest()
            target = selected / names[name]
            target.write_bytes(data)
            members[name] = target
        workflow = members["python"] if "python" in members else members["workflow"]
        loaded = load_workflow_path(workflow, scratch / "load")
        canonical = _canonical_bundle_value(loaded.resolved).workflow
        if workflow.suffix != ".py":
            # The conversion already emitted this job's canonical python, its
            # companion and its source, and the load above already read them; the
            # job executes exactly those bytes instead of re-emitting and reloading
            # the JSON graph against a later target schema.
            workflow = Path(loaded.resolved.python_path)
            members = {"python": workflow, "companion": workflow.with_suffix(".vibe.json"),
                       "source": workflow.with_name("source.json")}
            digests = {name: hashlib.sha256(path.read_bytes()).hexdigest() for name, path in members.items()}
            # The pinned Runtime re-derives the identity of the very file it
            # launches and refuses one that changed. That file is the python the
            # conversion emitted, so the identity this job admits is that file's:
            # rebind the loader result the conversion already produced to it
            # rather than loading the same bytes a second time.
            loaded = replace(loaded, workflow_content_digest=_workflow_content_digest(workflow))
        identity = loaded_workflow_execution_identity(loaded)
        if expected_execution_identity is not None and identity != expected_execution_identity:
            raise JobInputError("workflow execution identity differs from the admitted request")
        staged_assets = None
        staged_assets_digest = None
        if expected_execution_inputs is not None:
            from astrid.packs.vibecomfy.asset_manifest import (
                execution_asset_identity,
                read_archive_bytes,
                resolve_inputs,
            )

            if expected_execution_identity is None:
                raise JobInputError("admitted execution inputs require an execution member identity")
            try:
                expected = json.loads(expected_execution_inputs)
                supplied = json.loads(kwargs.get("workflow_inputs") or "{}")
                if (not isinstance(expected, dict) or set(expected) != {"workflow_inputs", "managed_assets"}
                        or not all(isinstance(value, dict) for value in expected.values())
                        or not isinstance(supplied, dict)):
                    raise ValueError("execution input expectation must contain input and asset maps")
                if kwargs.get("source_video"):
                    raise ValueError("admitted execution source must use its managed asset binding")
                asset_identities = {}
                effective = supplied
                archive_bytes = None
                if kwargs.get("managed_assets"):
                    source_archive = Path(kwargs["managed_assets"]).expanduser()
                    if source_archive.is_symlink() or not source_archive.is_file():
                        raise ValueError("execution asset archive must be a regular file")
                    archive_bytes = source_archive.read_bytes()
                    archive = read_archive_bytes(archive_bytes)
                    asset_identities = {
                        row["binding"]: execution_asset_identity(row)
                        for row in archive.manifest["assets"]}
                    effective = resolve_inputs(archive.manifest, supplied)
                    effective = {name: value for name, value in effective.items() if name not in asset_identities}
                    del archive
                actual = {"workflow_inputs": effective, "managed_assets": asset_identities}
                if (json.dumps(actual, sort_keys=True, allow_nan=False) !=
                        json.dumps(expected, sort_keys=True, allow_nan=False)):
                    raise ValueError("selected execution inputs differ from admitted compilation")
                # Freeze the effective values and these exact validated bytes.
                # Neither a changed locator nor a later self-seal is authority.
                kwargs["workflow_inputs"] = json.dumps(effective, sort_keys=True, allow_nan=False)
                if archive_bytes is not None:
                    staged_assets = scratch / "managed-assets.zip"
                    staged_assets.write_bytes(archive_bytes)
                    staged_assets_digest = hashlib.sha256(archive_bytes).hexdigest()
                    kwargs["managed_assets"] = str(staged_assets)
                    del archive_bytes
            except (OSError, ValueError, TypeError, KeyError) as exc:
                raise JobInputError(f"admitted execution inputs are invalid: {exc}") from exc
        # Plan 32 follow-up: byte-sized deadlines also need the claim's paid
        # expiry carried to this job before this one-hour bound can grow.
        # The launch env is the only channel for the kind: a job cannot choose
        # how its engine is prepared, and an unknown kind fails closed.
        preparation = engine_preparation_for(os.environ.get(PREPARATION_ENV),
            task=task_identity, attempt=attempt_identity, mode=align,
            deadline=time.monotonic() + 3600, cancelled=cancelled.is_set, scratch=scratch / "engine",
            logs_root=out, on_phase=on_phase, code_approvals=code_approvals,
            placement_class=placement_class, baked_manifest=os.environ.get(BAKED_MANIFEST_ENV))
        from contextlib import suppress

        from astrid.core.generation.engine_custody import declare_engine_log
        from astrid.core.generation.job_evidence import JobEvidence, job_evidence_scope

        with suppress(Exception):
            evidence = JobEvidence(out, preparation)
            preparation.evidence_start = evidence.begin
            preparation.evidence_waiting = evidence.waiting
        if evidence is None:
            declare_engine_log(out, preparation.root, preparation.recipe.engine)
        try:
            preparation_inputs = {**members, "workflow_inputs": kwargs.get("workflow_inputs")}
            report = preparation.prepare(workflow, execution_identity=identity, inputs=preparation_inputs,
                                         canonical_workflow=canonical, input_digests=digests)
        except DeadlineExceeded as exc:
            exc.message = ("managed preparation deadline exceeded; rerun to retry preparation; "
                           "completed model files are kept and verified; interrupted models download again from the start")
            exc.args = (exc.message,)
            raise
        if any(path.is_symlink() or hashlib.sha256(path.read_bytes()).hexdigest() != digests[name]
               for name, path in members.items()):
            raise JobFileError("pod workflow member changed during preparation")
        state["phase"] = "execute"
        on_phase("run")
        signum = state["signum"]
        if signum is not None:
            state["phase"] = "drain"
            raise SystemExit(128 + signum)
        with suppress(Exception):
            if evidence is not None:
                evidence.start_execution()
        with preparation_scope(report), job_evidence_scope(evidence):
            if staged_assets is not None:
                try:
                    if (staged_assets.is_symlink() or not staged_assets.is_file()
                            or hashlib.sha256(staged_assets.read_bytes()).hexdigest() != staged_assets_digest):
                        raise ValueError("owned execution assets changed during preparation")
                except (OSError, ValueError) as exc:
                    raise JobInputError(f"admitted execution inputs are invalid: {exc}") from exc
            # The local host runs the job through the one execution path the
            # rented machine's resident executor uses too; only the transport
            # differs (SP-25).
            return run_dispatched_execution(workflow, out, task_identity=task_identity,
                attempt_identity=attempt_identity, execution_identity=identity,
                align=align, comfy_url=report["endpoint"], **kwargs)
    except BaseException as original_error:
        state["failure"] = original_error
        raise
    finally:
        state["phase"] = "drain"
        from contextlib import suppress
        with suppress(Exception):
            if evidence is not None:
                evidence.finish()
        try:
            if preparation is not None:
                try:
                    preparation.close(execution_root=out, worker_drained=True)
                except BaseException as close_error:
                    failure = state.get("failure")
                    if failure is None:
                        raise
                    failure.add_note(
                        f"managed preparation close failed: {type(close_error).__name__}"
                    )
                else:
                    closed = True
            else:
                closed = True
        finally:
            POD_STOP.reset(stop_token)
            for sig, handler in previous.items():
                signal.signal(sig, handler)
            if closed:
                shutil.rmtree(scratch, ignore_errors=True)


def _validate_h3_prepared_handoff(inputs: dict[str, Any], files: dict[str, str]) -> None:
    """Refuse a remote H3 source unless both managed copies match its sealed digest."""
    import hashlib

    from astrid.packs.h3_av.shared.request import load_request_document, normalize_request
    from astrid.packs.h3_av.shared.stages import _authoritative_source_asset_id

    request_path = inputs.get("request")
    if not request_path:
        if inputs.get("video_ref"):
            raise JobInputError("H3 worker requires a frozen prepared-source handoff")
        return
    try:
        request = normalize_request(load_request_document(request_path))
        source_id = _authoritative_source_asset_id(request)
    except (OSError, ValueError, KeyError) as exc:
        raise JobInputError(f"H3 worker cannot read the source request: {exc}") from exc
    if source_id is None:
        return
    mapping = inputs.get("asset_map")
    if not isinstance(mapping, dict) or not mapping.get("__astrid_h3_prepared__") or not files.get("source_video"):
        raise JobInputError("H3 worker requires a frozen prepared-source handoff")
    try:
        envelope = json.loads(Path(mapping["__astrid_h3_prepared__"]).read_text(encoding="utf-8"))
        digest = envelope["conform"]["output"]["sha256"]
        descriptor = envelope["managed_source"]
        if (not isinstance(descriptor, dict) or descriptor.get("digest") != "sha256:" + digest
                or descriptor.get("sha256") != digest):
            raise ValueError("prepared managed-source descriptor digest mismatch")
        if envelope["asset"] != source_id or envelope["request_digest"] != request.digest:
            raise ValueError("original request identity mismatch")
        def sha256(path: Any) -> str:
            source = Path(str(path))
            if source.is_symlink() or not source.is_file():
                raise ValueError("prepared source is not a regular file")
            result = hashlib.sha256()
            with source.open("rb") as handle:
                for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                    result.update(chunk)
            return result.hexdigest()
        if sha256(files["source_video"]) != digest or sha256(mapping[source_id]) != digest:
            raise ValueError("prepared source digest mismatch")
    except (OSError, ValueError, TypeError, KeyError) as exc:
        raise JobInputError(f"H3 worker rejected prepared-source handoff: {exc}") from exc


def run_prepared_job(entry: str, inputs: dict[str, Any], execution: dict[str, Any], bindings: dict[str, Any], out: Path,
                      *, task: str, attempt: str, mode: str | None, align: str, discovery: Any = None,
                      code_approvals=(), placement_class="local", admit_build=None) -> dict[str, Any]:
    """Execute a controller-prepared bundle; public inputs never include transport controls."""
    from astrid.core.generation import entries

    execution_context = execution.get("build_execution_context")
    if entry == "h3" and execution_context is None and admit_build is None:
        raise JobInputError("H3 requires a complete trusted build execution context")
    if discovery is None:
        discovery = entries._EntryDiscovery()
    workflow = execution.get("python") or execution.get("workflow") or execution.get("source")
    if not isinstance(workflow, str):
        raise JobFileError("a prepared job must ship its workflow")
    files = {name: str(execution[name]) for name in ("managed_assets", "source_video") if execution.get(name)}
    if entry == "workflow":
        named = None
    else:
        try:
            description, inputs = discovery.resolve_entry_inputs(entry, inputs, mode=mode)
        except (ValueError, KeyError, TypeError) as exc:
            raise JobInputError(f"job inputs are not valid for entry {entry!r}: {exc}") from exc
        mode = description.get("mode") or mode
        if not isinstance(mode, str):
            raise JobInputError(f"entry {entry!r} did not resolve a mode")
        described = discovery.find_entry(entry)
        named = entry
        if described is None:
            catalog = discovery.registry.get(entry)
            selected = catalog.modes.get(mode)
            backend = selected.backends.get("local") if selected is not None else None
            if backend is None or not backend.template:
                raise JobFileError(f"entry {entry!r} has no local workflow for mode {mode!r}")
            named = str(backend.template)
            described = discovery.find_entry(named)
        if described is None:
            raise JobFileError(f"entry {entry!r} is not available on this machine")
        if entry == "h3" or entries.entry_hooks(described).get("build"):
            return run_named_entry(described, entry, inputs, files if entry == "h3" else {}, out,
                                    task=task, attempt=attempt, mode=mode, align=align, bindings=bindings,
                                    discovery=discovery, resolved=(description, inputs),
                                    code_approvals=code_approvals, placement_class=placement_class,
                                    **({"execution_context": execution_context} if execution_context is not None else {}),
                                    **({"admit_build": admit_build} if admit_build is not None else {}))
        # The facade has already bound this exact graph. Rebinding or rebuilding it
        # would discard its chosen seed, native controls and uploaded media bindings.
    if execution_context is not None:
        raise JobInputError("build execution context requires a named workflow build hook")
    from astrid.packs.vibecomfy.shared.bundle_inputs import staged_workflow_path
    with staged_workflow_path(workflow=execution.get("workflow"), python=execution.get("python"),
                              companion=execution.get("companion"), source=execution.get("source")) as (workflow, _):
        return run_owned_action(
            workflow, out, task_identity=task, attempt_identity=attempt, entry=named,
            workflow_inputs=json.dumps(bindings, sort_keys=True), align=align,
            code_approvals=code_approvals, placement_class=placement_class, **files)


def _require_baked_engine(manifest_path: str | None) -> None:
    """Require a verified sealed image where a managed install would be required."""
    from astrid.core.generation.baked_preparation import read_manifest
    from astrid.core.generation.engine_preparation import BAKED_MANIFEST_ENV

    if not manifest_path:
        raise JobFileError(f"a baked engine preparation needs {BAKED_MANIFEST_ENV}")
    read_manifest(Path(manifest_path))



def run_named_entry(described: dict[str, Any], named: str, inputs: dict[str, Any], files: dict[str, str],
                     out: Path, *, task: str, attempt: str, mode: str | None, align: str,
                     bindings: dict[str, Any] | None = None, discovery: Any = None,
                     resolved: tuple[dict[str, Any], dict[str, Any]] | None = None,
                     code_approvals=(), placement_class="local",
                     execution_context: Mapping[str, Any] | None = None, admit_build=None) -> dict[str, Any]:
    """A named entry through the contract the controller's facade applies (sdk/generation.py).

    * the CLI's own validation of the entry's public inputs; the resolved values (aliases to public
      names) are what every later step reads;
    * readiness and ``target_schema`` of the entry, as the facade's local path checks them;
    * a contribution's ``build`` once, before the run, and its ``after_outputs`` once, after it
      (``entries.build_entry``; ``after_outputs`` runs inside ``_run_and_settle`` through its
      ``after_outputs_job`` seam, before the outputs are sealed);
    * otherwise the entry's ``binds`` and ``defaults`` applied to the workflow
      (``entries.apply_workflow_inputs``, the same function ``entries.prepare`` calls).
    """
    import shutil
    import tempfile
    from contextlib import suppress
    from types import SimpleNamespace

    from astrid.core._shared import run_logs
    from astrid.core.generation import entries
    from astrid.core.generation.engine_preparation import BAKED, BAKED_MANIFEST_ENV, PREPARATION_ENV
    from astrid.core.generation.preflight import require_generation_target_readiness

    if execution_context is not None:
        if (not isinstance(execution_context, Mapping) or execution_context.get("task_id") != task
                or execution_context.get("attempt_id") != attempt):
            raise JobInputError("build execution context differs from the current task or attempt")
        execution_context = dict(execution_context)
    local_admission = named == "h3" and execution_context is None
    if local_admission and admit_build is None:
        raise JobInputError("H3 requires a complete trusted build execution context")
    try:
        if resolved is None:
            if discovery is None:
                discovery = entries._EntryDiscovery()
            description, inputs = discovery.resolve_entry_inputs(named, inputs, mode=mode)
        else:
            description, inputs = resolved
    except (ValueError, KeyError, TypeError) as exc:
        raise JobInputError(f"job inputs are not valid for entry {named!r}: {exc}") from exc
    mode = description.get("mode") or mode
    if not isinstance(mode, str):
        raise JobInputError(f"entry {named!r} did not resolve a mode")
    if named == "h3":
        _validate_h3_prepared_handoff(inputs, files)
    # (c) readiness and target schema, on the machine that runs the job. The pod has no attached
    # target client, which is the controller's managed-placement case (client None).
    prerequisite = SimpleNamespace(id=named, modes={mode: SimpleNamespace(
        backends={"local": SimpleNamespace(template=str(described["bundle"]))})})
    if os.environ.get(PREPARATION_ENV) == BAKED:
        # The sealed image installs nothing, so its own manifest is the readiness fact.
        _require_baked_engine(os.environ.get(BAKED_MANIFEST_ENV))
    else:
        require_generation_target_readiness(prerequisite, mode, None)
    # A contribution's build and after_outputs come from its vibecomfy.workflows entry.
    hooks = entries.entry_hooks(described)
    if (execution_context is not None or local_admission) and not {"build", "after_outputs"}.issubset(hooks):
        raise JobInputError("build execution context requires build and after_outputs hooks")
    build_entry = described
    if local_admission:
        from functools import partial

        build_entry = {**described, "hooks": {**hooks, "build": partial(
            hooks["build"], local_native_bindings=bindings or {})}}
    elif named == "h3" and execution_context is not None and files.get("managed_assets"):
        from functools import partial

        from astrid.packs.vibecomfy.asset_manifest import read_archive

        archive = read_archive(files["managed_assets"])
        if any("binding_type" in row for row in archive.manifest["assets"]):
            build_entry = {**described, "hooks": {**hooks, "build": partial(
                hooks["build"], archived_bindings=archive)}}
    run_files = dict(files)
    if named == "h3":
        # The managed source was verified above. The hook binds its identical
        # archived copy through managed_assets, avoiding a second input path.
        run_files.pop("source_video", None)
    job_dir: Path | None = None
    manifest = None
    expected_execution_identity = None
    expected_execution_inputs = None
    try:
        if "build" in hooks:
            job_dir = Path(tempfile.mkdtemp(prefix="astrid-job-"))
            built = entries.build_entry(build_entry, inputs, job_dir, check_runtime=True,
                **({"execution_context": execution_context} if execution_context is not None else {}))
            if built is None:
                raise JobFileError(f"entry {named!r} build returned no workflow")
            if local_admission:
                proposal = getattr(built.get("transport"), "build_commitment", None)
                execution_context = admit_build(proposal)
                task, attempt = execution_context["task_id"], execution_context["attempt_id"]
            workflow, workflow_inputs = Path(built["bundle"]) / "workflow.py", dict(built["bindings"])
            if named == "h3" and execution_context is not None:
                # The selected bundle is writable. Fix its expectation from
                # independently authenticated retention before discovery or
                # execution can change that copy, never from the selection.
                import hashlib

                from astrid.core.generation.engine_facts import comfyui_facts
                from astrid.packs.h3_av.shared import engine_facts, stages
                from astrid.packs.vibecomfy.production_engine import (
                    load_workflow_path,
                    loaded_workflow_execution_identity,
                )

                # The hook installs its private pack namespace. This host also
                # loads the normal namespace, including in a fresh worker.
                engine_facts.install(comfyui_facts())
                retained_state = stages.load_build_state(job_dir / "h3", execution_context=execution_context)
                retained_compilation = stages.load_compilation_manifest(
                    job_dir / "h3", expected_digest=retained_state["plan"]["compilation_digest"],
                    expected_request_digest=retained_state["preparation"]["request_digest"],
                    preparation=retained_state["preparation"],
                )
                from astrid.packs.vibecomfy.asset_manifest import execution_asset_identity

                admitted_inputs = retained_compilation["workflow_inputs"]
                admitted_assets = {
                    row["binding"]: execution_asset_identity(row)
                    for row in retained_compilation.get("managed_assets", {}).get("manifest", {}).get("assets", [])
                    if row["binding"] in admitted_inputs}
                expected_execution_inputs = json.dumps({
                    "workflow_inputs": {name: value for name, value in admitted_inputs.items()
                                        if name not in admitted_assets},
                    "managed_assets": admitted_assets,
                }, sort_keys=True, allow_nan=False)
                with tempfile.TemporaryDirectory(prefix="admitted-execution-", dir=job_dir) as retained_dir:
                    retained_bundle = Path(retained_dir)
                    for name, member in retained_compilation["workflow"].items():
                        data = Path(member["path"]).read_bytes()
                        if hashlib.sha256(data).hexdigest() != member["sha256"]:
                            raise JobInputError("admitted execution member changed before retention")
                        (retained_bundle / name).write_bytes(data)
                    expected_execution_identity = loaded_workflow_execution_identity(
                        load_workflow_path(retained_bundle / "workflow.py", retained_bundle / "load"))
            if bindings:
                if execution_context is not None and any(
                        name not in workflow_inputs or
                        json.dumps(value, sort_keys=True, allow_nan=False) !=
                        json.dumps(workflow_inputs[name], sort_keys=True, allow_nan=False)
                        for name, value in bindings.items()):
                    raise JobInputError("build commitment forbids replacement of admitted native bindings")
                # Native bindings belong to the chosen graph, never to the public
                # entry schema. Replay the controller's resolved seed and controls.
                if named != "h3" or execution_context is None:
                    for name, value in bindings.items():
                        built["workflow"].set_input(name, value)
                    from vibecomfy.workflow_bundle import emit_bundle
                    emit_bundle(built["workflow"], workflow, {"operation": "authored"})
                workflow_inputs.update(bindings)
            assets = dict(built.get("assets") or {})
            # The requirements of the graph build chose, not of the static bundle. Read from the built
            # folder, so build is not called a second time.
            chosen = {k: v for k, v in described.items() if k not in ("hooks", "hooks_declared", "requirements")}
            manifest = entries.requirements({**chosen, "bundle": built["bundle"]}, inputs)
            entries.target_schema(described, built["workflow"], None, align=align)
            if assets:
                import zipfile

                from astrid.packs.vibecomfy.asset_manifest import build_asset_manifest
                lineage = getattr(built.get("transport"), "lineage", None) if named == "h3" else None
                binding_types = {name: row["binding_type"] for name, row in admitted_assets.items()
                                 if "binding_type" in row} if named == "h3" and execution_context is not None else {}
                asset_manifest = build_asset_manifest(assets, lineage=lineage, binding_types=binding_types)
                archive = job_dir / "assets.zip"
                with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as zipped:
                    zipped.writestr("manifest.json", json.dumps(asset_manifest))
                    members = {row["member"]: assets[row["binding"]] for row in asset_manifest["assets"]}
                    for member, asset in members.items():
                        zipped.write(asset, member)
                run_files["managed_assets"] = str(archive)
                workflow_inputs = {k: v for k, v in workflow_inputs.items() if k not in assets}
        else:
            # (a) the facade's entries.prepare, on the controller's own arguments: values are the
            # caller's inputs, binds and defaults the entry's.
            loaded = entries._load_entry_workflow(described)
            try:
                _, plan, assets = entries.apply_workflow_inputs(
                    loaded, mode=mode, values=inputs, binds=described.get("binds"),
                    defaults=described.get("defaults"))
            except (ValueError, KeyError) as exc:
                raise JobInputError(f"job inputs are not valid for entry {named!r}: {exc}") from exc
            if plan["unbound"]:
                raise JobInputError("workflow has no binding for requested controls: " + ", ".join(plan["unbound"]))
            entries.target_schema(described, loaded, None, align=align)
            bundle = entries.bundle_path(described)
            if bundle is None:
                raise JobFileError(f"entry {named!r} has no workflow bundle")
            workflow, workflow_inputs = bundle, dict(plan["bindings"])
            if assets:
                # Media bindings are file paths on this machine; they ride as plain bindings.
                workflow_inputs.update({name: str(path) for name, path in assets.items()})
        hook_job = {}
        if "after_outputs" in hooks:
            # (b) after_outputs once, inside the run, on the managed outputs before they are sealed;
            # a raise fails the job. It reads the state build left in this job directory.
            job = entries.entry_job(described, inputs, job_dir, hooks={})
            hook_job = {"after_outputs_job": json.dumps(
                {"entry": described["id"], "job_dir": str(job_dir), "inputs": job["inputs"], "files": job["files"],
                 **({"execution_context": execution_context} if execution_context is not None else {})},
                sort_keys=True, default=str)}
        result = run_owned_action(
            workflow, out, task_identity=task, attempt_identity=attempt,
            **({"expected_execution_identity": expected_execution_identity}
               if expected_execution_identity is not None else {}),
            **({"expected_execution_inputs": expected_execution_inputs}
               if expected_execution_inputs is not None else {}),
            workflow_inputs=json.dumps(workflow_inputs, sort_keys=True, default=str), entry=named,
            align=align, manifest=manifest, code_approvals=code_approvals,
            placement_class=placement_class, **hook_job, **run_files)
        return result
    finally:
        if job_dir is not None:
            # Collect while hook evidence still exists. The pod finish command
            # recollects later, so declare the retained, already-sliced bytes.
            with suppress(OSError, ValueError, TypeError):
                declarations = run_logs.read_declared(job_dir)
                if declarations:
                    retained = {row["name"]: row for row in run_logs.collect(out, extra_root=job_dir)}
                    for declaration, _source in declarations:
                        filename = retained.get(declaration.name, {}).get("file", f"{declaration.name}.log")
                        run_logs.declare(out, run_logs.LogDecl(
                            declaration.name, declaration.role, str(Path(run_logs.LOGS_DIR) / filename)))
            shutil.rmtree(job_dir, ignore_errors=True)


#: Job inputs that name the shipped workflow of an entry-less (workflow-file) job.
_WORKFLOW_INPUTS = ("source", "python")


def run_dispatched_job(job: Mapping[str, Any]) -> dict[str, Any]:
    """ComfyUI's half of a machine job the common runner dispatched to ``ComfyUIEngine.execute``.

    The common runner (astrid.core.generation.local_job) has already verified the job file, its
    admission and the selected engine; this only chooses ComfyUI's prepared, workflow-file or
    named-entry path (Plan 12 E1).
    """
    from astrid.core.generation import entries

    entry, inputs, out = job["entry"], dict(job["inputs"]), Path(job["out"])
    common = {"align": job["align"], "code_approvals": job["code_approvals"],
              "placement_class": job["placement_class"]}
    local_admission = {"admit_build": job["admit_build"]} if job.get("admit_build") is not None else {}
    task, attempt = job["task_identity"], job["attempt_identity"]
    if job.get("execution") is not None:
        return run_prepared_job(entry, inputs, dict(job["execution"]), dict(job["bindings"] or {}), out,
                                task=task, attempt=attempt, mode=job.get("mode"), discovery=job["discovery"],
                                **common, **local_admission)
    # File inputs ride the job directory; they reach the run as its own file arguments.
    if entry == "workflow":
        shipped = next((inputs.pop(name) for name in _WORKFLOW_INPUTS if name in inputs), None)
        if shipped is None:
            raise JobFileError("a workflow-file job must ship its workflow")
        files = {name: str(inputs.pop(name)) for name in ("managed_assets", "source_video") if name in inputs}
        return run_owned_action(
            Path(str(shipped)), out, task_identity=task, attempt_identity=attempt,
            workflow_inputs=json.dumps(inputs, sort_keys=True), entry=None, **common, **files)
    described = job.get("described")
    if described is None:
        raise JobFileError(f"entry {entry!r} is not available on this machine")
    entries.bundle_path(described)  # the named entry ships its own bundle on this machine
    files = {name: str(inputs.pop(name)) for name in ("managed_assets", "source_video") if name in inputs}
    return run_named_entry(described, entry, inputs, files, out, task=task, attempt=attempt,
                           mode=job.get("mode"), discovery=job["discovery"], **common, **local_admission)
